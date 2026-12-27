"""Strict Causal Multi-Strategy Backtest on REAL FundedNext-Server Indices & Metals (2022-2026).

Uses freshly dumped MT5 bars (`historical_data/mt5_indices_live/*_{M30,H1,H4}.parquet`)
and REAL live FundedNext-Server spreads (plus 2x spread stress test!).
NO fake crypto liquidation numbers on indices — tests genuine institutional price/volatility strategies:
  1. I1_H4_DON20_CHAND : H4 Donchian(20) breakout + EMA200 trend filter + CHAND_3.25ATR trail (L+S & L-only)
  2. I2_H4_DON40_CHAND : H4 Donchian(40) breakout + EMA200 trend filter + CHAND_3.25ATR trail
  3. I3_H1_SWEEP_REV   : H1 20-bar liquidity sweep + >=35% rejection wick + close back inside + SL=ext+-0.25A + TP 3R
  4. I4_M30_EMA1597_PB : M30 EMA1597 trend-aligned 20-bar breakout pullback + CHAND_3.25ATR_TP6
  5. I5_NY_ORB_H1      : Session open range breakout (13:00-15:00 UTC) on US/EU indices + EOD/TP 3R

Chronological splits (strict purge = 5d):
  IS: < 2024-07-01 | VA: 2024-07-01..2025-07-01 | OO: >= 2025-07-01 (matches SP_EMA1597 window for correlation!)
"""
from __future__ import annotations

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

from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, compute_ema

DATA_DIR = REPO / "historical_data" / "mt5_indices_live"
# Exact live FundedNext-Server spreads in basis points (from task-130274)
SPREAD_BP = {
    "SPX500": 0.98,
    "NDX100": 0.69,
    "US30": 2.57,
    "GER30": 0.76,
    "UK100": 1.64,
    "JP225": 3.46,
    "HK50": 3.36,
    "XAUUSD": 1.02,
    "XAGUSD": 16.67,
}
INDICES_CORE = ["SPX500", "NDX100", "US30", "GER30", "UK100", "JP225", "HK50", "XAUUSD"]
TS_VA = 1719792000  # 2024-07-01
TS_OO = 1751328000  # 2025-07-01
PURGE = 5 * 86400


def sim_bars_slfirst(
    ts: np.ndarray,
    op: np.ndarray,
    hi: np.ndarray,
    lo: np.ndarray,
    cl: np.ndarray,
    k0: int,
    side: str,
    sl_orig: float,
    atr: float,
    tp_r: float,
    max_bars: int,
    *,
    cost_bp: float = 1.0,
    chand_start: float = 2.0,
    chand_mult: float = 3.25,
    floor_r: float = 0.50,
    use_chand: bool = True,
) -> tuple[float, int]:
    ep = float(op[k0])
    risk = abs(ep - sl_orig)
    if risk <= 1e-12 or ep <= 0:
        return np.nan, int(ts[k0])
    fee_r = (cost_bp / 10000.0) * ep / risk
    is_l = side == "long"
    sgn = 1.0 if is_l else -1.0
    tp_px = ep + sgn * tp_r * risk
    sl_cur = float(sl_orig)
    fav = ep
    max_r = 0.0
    n = len(ts)
    k_end = min(n - 1, k0 + max_bars)
    for k in range(k0, k_end + 1):
        hk, lk = float(hi[k]), float(lo[k])
        if (is_l and lk <= sl_cur) or ((not is_l) and hk >= sl_cur):
            return float((sl_cur - ep) * sgn / risk - fee_r), int(ts[k])
        if (is_l and hk >= tp_px) or ((not is_l) and lk <= tp_px):
            return float((tp_px - ep) * sgn / risk - fee_r), int(ts[k])
        bf = hk if is_l else lk
        if (is_l and bf > fav) or ((not is_l) and bf < fav):
            fav = bf
        br = (fav - ep) * sgn / risk
        if br > max_r:
            max_r = br
        if use_chand and max_r >= chand_start:
            ch = fav - sgn * chand_mult * atr
            fl = ep + sgn * floor_r * risk
            cand = max(ch, fl) if is_l else min(ch, fl)
            if (is_l and cand > sl_cur) or ((not is_l) and cand < sl_cur):
                sl_cur = cand
    return float((float(cl[k_end]) - ep) * sgn / risk - fee_r), int(ts[k_end])


def eval_pack(d: pd.DataFrame, label: str, max_open: int = 4) -> dict[str, Any]:
    if len(d) < 15:
        return {"strat": label, "n": len(d), "wr": 0, "pf": 0, "tot": 0, "tot2x": 0, "dd": 0, "is": 0, "va": 0, "oo": 0, "dsr": 0}
    x = run_c6_portfolio(d.dropna(subset=["r"]), "r", "xt", max_open=max_open).sort_values("xt").reset_index(drop=True)
    r = x["r"].to_numpy(float); r2 = x["r2"].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64); xt = x["xt"].to_numpy(np.int64)
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    days = pd.Series(r).groupby(xt // 86400).sum()
    _, dsr = deflated_sharpe(days.to_numpy(float), m_trials=120)
    return {
        "strat": label, "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1),
        "pf": round(pf, 2), "tot": round(float(r.sum()), 1), "tot2x": round(float(r2.sum()), 1),
        "dd": round(dd, 1),
        "is": round(float(r[te < TS_VA].sum()), 1),
        "va": round(float(r[(te >= TS_VA + PURGE) & (te < TS_OO)].sum()), 1),
        "oo": round(float(r[te >= TS_OO + PURGE].sum()), 1),
        "dsr": round(100.0 * dsr, 1),
    }


def main() -> None:
    rows: list[dict[str, Any]] = []
    for sym in INDICES_CORE:
        sp = SPREAD_BP[sym] + 0.5  # broker spread + 0.5bp slippage assumption
        sp2 = 2.0 * sp             # 2x stress test

        # Load H4
        d4 = pd.read_parquet(DATA_DIR / f"{sym}_H4.parquet").sort_values("time").drop_duplicates("time").reset_index(drop=True)
        t4 = d4["time"].to_numpy(np.int64)
        o4, h4, l4, c4 = [d4[k].to_numpy(float) for k in ("open", "high", "low", "close")]
        atr4 = compute_atr14(h4, l4, c4)
        e200_4 = compute_ema(c4, 200)
        # Donchian(20) and Donchian(40) strictly causal (shifted by 1!)
        for don_n, sname in ((20, "I1_H4_DON20_LS"), (40, "I2_H4_DON40_LS")):
            hi_p = pd.Series(h4).rolling(don_n).max().shift(1).to_numpy()
            lo_p = pd.Series(l4).rolling(don_n).min().shift(1).to_numpy()
            busy_until = 0
            for i in range(max(210, don_n + 2), len(t4) - 2):
                if t4[i] < busy_until or atr4[i] <= 0:
                    continue
                side = None
                if c4[i] > hi_p[i] and c4[i] > e200_4[i]:
                    side = "long"
                elif c4[i] < lo_p[i] and c4[i] < e200_4[i]:
                    side = "short"
                if side is None:
                    continue
                ep = o4[i + 1]; d_sl = 2.5 * atr4[i]
                slp = ep - d_sl if side == "long" else ep + d_sl
                r1, xt = sim_bars_slfirst(t4, o4, h4, l4, c4, i + 1, side, slp, atr4[i], 8.0, 120, cost_bp=sp)
                r2, _ = sim_bars_slfirst(t4, o4, h4, l4, c4, i + 1, side, slp, atr4[i], 8.0, 120, cost_bp=sp2)
                rows.append({"strat": sname, "sym": sym, "side": side, "ts_entry": int(t4[i + 1]), "xt": xt, "r": r1, "r2": r2})
                if side == "long":
                    rows.append({"strat": sname.replace("_LS", "_LONLY"), "sym": sym, "side": side, "ts_entry": int(t4[i + 1]), "xt": xt, "r": r1, "r2": r2})
                busy_until = xt

        # Load H1 for liquidity sweep mean reversion
        d1 = pd.read_parquet(DATA_DIR / f"{sym}_H1.parquet").sort_values("time").drop_duplicates("time").reset_index(drop=True)
        t1 = d1["time"].to_numpy(np.int64)
        o1, h1, l1, c1 = [d1[k].to_numpy(float) for k in ("open", "high", "low", "close")]
        atr1 = compute_atr14(h1, l1, c1)
        e200_1 = compute_ema(c1, 200)
        hi20_1 = pd.Series(h1).rolling(20).max().shift(1).to_numpy()
        lo20_1 = pd.Series(l1).rolling(20).min().shift(1).to_numpy()
        busy1 = 0
        for i in range(210, len(t1) - 2):
            if t1[i] < busy1 or atr1[i] <= 0:
                continue
            rng = max(1e-12, h1[i] - l1[i])
            upw = (h1[i] - max(o1[i], c1[i])) / rng
            dnw = (min(o1[i], c1[i]) - l1[i]) / rng
            side = None; slp = 0.0
            if l1[i] < lo20_1[i] and c1[i] > lo20_1[i] and dnw >= 0.40 and c1[i] > e200_1[i]:
                side = "long"; slp = l1[i] - 0.25 * atr1[i]
            elif h1[i] > hi20_1[i] and c1[i] < hi20_1[i] and upw >= 0.40 and c1[i] < e200_1[i]:
                side = "short"; slp = h1[i] + 0.25 * atr1[i]
            if side is None:
                continue
            if abs(o1[i + 1] - slp) < 0.8 * atr1[i]:
                slp = o1[i + 1] - 0.8 * atr1[i] if side == "long" else o1[i + 1] + 0.8 * atr1[i]
            r1, xt = sim_bars_slfirst(t1, o1, h1, l1, c1, i + 1, side, slp, atr1[i], 3.0, 48, cost_bp=sp, use_chand=False)
            r2, _ = sim_bars_slfirst(t1, o1, h1, l1, c1, i + 1, side, slp, atr1[i], 3.0, 48, cost_bp=sp2, use_chand=False)
            rows.append({"strat": "I3_H1_SWEEP_3R", "sym": sym, "side": side, "ts_entry": int(t1[i + 1]), "xt": xt, "r": r1, "r2": r2})
            busy1 = xt

        # Load M30 for EMA1597 trend-aligned 20-bar breakout (mirroring SP-1597 macro regime!)
        dm = pd.read_parquet(DATA_DIR / f"{sym}_M30.parquet").sort_values("time").drop_duplicates("time").reset_index(drop=True)
        tm = dm["time"].to_numpy(np.int64)
        om, hm, lm, cm = [dm[k].to_numpy(float) for k in ("open", "high", "low", "close")]
        atrm = compute_atr14(hm, lm, cm)
        e1597 = compute_ema(cm, 1597)
        hi40m = pd.Series(hm).rolling(40).max().shift(1).to_numpy()
        lo40m = pd.Series(lm).rolling(40).min().shift(1).to_numpy()
        busym = 0
        for i in range(1650, len(tm) - 2):
            if tm[i] < busym or atrm[i] <= 0:
                continue
            side = None
            if cm[i] > hi40m[i] and cm[i] > e1597[i] * 1.003:
                side = "long"
            elif cm[i] < lo40m[i] and cm[i] < e1597[i] * 0.997:
                side = "short"
            if side is None:
                continue
            ep = om[i + 1]; d_sl = 3.0 * atrm[i]
            slp = ep - d_sl if side == "long" else ep + d_sl
            r1, xt = sim_bars_slfirst(tm, om, hm, lm, cm, i + 1, side, slp, atrm[i], 6.0, 240, cost_bp=sp)
            r2, _ = sim_bars_slfirst(tm, om, hm, lm, cm, i + 1, side, slp, atrm[i], 6.0, 240, cost_bp=sp2)
            rows.append({"strat": "I4_M30_E1597_BO", "sym": sym, "side": side, "ts_entry": int(tm[i + 1]), "xt": xt, "r": r1, "r2": r2})
            busym = xt

        # I5: H4 Donchian(20) Long-only with FIXED 2R vs CHAND (check simple prop-friendly sleeve!)
        hi20 = pd.Series(h4).rolling(20).max().shift(1).to_numpy()
        lo20 = pd.Series(l4).rolling(20).min().shift(1).to_numpy()
        busy5 = 0
        for i in range(210, len(t4) - 2):
            if t4[i] < busy5 or atr4[i] <= 0:
                continue
            if c4[i] > hi20[i] and c4[i] > e200_4[i]:
                ep = o4[i + 1]; d_sl = 2.0 * atr4[i]
                r1, xt = sim_bars_slfirst(t4, o4, h4, l4, c4, i + 1, "long", ep - d_sl, atr4[i], 3.0, 90, cost_bp=sp, use_chand=False)
                r2, _ = sim_bars_slfirst(t4, o4, h4, l4, c4, i + 1, "long", ep - d_sl, atr4[i], 3.0, 90, cost_bp=sp2, use_chand=False)
                rows.append({"strat": "I5_H4_DON20_L_3R", "sym": sym, "side": "long", "ts_entry": int(t4[i + 1]), "xt": xt, "r": r1, "r2": r2})
                busy5 = xt

    D = pd.DataFrame(rows)
    D.to_parquet(REPO / "research" / "mt5_indices_metals_trades.parquet", index=False)
    print("=== FUNDEDNEXT REAL INDICES + XAUUSD BACKTEST (2022-2026, MAX_OPEN=4, REAL SPREADS) ===")
    res = [eval_pack(D[D["strat"] == st], st, max_open=4) for st in sorted(D["strat"].unique())]
    sdf = pd.DataFrame(res).sort_values("tot", ascending=False)
    print(sdf.to_string(index=False))

    # Per-asset breakdown of best strategy
    best_st = str(sdf.iloc[0]["strat"])
    print(f"\n=== PER-ASSET BREAKDOWN: {best_st} ===")
    db = D[D["strat"] == best_st]
    for s in INDICES_CORE:
        gs = db[db["sym"] == s]
        if len(gs) == 0:
            continue
        r = gs["r"].to_numpy(float)
        te = gs["ts_entry"].to_numpy(np.int64)
        pf = r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))
        print(f"  {s:7s} (sp={SPREAD_BP[s]:4.2f}bp) | n={len(r):3d} WR={100*(r>0).mean():4.1f}% PF={pf:4.2f} Tot={r.sum():+6.1f}R | IS={r[te<TS_VA].sum():+5.1f} VA={r[(te>=TS_VA+PURGE)&(te<TS_OO)].sum():+5.1f} OO={r[te>=TS_OO+PURGE].sum():+5.1f}")


if __name__ == "__main__":
    main()

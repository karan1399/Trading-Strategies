"""Liquidation-Candle Breakout / Continuation Study (33 Crypto Assets, 542d, 100% Real Binance OI).

Exact mirror of SP_EMA1597 Reversal — tests joining momentum WITH the liquidation cascade:
  - SHORT Continuation (like RIVER 2026-12-21 02:30 screenshot):
      LONG liquidation spike (long_liq_z > Z_MIN) -> 30m close BELOW spike_low -> SHORT
  - LONG Continuation (short-squeeze breakout):
      SHORT liquidation spike (short_liq_z > Z_MIN) -> 30m close ABOVE spike_high -> LONG

Tests clean, orthogonal hypotheses across ALL 33 assets (OV19 + EXTRA14, OV25 subset highlighted):
  1. Unfiltered (Z>1.75 / Z>2.50)
  2. Trend-aligned (asset vs EMA1597, BTC vs EMA1597: 0% and -5%/+0.5%)
  3. Spot/Perp delta alignment (sd4h<0 S / sd4h>0 L; sp_imb1 alignment; prem_bp)
  4. OI change at spike & confirm (oi_c4_cf <= -0.5% vs >= 0.0% vs >= +0.5%)
  5. Spike weak close (bottom 50% S / top 50% L) & VolZ >= 1.5
  6. Fast cascade TTL (4 bars = 2h) vs 12 bars (6h)
  7. Exit comparison: CHAND_3.25_TP8 vs TP_2R vs TP_3R vs SL_SPIKE_PAD25
  8. Portfolio correlation & combined A/B on top of live SP_EMA1597 (OV25 C8)

Strictly causal, pessimistic SL-first 30m exit simulation, 10bp RT & 20bp+0.15R stress.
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

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE, lookup_ema_for_ts30
from research.backtest_expanded_crypto_33 import (
    BF5_DIR, CG_DIR, EXTRA14, EXTRA_OI_DIR, OV19,
    fetch_seeded_ema1597_fapi, sim_30m_chand8,
)
from research.exhaustive_coinglass_scan_542d import build_m30_ema_ext
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z

OV25 = set(OV19) | {"ARB", "ETC", "INJ", "OP", "SEI", "SUI"}


def sim_fixed_tp(
    op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, ts: np.ndarray,
    k0: int, side: str, sl_orig: float, tp_r: float, *, rt_bp: float = 10.0, slip_r: float = 0.0, max_bars: int = 240,
) -> tuple[float, int]:
    ep = float(op[k0]); risk = abs(ep - sl_orig)
    if risk <= 1e-12 or ep <= 0:
        return np.nan, int(ts[k0])
    fee_r = (rt_bp / 10000.0) * ep / risk
    is_l = side == "long"; sgn = 1.0 if is_l else -1.0
    tp_px = max(ep * 0.05, ep + sgn * tp_r * risk) if not is_l else ep + sgn * tp_r * risk
    k_end = min(len(ts) - 1, k0 + max_bars)
    for k in range(k0, k_end + 1):
        hk, lk = float(hi[k]), float(lo[k])
        if (is_l and lk <= sl_orig) or ((not is_l) and hk >= sl_orig):
            return float(-1.0 - slip_r - fee_r), int(ts[k])
        if (is_l and hk >= tp_px) or ((not is_l) and lk <= tp_px):
            return float(tp_r - fee_r), int(ts[k])
    return float((float(cl[k_end]) - ep) * sgn / risk - fee_r), int(ts[k_end])


def pack(d: pd.DataFrame, col_r: str = "r", col_r20: str = "r20", max_open: int = 6) -> dict[str, Any]:
    if len(d) < 10:
        return {"n": len(d), "wr": 0.0, "pf": 0.0, "tot": 0.0, "tot20": 0.0, "dd": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "dsr": 0.0}
    x = run_c6_portfolio(d.dropna(subset=[col_r]), col_r, "xt", max_open=max_open).sort_values("xt").reset_index(drop=True)
    if len(x) < 10:
        return {"n": len(x), "wr": 0.0, "pf": 0.0, "tot": 0.0, "tot20": 0.0, "dd": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "dsr": 0.0}
    r = x[col_r].to_numpy(float); r20 = x[col_r20].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64); xt = x["xt"].to_numpy(np.int64)
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    days = pd.Series(r).groupby(xt // 86400).sum()
    _, dsr = deflated_sharpe(days.to_numpy(float), m_trials=200)
    return {
        "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1), "pf": round(pf, 2),
        "tot": round(float(r.sum()), 1), "tot20": round(float(r20.sum()), 1), "dd": round(dd, 1),
        "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1),
        "dsr": round(100.0 * dsr, 1),
    }


def main() -> None:
    print("Loading BTC EMA1597 & r24h...", flush=True)
    b5_btc = pd.read_parquet(BF5_DIR / "BTCUSDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    btc_cg = pd.read_parquet(CG_DIR / "BTC_m30.parquet", columns=["ts", "close"]).sort_values("ts").reset_index(drop=True)
    bts30 = btc_cg["ts"].to_numpy(np.int64); bcl30 = btc_cg["close"].to_numpy(float)
    b_e1597 = lookup_ema_for_ts30(bts30, build_m30_ema_ext(b5_btc["ts"].to_numpy(np.int64), b5_btc["close"].to_numpy(float), bts30, bcl30, 1597), 1800)
    b_r24 = pd.Series(bcl30).pct_change(48).to_numpy() * 100.0
    btc_map = {int(bts30[i]): (float((bcl30[i] / b_e1597[i] - 1.0) * 100.0), float(b_r24[i])) for i in range(len(bts30)) if np.isfinite(b_e1597[i])}

    rows: list[dict[str, Any]] = []
    for sym in list(OV19) + list(EXTRA14):
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        vz = fast_posmed_z(qv, 288)
        fd = df["fut_delta_usd"].to_numpy(float)
        sd = df["spot_delta_usd"].to_numpy(float)
        sqv = df["spot_qvol"].to_numpy(float)
        prem_c = df["prem_close_bp"].to_numpy(float)
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd).rolling(8, min_periods=4).sum().to_numpy()
        fu_imb1 = np.where(qv > 0, fd / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd / sqv, np.nan)
        if sym in OV19:
            oi = df["oi_usd"].to_numpy(float)
            b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
            a_e1597 = lookup_ema_for_ts30(ts, build_m30_ema_ext(b5["ts"].to_numpy(np.int64), b5["close"].to_numpy(float), ts, cl, 1597), 1800)
        else:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            oi = np.array([oi_m.get(int(t), np.nan) for t in ts], dtype=float)
            a_e1597 = fetch_seeded_ema1597_fapi(sym, ts, cl)
        oi_c4 = pd.Series(oi).pct_change(4).to_numpy() * 100.0
        # Rec = (C-L)/(H-L): low rec (<0.5) = bearish weak close; high rec (>0.5) = bullish strong close
        rec = (cl - lo) / np.maximum(1e-12, hi - lo)

        skip = {"short": -1, "long": -1}
        for i in range(300, len(ts) - 5):
            # SHORT CONTINUATION: LONG_LIQ spike -> 30m close BELOW spike_low -> SHORT
            if i >= skip["short"] and np.isfinite(lz[i]) and lz[i] > 1.75:
                conf = -1; hie = hi[i]
                for j in range(i + 1, min(len(ts) - 4, i + 13)):
                    hie = max(hie, hi[j])
                    if cl[j] < lo[i]:
                        conf = j; break
                if conf >= 0 and atr[conf] > 0 and np.isfinite(a_e1597[conf]):
                    tc = int(ts[conf]); bd, br24 = btc_map.get(tc, (np.nan, np.nan))
                    ep = float(op[conf + 1]); at = float(atr[conf])
                    ad = (ep / a_e1597[conf] - 1.0) * 100.0
                    d_fl3 = max(3.0 * at, (hie + 0.25 * at) - ep)
                    d_sp = max(0.5 * at, (hi[i] + 0.25 * at) - ep)
                    r10, xt = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, "short", ep + d_fl3, at, rt_bp=10.0)
                    r20, _ = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, "short", ep + d_fl3, at, rt_bp=20.0, slip_r=0.15)
                    rt2, _ = sim_fixed_tp(op, hi, lo, cl, ts, conf + 1, "short", ep + d_fl3, 2.0, rt_bp=10.0)
                    rsp, _ = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, "short", ep + d_sp, at, rt_bp=10.0)
                    rows.append({
                        "sym": sym, "in25": int(sym in OV25), "side": "short", "ts_entry": tc + 1800, "xt": xt,
                        "z": float(lz[i]), "wait": conf - i, "vz_sp": float(vz[i]) if np.isfinite(vz[i]) else -9.0,
                        "rec_sp": float(rec[i]), "bd": bd, "ad": ad, "br24": br24,
                        "sd4h": float(sd4h[i]), "fd4h": float(fd4h[i]),
                        "sp_imb": float(sp_imb1[i]), "fu_imb": float(fu_imb1[i]),
                        "prem": float(prem_c[i]), "oi_sp": float(oi_c4[i]) if np.isfinite(oi_c4[i]) else np.nan,
                        "oi_cf": float(oi_c4[conf]) if np.isfinite(oi_c4[conf]) else np.nan,
                        "r": r10, "r20": r20, "rt2": rt2, "rsp": rsp,
                    })
                    skip["short"] = conf + 2

            # LONG CONTINUATION: SHORT_LIQ spike -> 30m close ABOVE spike_high -> LONG
            if i >= skip["long"] and np.isfinite(sz[i]) and sz[i] > 1.75:
                conf = -1; loe = lo[i]
                for j in range(i + 1, min(len(ts) - 4, i + 13)):
                    loe = min(loe, lo[j])
                    if cl[j] > hi[i]:
                        conf = j; break
                if conf >= 0 and atr[conf] > 0 and np.isfinite(a_e1597[conf]):
                    tc = int(ts[conf]); bd, br24 = btc_map.get(tc, (np.nan, np.nan))
                    ep = float(op[conf + 1]); at = float(atr[conf])
                    ad = (ep / a_e1597[conf] - 1.0) * 100.0
                    d_fl3 = max(3.0 * at, ep - (loe - 0.25 * at))
                    d_sp = max(0.5 * at, ep - (lo[i] - 0.25 * at))
                    r10, xt = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, "long", ep - d_fl3, at, rt_bp=10.0)
                    r20, _ = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, "long", ep - d_fl3, at, rt_bp=20.0, slip_r=0.15)
                    rt2, _ = sim_fixed_tp(op, hi, lo, cl, ts, conf + 1, "long", ep - d_fl3, 2.0, rt_bp=10.0)
                    rsp, _ = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, "long", ep - d_sp, at, rt_bp=10.0)
                    rows.append({
                        "sym": sym, "in25": int(sym in OV25), "side": "long", "ts_entry": tc + 1800, "xt": xt,
                        "z": float(sz[i]), "wait": conf - i, "vz_sp": float(vz[i]) if np.isfinite(vz[i]) else -9.0,
                        "rec_sp": float(rec[i]), "bd": bd, "ad": ad, "br24": br24,
                        "sd4h": float(sd4h[i]), "fd4h": float(fd4h[i]),
                        "sp_imb": float(sp_imb1[i]), "fu_imb": float(fu_imb1[i]),
                        "prem": float(prem_c[i]), "oi_sp": float(oi_c4[i]) if np.isfinite(oi_c4[i]) else np.nan,
                        "oi_cf": float(oi_c4[conf]) if np.isfinite(oi_c4[conf]) else np.nan,
                        "r": r10, "r20": r20, "rt2": rt2, "rsp": rsp,
                    })
                    skip["long"] = conf + 2

    D = pd.DataFrame(rows)
    D.to_parquet(REPO / "research" / "liq_continuation_33a_raw.parquet", index=False)
    print(f"\nTotal continuation events (33A, 542d): {len(D):,} (SHORT={sum(D.side=='short'):,}, LONG={sum(D.side=='long'):,})")

    S = D[D.side == "short"].copy()
    L = D[D.side == "long"].copy()

    print("\n=== 1. SHORT CONTINUATION (LONG_LIQ SPIKE -> CLOSE < SPIKE_LOW, LIKE RIVER 02:30!) — 33A, C6 ===")
    s_tests = [
        ("UNFILTERED Z>1.75",                  S),
        ("UNFILTERED Z>2.50",                  S[S.z > 2.50]),
        ("TREND: A<EMA1597",                   S[S.ad < 0.0]),
        ("TREND: BTC<0 & A<EMA1597",           S[(S.bd < 0.0) & (S.ad < 0.0)]),
        ("TREND: BTC<=-5% & A<EMA1597",        S[(S.bd <= -5.0) & (S.ad < 0.0)]),
        ("FAST TTL<=4b + BTC<0 & A<0",         S[(S.wait <= 4) & (S.bd < 0.0) & (S.ad < 0.0)]),
        ("WEAK CLOSE(rec<0.5) + BTC<0 & A<0",  S[(S.rec_sp < 0.5) & (S.bd < 0.0) & (S.ad < 0.0)]),
        ("SPOT SELL(sd4h<0) + BTC<0 & A<0",    S[(S.sd4h < 0) & (S.bd < 0.0) & (S.ad < 0.0)]),
        ("SPOT<FUT + BTC<0 & A<0",             S[(S.sp_imb < S.fu_imb) & (S.bd < 0.0) & (S.ad < 0.0)]),
        ("PREM<0 + BTC<0 & A<0",               S[(S.prem < 0) & (S.bd < 0.0) & (S.ad < 0.0)]),
        ("OI_CF<=-0.5% (flush) + BTC<0 & A<0", S[(S.oi_cf <= -0.5) & (S.bd < 0.0) & (S.ad < 0.0)]),
        ("OI_CF>=+0.5% (build) + BTC<0 & A<0", S[(S.oi_cf >= 0.5) & (S.bd < 0.0) & (S.ad < 0.0)]),
        ("VOLZ>=1.5 + BTC<0 & A<0",            S[(S.vz_sp >= 1.5) & (S.bd < 0.0) & (S.ad < 0.0)]),
        ("COMBO S1: BTC<=-5,A<0,sd<0,oi<=-.5", S[(S.bd <= -5.0) & (S.ad < 0.0) & (S.sd4h < 0) & (S.oi_cf <= -0.5)]),
        ("COMBO S2: BTC<=-5,A<0,sd<0,oi>=0",   S[(S.bd <= -5.0) & (S.ad < 0.0) & (S.sd4h < 0) & (S.oi_cf >= 0.0)]),
        ("COMBO S3: BTC<0,A<0,r24<0,oi<=-.5",  S[(S.bd < 0.0) & (S.ad < 0.0) & (S.br24 < 0) & (S.oi_cf <= -0.5)]),
        ("COMBO S4: BTC<0,A<0,Z>2.5,oi<=-.5",  S[(S.bd < 0.0) & (S.ad < 0.0) & (S.z > 2.5) & (S.oi_cf <= -0.5)]),
        ("COMBO S5: BTC<=-5,A<0,prem<0,rec<.5",S[(S.bd <= -5.0) & (S.ad < 0.0) & (S.prem < 0) & (S.rec_sp < 0.5)]),
        ("OV25 ONLY: BTC<=-5,A<0",             S[(S.in25 == 1) & (S.bd <= -5.0) & (S.ad < 0.0)]),
    ]
    for nm, sub in s_tests:
        p = pack(sub)
        print(f"  {nm:37s} | n={p['n']:4d} WR={p['wr']:4.1f}% PF={p['pf']:4.2f} Tot={p['tot']:+7.1f}R(20:{p['tot20']:+7.1f}) DD={p['dd']:6.1f} | IS={p['is']:+6.1f} VA={p['va']:+5.1f} OO={p['oo']:+6.1f} DC={p['dc']:+5.1f} | DSR={p['dsr']:4.1f}%")

    print("\n=== 2. LONG CONTINUATION (SHORT_LIQ SPIKE -> CLOSE > SPIKE_HIGH) — 33A, C6 ===")
    l_tests = [
        ("UNFILTERED Z>1.75",                  L),
        ("UNFILTERED Z>2.50",                  L[L.z > 2.50]),
        ("TREND: A>EMA1597",                   L[L.ad > 0.0]),
        ("TREND: BTC>0 & A>EMA1597",           L[(L.bd > 0.0) & (L.ad > 0.0)]),
        ("TREND: BTC>+0.5% & A>+0.5%",         L[(L.bd > 0.5) & (L.ad > 0.5)]),
        ("FAST TTL<=4b + BTC>0 & A>0",         L[(L.wait <= 4) & (L.bd > 0.0) & (L.ad > 0.0)]),
        ("STRONG CLOSE(rec>0.5)+BTC>0&A>0",    L[(L.rec_sp > 0.5) & (L.bd > 0.0) & (L.ad > 0.0)]),
        ("SPOT BUY(sd4h>0) + BTC>0 & A>0",     L[(L.sd4h > 0) & (L.bd > 0.0) & (L.ad > 0.0)]),
        ("SPOT>FUT + BTC>0 & A>0",             L[(L.sp_imb > L.fu_imb) & (L.bd > 0.0) & (L.ad > 0.0)]),
        ("PREM>0 + BTC>0 & A>0",               L[(L.prem > 0) & (L.bd > 0.0) & (L.ad > 0.0)]),
        ("OI_CF<=-0.5% (sqz) + BTC>0 & A>0",   L[(L.oi_cf <= -0.5) & (L.bd > 0.0) & (L.ad > 0.0)]),
        ("OI_CF>=+0.5% (build) + BTC>0 & A>0", L[(L.oi_cf >= 0.5) & (L.bd > 0.0) & (L.ad > 0.0)]),
        ("VOLZ>=1.5 + BTC>0 & A>0",            L[(L.vz_sp >= 1.5) & (L.bd > 0.0) & (L.ad > 0.0)]),
        ("COMBO L1: BTC>0.5,A>0.5,sd>0,oi>=0", L[(L.bd > 0.5) & (L.ad > 0.5) & (L.sd4h > 0) & (L.oi_cf >= 0.0)]),
        ("COMBO L2: BTC>0.5,A>0.5,sd>0,oi<-.5",L[(L.bd > 0.5) & (L.ad > 0.5) & (L.sd4h > 0) & (L.oi_cf <= -0.5)]),
        ("COMBO L3: BTC>0,A>0,r24>0,oi>=0.5",  L[(L.bd > 0.0) & (L.ad > 0.0) & (L.br24 > 0) & (L.oi_cf >= 0.5)]),
        ("COMBO L4: BTC>0,A>0,Z>2.5,oi>=0",    L[(L.bd > 0.0) & (L.ad > 0.0) & (L.z > 2.5) & (L.oi_cf >= 0.0)]),
        ("COMBO L5: BTC>0.5,A>0.5,prem>0,r>.5",L[(L.bd > 0.5) & (L.ad > 0.5) & (L.prem > 0) & (L.rec_sp > 0.5)]),
        ("OV25 ONLY: BTC>0.5,A>0.5",           L[(L.in25 == 1) & (L.bd > 0.5) & (L.ad > 0.5)]),
    ]
    for nm, sub in l_tests:
        p = pack(sub)
        print(f"  {nm:37s} | n={p['n']:4d} WR={p['wr']:4.1f}% PF={p['pf']:4.2f} Tot={p['tot']:+7.1f}R(20:{p['tot20']:+7.1f}) DD={p['dd']:6.1f} | IS={p['is']:+6.1f} VA={p['va']:+5.1f} OO={p['oo']:+6.1f} DC={p['dc']:+5.1f} | DSR={p['dsr']:4.1f}%")

    # 3. Tight Spike SL & Fixed 2R check on BTC-trend aligned continuation
    print("\n=== 3. SL & EXIT CHECK (BTC<=-5/A<0 S | BTC>0.5/A>0.5 L, 33A C6) ===")
    tr_both = pd.concat([S[(S.bd <= -5.0) & (S.ad < 0.0)], L[(L.bd > 0.5) & (L.ad > 0.5)]])
    for lbl, col in (("CHAND_3.25_TP8 (FL3 SL)", "r"), ("FIXED_TP_2R (FL3 SL)", "rt2"), ("CHAND_3.25_TP8 (Tight Spike SL)", "rsp")):
        p = pack(tr_both, col_r=col, col_r20="r20")
        print(f"  {lbl:33s} | n={p['n']:4d} WR={p['wr']:4.1f}% PF={p['pf']:4.2f} Tot={p['tot']:+7.1f}R DD={p['dd']:6.1f} | IS={p['is']:+6.1f} VA={p['va']:+5.1f} OO={p['oo']:+6.1f} DC={p['dc']:+5.1f}")

    # 4. Daily correlation vs live SP_EMA1597 OV25 reversal!
    rev = pd.read_parquet(REPO / "research" / "expanded_crypto_33_trades.parquet")
    rev25 = run_c6_portfolio(rev[(rev["grp"] == "OV19") | (rev["sym"].isin({"ARB","ETC","INJ","OP","SEI","SUI"}))].dropna(subset=["r"]), "r", "xt", max_open=8)
    best_s = S[(S.bd <= -5.0) & (S.ad < 0.0) & (S.sd4h < 0) & (S.oi_cf <= -0.5)]
    best_l = L[(L.bd > 0.5) & (L.ad > 0.5) & (L.sd4h > 0) & (L.oi_cf >= 0.0)]
    cont_c = run_c6_portfolio(pd.concat([best_s, best_l]).dropna(subset=["r"]), "r", "xt", max_open=6)
    all_d = np.arange(1751328000 // 86400, 1798156800 // 86400)
    dr = np.array([float(rev25.groupby(rev25["xt"].to_numpy(np.int64)//86400)["r"].sum().get(d, 0.0)) for d in all_d])
    dc_ = np.array([float(cont_c.groupby(cont_c["xt"].to_numpy(np.int64)//86400)["r"].sum().get(d, 0.0)) for d in all_d])
    corr = float(np.corrcoef(dr, dc_)[0, 1]) if dc_.std() > 0 else 0.0
    print(f"\n=== 4. CORRELATION vs LIVE SP_EMA1597 (OV25 C8 REVERSAL) ===")
    print(f"  Daily corr (Reversal OV25 vs Continuation S1+L1): {corr:+.3f} | Rev={dr.sum():+.1f}R | Cont={dc_.sum():+.1f}R | Sum={dr.sum()+dc_.sum():+.1f}R")


if __name__ == "__main__":
    main()

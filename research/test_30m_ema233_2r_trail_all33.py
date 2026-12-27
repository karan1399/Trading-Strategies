"""30m EMA(233) Directional Gate + 1:2 RR & Optimized Trailing Stop Study (ALL33 + OV19 + OV25, 542d).

User exact hypothesis:
  - Price > 30m EMA(233) -> LONG only
  - Price < 30m EMA(233) -> SHORT only
  - Compare Asset-only vs BTC+Asset EMA(233) vs BTC/Asset SMA(2200) vs BTC/Asset EMA(1597)
  - Test 9 exit modes focused on 1:2 RR + trailing optimization (fixed 2R, BE@1R/2R, locks, Chandelier, 50%/70% partials at 2R)
All strictly causal, pessimistic SL-first, exact 8h perpetual funding + 10bp & 20bp+0.15R stress, true all-calendar-day DSR & NW-HAC t-stat.
"""
from __future__ import annotations

import math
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

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA14, EXTRA_OI_DIR, OV19
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.redteam_edge_proof_all33 import nw_hac_tstat
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct

EXTRA6 = ("ARB", "ETC", "INJ", "OP", "SEI", "SUI")
OV25 = set(OV19) | set(EXTRA6)
ALL33 = list(OV19) + list(EXTRA14)
EXIT_MODES = (
    "FIXED_2R",
    "BE1R_TR1R_TP8",
    "LK2R_BE_TR1R",
    "LK2R_1R_TR1R",
    "LK2R_15R_TR05R",
    "LK2R_1R_CH25",
    "CHAND_3.25_TP8",
    "PART50_2R_CH325",
    "PART70_2R_CH325",
)


def sim_mode(
    op: np.ndarray, hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, ts: np.ndarray, fbp: np.ndarray,
    k0: int, side: str, sl_orig: float, atr: float, mode: str, *, rt_bp: float = 10.0, slip_r: float = 0.0, max_bars: int = 240,
) -> tuple[float, int]:
    ep = float(op[k0])
    risk = abs(ep - sl_orig)
    if risk <= 1e-12 or ep <= 0:
        return np.nan, int(ts[k0])
    fee_r = (rt_bp / 10000.0) * ep / risk
    is_l = side == "long"; sgn = 1.0 if is_l else -1.0
    tp_r = 2.0 if mode == "FIXED_2R" else 8.0
    tp_px = max(ep * 0.05, ep + sgn * tp_r * risk) if not is_l else ep + sgn * tp_r * risk
    tp2_px = max(ep * 0.05, ep + sgn * 2.0 * risk) if not is_l else ep + sgn * 2.0 * risk
    sl_cur = float(sl_orig); fav = ep; max_r = 0.0; fund_bp = 0.0
    part_frac = 0.50 if mode == "PART50_2R_CH325" else (0.70 if mode == "PART70_2R_CH325" else 0.0)
    took_part = False
    locked_r = 0.0
    k_end = min(len(ts) - 1, k0 + max_bars)
    for k in range(k0, k_end + 1):
        if int(ts[k]) % 28800 == 0 and np.isfinite(fbp[k]):
            fund_bp += float(fbp[k])
        hk, lk = float(hi[k]), float(lo[k])
        rem = 1.0 - (part_frac if took_part else 0.0)
        f_r = sgn * (fund_bp / 10000.0) * ep / risk
        # SL first (pessimistic)
        if (is_l and lk <= sl_cur) or ((not is_l) and hk >= sl_cur):
            rem_r = (sl_cur - ep) * sgn / risk - slip_r - fee_r - f_r
            return float(locked_r + rem * rem_r), int(ts[k])
        # Partial 2R take profit
        if part_frac > 0.0 and (not took_part):
            if (is_l and hk >= tp2_px) or ((not is_l) and lk <= tp2_px):
                took_part = True
                locked_r = part_frac * (2.0 - fee_r - f_r)
                # Move runner SL to BE (+0.0R)
                be = ep
                if (is_l and be > sl_cur) or ((not is_l) and be < sl_cur):
                    sl_cur = be
        # Full TP
        if (is_l and hk >= tp_px) or ((not is_l) and lk <= tp_px):
            rem_r = (tp_px - ep) * sgn / risk - fee_r - f_r
            return float(locked_r + (1.0 - (part_frac if took_part else 0.0)) * rem_r), int(ts[k])
        # Update favorable excursion for NEXT bar's trailing stop
        bf = hk if is_l else lk
        if (is_l and bf > fav) or ((not is_l) and bf < fav):
            fav = bf
        br = (fav - ep) * sgn / risk
        if br > max_r:
            max_r = br
        cand = None
        if mode == "BE1R_TR1R_TP8" and max_r >= 1.0:
            cand = ep + sgn * max(0.0, max_r - 1.0) * risk
        elif mode == "LK2R_BE_TR1R" and max_r >= 2.0:
            cand = ep + sgn * max(0.0, max_r - 1.0) * risk
        elif mode == "LK2R_1R_TR1R" and max_r >= 2.0:
            cand = ep + sgn * max(1.0, max_r - 1.0) * risk
        elif mode == "LK2R_15R_TR05R" and max_r >= 2.0:
            cand = ep + sgn * max(1.5, max_r - 0.5) * risk
        elif mode == "LK2R_1R_CH25" and max_r >= 2.0:
            ch = fav - sgn * 2.5 * atr
            fl = ep + sgn * 1.0 * risk
            cand = max(ch, fl) if is_l else min(ch, fl)
        elif mode in ("CHAND_3.25_TP8", "PART50_2R_CH325", "PART70_2R_CH325") and max_r >= 2.0:
            ch = fav - sgn * 3.25 * atr
            fl = ep + sgn * (0.0 if part_frac > 0.0 else 0.50) * risk
            cand = max(ch, fl) if is_l else min(ch, fl)
        if cand is not None:
            if (is_l and cand > sl_cur) or ((not is_l) and cand < sl_cur):
                sl_cur = cand
    rem = 1.0 - (part_frac if took_part else 0.0)
    f_r = sgn * (fund_bp / 10000.0) * ep / risk
    return float(locked_r + rem * ((float(cl[k_end]) - ep) * sgn / risk - fee_r - f_r)), int(ts[k_end])


def pack(df_: pd.DataFrame, all_days: np.ndarray, rc: str, rc20: str, xc: str) -> dict[str, Any]:
    if len(df_) < 15:
        return {"n": len(df_), "wr": 0.0, "pf": 0.0, "tot": 0.0, "t20": 0.0, "dd": 0.0, "sh": 0.0, "t": 0.0, "dsr": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0}
    x = run_c6_portfolio(df_.dropna(subset=[rc]), rc, xc, max_open=8).sort_values(xc).reset_index(drop=True)
    r = x[rc].to_numpy(float); r20 = x[rc20].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64); xd = x[xc].to_numpy(np.int64) // 86400
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    dser = pd.Series(r).groupby(xd).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    sd = float(np.std(dser, ddof=1))
    sh = float(np.mean(dser) / sd * math.sqrt(365.0)) if sd > 0 else 0.0
    tnw, _ = nw_hac_tstat(dser, lags=7)
    _, dsr = deflated_sharpe(dser, m_trials=400)
    return {
        "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1), "pf": round(pf, 2),
        "tot": round(float(r.sum()), 1), "t20": round(float(r20.sum()), 1), "dd": round(dd, 1),
        "sh": round(sh, 2), "t": round(tnw, 2), "dsr": round(100.0 * dsr, 1),
        "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1),
    }


def main() -> None:
    print("Pre-seeding ALL33 crypto assets...", flush=True)
    pre_cl = {s: (build_pre_ov19(s)[1] if s in OV19 else fetch_pre_30m(s, max_bars=4000)[1]) for s in ALL33}
    btc_df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    bts = btc_df["ts"].to_numpy(np.int64); bcl = btc_df["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_e233 = ema_dist_pct(pre_cl["BTC"], bcl, 233)
    b_e1597 = ema_dist_pct(pre_cl["BTC"], bcl, 1597)
    b_s2200 = sma_dist_pct(pre_cl["BTC"], bcl, 2200)

    print("Extracting PURE_OI BOS + simulating 9 exit modes (10bp+FUND & 20bp+0.15R+FUND)...", flush=True)
    rows: list[dict[str, Any]] = []
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = df["fund_bp"].to_numpy(float) if "fund_bp" in df.columns else np.zeros(len(ts))
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
        fd4h = pd.Series(df["fut_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(df["spot_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        prem_c = df["prem_close_bp"].to_numpy(float)
        sqv = df["spot_qvol"].to_numpy(float); sd_ = df["spot_delta_usd"].to_numpy(float)
        fu_imb1 = np.where(qv > 0, df["fut_delta_usd"].to_numpy(float) / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd_ / sqv, np.nan)
        oi_c4 = pd.Series(df["oi_usd"].to_numpy(float)).pct_change(4).to_numpy() * 100.0
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        a_e233 = ema_dist_pct(pre_cl[sym], cl, 233)
        a_e1597 = ema_dist_pct(pre_cl[sym], cl, 1597)
        a_s2200 = sma_dist_pct(pre_cl[sym], cl, 2200)

        sks = skl = -1
        for i in range(300, len(ts) - 5):
            for side in ("short", "long"):
                if side == "short":
                    if not (i >= sks and np.isfinite(sz[i]) and sz[i] > 1.75 and fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35):
                        continue
                    conf = -1; ext = hi[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        ext = max(ext, hi[j])
                        if cl[j] < lo[i]: conf = j; break
                    sks = (conf if conf >= 0 else i) + 2
                    if conf < 0 or not (np.isfinite(oi_c4[conf]) and oi_c4[conf] <= -0.5):
                        continue
                else:
                    if not (i >= skl and np.isfinite(lz[i]) and lz[i] > 1.75 and rsi[i] > 52.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i] and np.isfinite(oi_c4[i]) and oi_c4[i] > 0.0):
                        continue
                    conf = -1; ext = lo[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        ext = min(ext, lo[j])
                        if cl[j] > hi[i]: conf = j; break
                    skl = (conf if conf >= 0 else i) + 2
                    if conf < 0 or not (np.isfinite(oi_c4[conf]) and oi_c4[conf] >= 0.0):
                        continue
                if atr[conf] <= 0:
                    continue
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None:
                    continue
                ep = float(op[conf + 1]); at = float(atr[conf])
                d_sl = max(3.0 * at, ((ext + 0.25 * at) - ep) if side == "short" else (ep - (ext - 0.25 * at)))
                slp = ep + d_sl if side == "short" else ep - d_sl
                # Also test tight structural SL (EXT+0.25ATR, no 3ATR floor) for FIXED_2R only
                d_sl_t = max(0.5 * at, ((ext + 0.25 * at) - ep) if side == "short" else (ep - (ext - 0.25 * at)))
                slp_t = ep + d_sl_t if side == "short" else ep - d_sl_t
                rec: dict[str, Any] = {
                    "sym": sym, "side": side, "ts_entry": tc + 1800,
                    "be233": float(b_e233[bi]), "ae233": float(a_e233[conf]),
                    "be1597": float(b_e1597[bi]), "ae1597": float(a_e1597[conf]),
                    "bs2200": float(b_s2200[bi]), "as2200": float(a_s2200[conf]),
                }
                for m in EXIT_MODES:
                    r10, xt = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, m, rt_bp=10.0)
                    r20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, m, rt_bp=20.0, slip_r=0.15)
                    rec[f"r_{m}"] = r10; rec[f"r20_{m}"] = r20; rec[f"xt_{m}"] = xt
                rt10, xt_t = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp_t, at, "FIXED_2R", rt_bp=10.0)
                rt20, _ = sim_mode(op, hi, lo, cl, ts, fbp, conf + 1, side, slp_t, at, "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                rec["r_TIGHT_2R"] = rt10; rec["r20_TIGHT_2R"] = rt20; rec["xt_TIGHT_2R"] = xt_t
                rows.append(rec)

    D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    all_days = np.arange(int(D["ts_entry"].min() // 86400), int(D["xt_CHAND_3.25_TP8"].max() // 86400) + 1)

    def gates(df_: pd.DataFrame) -> list[tuple[str, pd.DataFrame]]:
        S, L = df_[df_.side == "short"], df_[df_.side == "long"]
        return [
            ("G1: 30m E233 ASSET ONLY",    pd.concat([S[S.ae233 < 0], L[L.ae233 > 0]])),
            ("G2: 30m E233 BTC+ASSET",     pd.concat([S[(S.be233 < 0) & (S.ae233 < 0)], L[(L.be233 > 0) & (L.ae233 > 0)]])),
            ("G3: 30m E233 BTC<=-2 / >+0", pd.concat([S[(S.be233 <= -2.0) & (S.ae233 < 0)], L[(L.be233 > 0) & (L.ae233 > 0)]])),
            ("G4: LIVE E1597 (-5/0 & .5)", pd.concat([S[(S.be1597 <= -5) & (S.ae1597 < 0)], L[(L.be1597 > 0.5) & (L.ae1597 > 0.5)]])),
            ("G5: SMA2200 (-5/0 & .5)",    pd.concat([S[(S.bs2200 <= -5) & (S.as2200 < 0)], L[(L.bs2200 > 0.5) & (L.as2200 > 0.5)]])),
        ]

    for unm, subD in [("ALL33 (ZERO SEL BIAS, 10bp+FUND)", D), ("OV25 (SELECTED +6, 10bp+FUND)", D[D.sym.isin(OV25)])]:
        print(f"\n=== {unm} ===")
        print(f"  {'Gate | Exit':44s} | {'n':>4} {'WR':>5} {'PF':>4} {'Tot':>7} {'20bp':>6} {'DD':>6} {'Sh':>4} {'NWt':>4} {'DSR':>5} | {'IS':>6} {'VA':>5} {'OO':>6} {'DC':>5}")
        print("  " + "-" * 126)
        for gnm, gdf in gates(subD):
            if gnm.startswith("G1:") or gnm.startswith("G2:") or gnm.startswith("G3:"):
                modes = EXIT_MODES + ("TIGHT_2R",)
            else:
                modes = ("FIXED_2R", "LK2R_1R_TR1R", "LK2R_15R_TR05R", "PART50_2R_CH325", "CHAND_3.25_TP8")
            for m in modes:
                p = pack(gdf, all_days, f"r_{m}", f"r20_{m}", f"xt_{m}")
                lbl = f"{gnm[:15]} | {m}"
                print(f"  {lbl:44s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['tot']:+6.1f}R {p['t20']:+6.1f} {p['dd']:5.1f} {p['sh']:4.2f} {p['t']:4.2f} {p['dsr']:4.1f}% | {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+5.1f}")
            print("  " + "-" * 126)


if __name__ == "__main__":
    main()

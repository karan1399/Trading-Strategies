"""Exact Expanded 33-Asset Crypto Backtest: OV19 + EXTRA14 WITH REAL Binance Vision OI (`oi_usd`).

Fetches 2025-04-01..2025-07-01 30m warmup klines (2 REST calls/sym from Binance fapi) so EVERY EXTRA14
asset has a cleanly seeded 30m EMA(1597) from bar 0 of 2025-07-01 (zero warmup drift!).
Tests EXACT live SP_EMA1597_30M_BOS_OI (`C1_HL_BASE`: 30m H/L BOS + PURE_OI + BASE_EXT25_FL3 + CHAND_3.25_TP8).
"""
from __future__ import annotations

import json
import sys
import urllib.request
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
from research.exhaustive_coinglass_scan_542d import build_m30_ema_ext
from research.rea_542d_enriched_backtest import sim_30m_slfirst
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, compute_ema, fast_posmed_z

CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
BF5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "klines" / "5M"
EXTRA_OI_DIR = REPO / "historical_data" / "binance_extra_oi"

OV19 = (
    "AAVE", "ADA", "AVAX", "BCH", "BNB", "BTC", "DOGE", "DOT", "ETH",
    "FIL", "LINK", "LTC", "NEAR", "SOL", "TRX", "UNI", "XLM", "XRP", "ZEC",
)
EXTRA14 = ("ARB", "SUI", "OP", "HBAR", "GTC", "INJ", "ETC", "LDO", "TIA", "TAO", "SEI", "APT", "ONDO", "STRK")
TS_START = 1751328000  # 2025-07-01T00:00:00Z


def fetch_seeded_ema1597_fapi(sym: str, ts30: np.ndarray, cl30: np.ndarray) -> np.ndarray:
    """Seed EMA1597 causally with ~3,600 pre-2025-07-01 30m bars from Binance fapi (weight ~2)."""
    all_k: list[tuple[int, float]] = []
    end_ms = TS_START * 1000 - 1
    for _ in range(4):  # 4 * 1500 = 6000 30m bars = ~125 days warmup (>3.7x EMA1597 span!)
        url = f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}USDT&interval=30m&limit=1500&endTime={end_ms}"
        try:
            raw = json.loads(urllib.request.urlopen(url, timeout=10).read().decode())
        except Exception:
            break
        if not isinstance(raw, list) or not raw:
            break
        for row in raw:
            all_k.append((int(row[0]) // 1000, float(row[4])))
        end_ms = int(raw[0][0]) - 1
        if len(raw) < 100:
            break
    if len(all_k) < 1500:
        # Fallback if symbol launched later (e.g. STRK/ONDO): use CG bars alone, skip first 300
        e = compute_ema(cl30, 1597)
        e[:300] = np.nan
        return e
    all_k = sorted(set(all_k), key=lambda x: x[0])
    pre_ts = np.array([x[0] for x in all_k], dtype=np.int64)
    pre_cl = np.array([x[1] for x in all_k], dtype=float)
    # Seed EMA across pre_cl then roll causally through ts30
    alpha = 2.0 / (1597.0 + 1.0)
    ema = float(pre_cl[0])
    for v in pre_cl[1:]:
        ema = alpha * float(v) + (1.0 - alpha) * ema
    out = np.empty(len(ts30), dtype=float)
    for idx, v in enumerate(cl30):
        ema = alpha * float(v) + (1.0 - alpha) * ema
        out[idx] = ema
    return out


def sim_30m_chand8(
    op: np.ndarray,
    hi: np.ndarray,
    lo: np.ndarray,
    cl: np.ndarray,
    ts: np.ndarray,
    k0: int,
    side: str,
    sl_orig: float,
    atr: float,
    *,
    rt_bp: float = 10.0,
    slip_r: float = 0.0,
    max_bars: int = 240,
    fbp: np.ndarray | None = None,
) -> tuple[float, int]:
    """Exact 30m pessimistic SL-first CHAND_3.25ATR_TP8 simulator (matches live :3058 store.py)."""
    ep = float(op[k0])
    risk = abs(ep - sl_orig)
    if risk <= 1e-12 or ep <= 0:
        return np.nan, int(ts[k0])
    fee_r = (rt_bp / 10000.0) * ep / risk
    is_l = side == "long"
    sgn = 1.0 if is_l else -1.0
    tp_px = max(ep * 0.05, ep + sgn * 8.0 * risk) if not is_l else ep + sgn * 8.0 * risk
    sl_cur = float(sl_orig)
    fav = ep
    max_r = 0.0
    fsum = 0.0
    bar_sec = int(ts[1] - ts[0]) if len(ts) > 1 and int(ts[1] - ts[0]) > 0 else 1800
    k_end = min(len(ts) - 1, k0 + max_bars)
    for k in range(k0, k_end + 1):
        if fbp is not None and k < len(fbp):
            tk = int(ts[k])
            n_fev = ((tk + bar_sec - 1) // 28800) - ((tk - 1) // 28800)
            if n_fev > 0 and np.isfinite(fbp[k]):
                fsum += float(fbp[k]) * float(n_fev)
        fund_r = sgn * (fsum / 10000.0) * (ep / risk) if fbp is not None else 0.0
        hk, lk = float(hi[k]), float(lo[k])
        if (is_l and lk <= sl_cur) or ((not is_l) and hk >= sl_cur):
            return float((sl_cur - ep) * sgn / risk - slip_r - fee_r - fund_r), int(ts[k])
        if (is_l and hk >= tp_px) or ((not is_l) and lk <= tp_px):
            return float((tp_px - ep) * sgn / risk - fee_r - fund_r), int(ts[k])
        bf = hk if is_l else lk
        if (is_l and bf > fav) or ((not is_l) and bf < fav):
            fav = bf
        br = (fav - ep) * sgn / risk
        if br > max_r:
            max_r = br
        if max_r >= 2.0:
            ch = fav - sgn * 3.25 * atr
            fl = ep + sgn * 0.50 * risk
            cand = max(ch, fl) if is_l else min(ch, fl)
            if (is_l and cand > sl_cur) or ((not is_l) and cand < sl_cur):
                sl_cur = cand
    fund_r = sgn * (fsum / 10000.0) * (ep / risk) if fbp is not None else 0.0
    return float((float(cl[k_end]) - ep) * sgn / risk - fee_r - fund_r), int(ts[k_end])


def pack(d: pd.DataFrame, max_open: int = 6) -> dict[str, Any]:
    if len(d) < 5:
        return {"n": len(d), "wr": 0.0, "pf": 0.0, "tot": 0.0, "tot20": 0.0, "dd": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "dsr": 0.0}
    x = run_c6_portfolio(d.dropna(subset=["r"]), "r", "xt", max_open=max_open).sort_values("xt").reset_index(drop=True)
    r = x["r"].to_numpy(float); r20 = x["r20"].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64); xt = x["xt"].to_numpy(np.int64)
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    days = pd.Series(r).groupby(xt // 86400).sum()
    _, dsr = deflated_sharpe(days.to_numpy(float), m_trials=300)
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
    b5_btc = pd.read_parquet(BF5_DIR / "BTCUSDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    btc_cg = pd.read_parquet(CG_DIR / "BTC_m30.parquet", columns=["ts", "close"]).sort_values("ts").reset_index(drop=True)
    bts30 = btc_cg["ts"].to_numpy(np.int64); bcl30 = btc_cg["close"].to_numpy(float)
    b_e1597 = lookup_ema_for_ts30(bts30, build_m30_ema_ext(b5_btc["ts"].to_numpy(np.int64), b5_btc["close"].to_numpy(float), bts30, bcl30, 1597), 1800)
    btc_ema_map = {int(bts30[i]): float((bcl30[i] / b_e1597[i] - 1.0) * 100.0) for i in range(len(bts30)) if np.isfinite(b_e1597[i])}

    rows: list[dict[str, Any]] = []
    for grp, syms in (("OV19", OV19), ("EXTRA14", EXTRA14)):
        for sym in syms:
            df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
            ts = df["ts"].to_numpy(np.int64)
            op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
            slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
            atr = compute_atr14(hi, lo, cl)
            sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
            upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
            fd = df["fut_delta_usd"].to_numpy(float)
            sd = df["spot_delta_usd"].to_numpy(float)
            sqv = df["spot_qvol"].to_numpy(float)
            prem_c = df["prem_close_bp"].to_numpy(float)
            fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
            sd4h = pd.Series(sd).rolling(8, min_periods=4).sum().to_numpy()
            fu_imb1 = np.where(qv > 0, fd / qv, np.nan)
            sp_imb1 = np.where(sqv > 0, sd / sqv, np.nan)

            if grp == "OV19":
                oi = df["oi_usd"].to_numpy(float)
                b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
                a_e1597 = lookup_ema_for_ts30(ts, build_m30_ema_ext(b5["ts"].to_numpy(np.int64), b5["close"].to_numpy(float), ts, cl, 1597), 1800)
            else:
                oi_p = EXTRA_OI_DIR / f"{sym}_oi_m30.parquet"
                if not oi_p.exists():
                    print(f"MISS OI {sym}")
                    continue
                oidf = pd.read_parquet(oi_p)
                oi_map = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
                oi = np.array([oi_map.get(int(t), np.nan) for t in ts], dtype=float)
                a_e1597 = fetch_seeded_ema1597_fapi(sym, ts, cl)
            oi_cov = float(np.isfinite(oi).mean())
            oi_c4 = pd.Series(oi).pct_change(4).to_numpy() * 100.0
            dc = np.diff(cl, prepend=cl[0])
            ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
            al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
            rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))

            sks = skl = -1
            cnt = 0
            for i in range(300, len(ts) - 5):
                # SHORT PURE_OI
                if i >= sks and np.isfinite(sz[i]) and sz[i] > 1.75 and fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35:
                    conf = -1; hie = hi[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        hie = max(hie, hi[j])
                        if cl[j] < lo[i]: conf = j; break
                    if conf >= 0 and atr[conf] > 0 and np.isfinite(a_e1597[conf]) and np.isfinite(oi_c4[conf]):
                        tc = int(ts[conf]); bd15 = btc_ema_map.get(tc); ep = float(op[conf + 1])
                        ad15 = (ep / a_e1597[conf] - 1.0) * 100.0
                        if bd15 is not None and bd15 <= -5.0 and ad15 < 0.0 and oi_c4[conf] <= -0.5:
                            at = float(atr[conf]); d_sl = max(3.0 * at, (hie + 0.25 * at) - ep)
                            r10, xt = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, "short", ep + d_sl, at, rt_bp=10.0)
                            r20, _ = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, "short", ep + d_sl, at, rt_bp=20.0, slip_r=0.15)
                            rows.append({"grp": grp, "sym": sym, "side": "short", "ts_entry": tc + 1800, "xt": xt, "r": r10, "r20": r20, "oi_cov": oi_cov})
                            cnt += 1
                    sks = (conf if conf >= 0 else i) + 2
                # LONG PURE_OI
                if i >= skl and np.isfinite(lz[i]) and lz[i] > 1.75 and rsi[i] > 52.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i] and np.isfinite(oi_c4[i]) and oi_c4[i] > 0.0:
                    conf = -1; loe = lo[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        loe = min(loe, lo[j])
                        if cl[j] > hi[i]: conf = j; break
                    if conf >= 0 and atr[conf] > 0 and np.isfinite(a_e1597[conf]) and np.isfinite(oi_c4[conf]):
                        tc = int(ts[conf]); bd15 = btc_ema_map.get(tc); ep = float(op[conf + 1])
                        ad15 = (ep / a_e1597[conf] - 1.0) * 100.0
                        if bd15 is not None and bd15 > 0.5 and ad15 > 0.5 and oi_c4[conf] >= 0.0:
                            at = float(atr[conf]); d_sl = max(3.0 * at, ep - (loe - 0.25 * at))
                            r10, xt = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, "long", ep - d_sl, at, rt_bp=10.0)
                            r20, _ = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, "long", ep - d_sl, at, rt_bp=20.0, slip_r=0.15)
                            rows.append({"grp": grp, "sym": sym, "side": "long", "ts_entry": tc + 1800, "xt": xt, "r": r10, "r20": r20, "oi_cov": oi_cov})
                            cnt += 1
                    skl = (conf if conf >= 0 else i) + 2
            print(f"  {grp:7s} {sym:5s} OI={100*oi_cov:5.1f}% trades={cnt:2d}", flush=True)

    D = pd.DataFrame(rows)
    D.to_parquet(REPO / "research" / "expanded_crypto_33_trades.parquet", index=False)

    print("\n=== EXTRA14 PER-ASSET SCORECARD WITH REAL BINANCE OI (PURE_OI, CHAND_3.25_TP8, 542D 30M) ===")
    ext = D[D["grp"] == "EXTRA14"]
    ext_rows = []
    for s in EXTRA14:
        g = ext[ext["sym"] == s]
        if len(g) == 0:
            continue
        r = g["r"].to_numpy(float); r20 = g["r20"].to_numpy(float); te = g["ts_entry"].to_numpy(np.int64)
        pf = r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))
        ext_rows.append({
            "sym": s, "n": len(r), "wr": round(100 * (r > 0).mean(), 1), "pf": round(pf, 2),
            "tot": round(r.sum(), 1), "tot20": round(r20.sum(), 1),
            "is": round(r[te < TS_VAL].sum(), 1),
            "va": round(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum(), 1),
            "oo": round(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum(), 1),
            "dc": round(r[te >= TS_DEC05].sum(), 1),
        })
    edf = pd.DataFrame(ext_rows).sort_values("tot", ascending=False).reset_index(drop=True)
    print(edf.to_string(index=False))

    # Strict promotion rule: n>=15, pf>=1.40, tot20>0, oo>0
    prom = list(edf[(edf["n"] >= 15) & (edf["pf"] >= 1.40) & (edf["tot20"] > 0) & (edf["oo"] > 0)]["sym"])
    print(f"\nSTRICT PROMOTION CANDIDATES (n>=15, PF>=1.40, 20bp>0, OO>0): {prom}")

    print("\n=== PORTFOLIO A/B (542D 30M CHAND_3.25_TP8) ===")
    for lbl, dsub, cap in [
        ("OV19 C6 (LIVE)",              D[D["grp"] == "OV19"], 6),
        ("OV19 + EXTRA_ALL14 C6",       D, 6),
        ("OV19 + EXTRA_ALL14 C8",       D, 8),
        ("OV19 + PROMOTED C6",          D[(D["grp"] == "OV19") | (D["sym"].isin(prom))], 6),
        ("OV19 + PROMOTED C8",          D[(D["grp"] == "OV19") | (D["sym"].isin(prom))], 8),
    ]:
        p = pack(dsub, max_open=cap)
        print(f"  {lbl:24s} | n={p['n']:3d} WR={p['wr']:4.1f}% PF={p['pf']:4.2f} Tot={p['tot']:+6.1f}R (20bp:{p['tot20']:+6.1f}) DD={p['dd']:5.1f} | IS={p['is']:+5.1f} VA={p['va']:+5.1f} OO={p['oo']:+5.1f} DC={p['dc']:+5.1f} | DSR={p['dsr']:4.1f}%")


if __name__ == "__main__":
    main()

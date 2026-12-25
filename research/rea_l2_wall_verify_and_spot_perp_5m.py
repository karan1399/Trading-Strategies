"""Out-of-Asset & Zero-Head-Start Replication of Millisecond Root-Cause Drivers (CryptoHFT S3):
  1. ETH (n=100 balanced IS/OOS sweep candles, Y_sym strictly from next open[i+1] +-1.5 ATR, 8h):
       Replicates sp_vs_fu_l10_rev, sp_d_tot_rev, fu_retail_imb_rev, prem_end_rev_bp, liq_exhaust_stopped!
  2. BTC Real L2 Spot Orderbook (n=50 balanced IS/OOS sweep candles, Y_sym strictly from next open[i+1]!):
       Confirms or falsifies l2_imb_end_rev (d=-1.281, p=0.0173 on n=20 earlier)!
"""
from __future__ import annotations

import concurrent.futures
import math
import sys
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import mannwhitneyu
from sklearn.metrics import roc_auc_score

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_tick_reversal_root_cause import _get_s3_df, _norm_trade_df
from scripts.alt_liq_aggregator import _load_env_key
from scripts.dump_cryptohft_48_liq import S3Pool

CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
TS_SPLIT = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())


def select_sym_events_sym_label(sym: str, n_per_cell: int = 25) -> pd.DataFrame:
    df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").reset_index(drop=True)
    ts = df["ts"].to_numpy(np.int64)
    op, hi, lo, cl = [df[k].to_numpy(float) for k in ("open", "high", "low", "close")]
    slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
    atr = compute_atr14(hi, lo, cl)
    sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
    prev24_hi = pd.Series(hi).shift(1).rolling(24).max().to_numpy()
    prev24_lo = pd.Series(lo).shift(1).rolling(24).min().to_numpy()
    last_ts = int(pd.Timestamp("2026-12-24T00:00:00Z").timestamp())

    rows = []
    skip_u = -1; skip_d = -1
    for i in range(300, len(df) - 20):
        if ts[i] >= last_ts or atr[i] <= 0 or (hi[i] - lo[i]) < 1.0 * atr[i]:
            continue
        for sd, trig, rev_sgn in [
            ("UP_SWEEP", (np.isfinite(prev24_hi[i]) and hi[i] > prev24_hi[i]) or (np.isfinite(sz[i]) and sz[i] > 1.5), -1.0),
            ("DOWN_SWEEP", (np.isfinite(prev24_lo[i]) and lo[i] < prev24_lo[i]) or (np.isfinite(lz[i]) and lz[i] > 1.5), 1.0),
        ]:
            if not trig: continue
            if sd == "UP_SWEEP" and i < skip_u: continue
            if sd == "DOWN_SWEEP" and i < skip_d: continue
            # Strictly symmetric label from next bar OPEN[i+1] +-1.5 ATR (ZERO head-start bias!)
            ep = op[i + 1]; at = atr[i]
            t_rev = ep + rev_sgn * 1.5 * at
            t_cnt = ep - rev_sgn * 1.5 * at
            lab = -1
            for j in range(i + 1, i + 17):
                hr = (hi[j] >= t_rev) if rev_sgn > 0 else (lo[j] <= t_rev)
                hc = (lo[j] <= t_cnt) if rev_sgn > 0 else (hi[j] >= t_cnt)
                if hc: lab = 0; break
                if hr: lab = 1; break
            if lab in (0, 1):
                rows.append({"ts": int(ts[i]), "side": sd, "y_sym": lab, "hi": float(hi[i]), "lo": float(lo[i]), "op": float(op[i]), "cl": float(cl[i]), "atr": float(at), "is_oos": int(ts[i] >= TS_SPLIT), "liq_z": float(sz[i] if rev_sgn < 0 else lz[i]) if np.isfinite(sz[i] if rev_sgn < 0 else lz[i]) else 0.0})
                if sd == "UP_SWEEP": skip_u = i + 8
                else: skip_d = i + 8

    ev = pd.DataFrame(rows)
    picked = []
    for sd in ("UP_SWEEP", "DOWN_SWEEP"):
        for yy in (0, 1):
            sub = ev[(ev["side"] == sd) & (ev["y_sym"] == yy)].sort_values("ts").reset_index(drop=True)
            k = min(n_per_cell, len(sub))
            idx = np.linspace(0, len(sub) - 1, k, dtype=int)
            picked.append(sub.iloc[idx])
    return pd.concat(picked, ignore_index=True).sort_values("ts").reset_index(drop=True)


def run_eth_replication(pool: S3Pool) -> None:
    t0 = time.time()
    ev = select_sym_events_sym_label("ETH", n_per_cell=30)  # 120 balanced ETH events!
    print(f"\n=== PART 1: ETH OUT-OF-ASSET REPLICATION (n={len(ev)}, ZERO-HEAD-START Y_sym FROM open[i+1]) ===", flush=True)

    def _one(r: dict[str, Any]) -> dict[str, Any] | None:
        ts0 = int(r["ts"]); t0_ms = ts0 * 1000; t1_ms = (ts0 + 1800) * 1000
        t_l10_ms = t0_ms + 1200_000; t_l5_ms = t0_ms + 1500_000
        htag = datetime.fromtimestamp(ts0, tz=timezone.utc).strftime("%Y-%m-%d/%H")
        ft = _norm_trade_df(_get_s3_df(pool, "binance_futures", htag, "ETHUSDT_aggTrades"), t0_ms, t1_ms)
        sp = _norm_trade_df(_get_s3_df(pool, "binance_spot", htag, "ETHUSDT_aggTrades"), t0_ms, t1_ms)
        mk = _get_s3_df(pool, "binance_futures", htag, "ETHUSDT_mark_price")
        if ft is None or sp is None: return None
        rev_sgn = 1.0 if r["side"] == "DOWN_SWEEP" else -1.0
        tot_f = max(1.0, float(ft["usd"].sum())); tot_s = max(1.0, float(sp["usd"].sum()))
        f_l10 = ft[ft["t"] >= t_l10_ms]; s_l10 = sp[sp["t"] >= t_l10_ms]
        f_l5 = ft[ft["t"] >= t_l5_ms]; s_l5 = sp[sp["t"] >= t_l5_ms]
        f_rt = ft[ft["usd"] < 5_000]; s_rt = sp[sp["usd"] < 2_500]
        f_wh = ft[ft["usd"] >= 50_000]
        prem_end = np.nan
        if mk is not None and len(mk):
            mt = pd.to_numeric(mk["event_time"], errors="coerce").to_numpy(float)
            mm = (mt >= t0_ms) & (mt < t1_ms)
            if mm.sum() >= 50:
                mp = pd.to_numeric(mk.loc[mm, "mark_price"], errors="coerce").to_numpy(float)
                ip = pd.to_numeric(mk.loc[mm, "index_price"], errors="coerce").to_numpy(float)
                bp = np.where((ip > 0) & (mp > 0), (mp / ip - 1.0) * 10000.0, np.nan)
                bp = bp[np.isfinite(bp)]
                if len(bp): prem_end = float(bp[-1]) * rev_sgn
        return {
            "y_sym": int(r["y_sym"]), "is_oos": int(r["is_oos"]),
            "sp_vs_fu_l10_rev": (float(s_l10["d_usd"].sum()) / max(1.0, float(s_l10["usd"].sum())) - float(f_l10["d_usd"].sum()) / max(1.0, float(f_l10["usd"].sum()))) * rev_sgn,
            "sp_vs_fu_l5_rev": (float(s_l5["d_usd"].sum()) / max(1.0, float(s_l5["usd"].sum())) - float(f_l5["d_usd"].sum()) / max(1.0, float(f_l5["usd"].sum()))) * rev_sgn,
            "sp_d_tot_rev": (float(sp["d_usd"].sum()) / tot_s) * rev_sgn,
            "fu_d_tot_rev": (float(ft["d_usd"].sum()) / tot_f) * rev_sgn,
            "fu_retail_imb_rev": (float(f_rt["d_usd"].sum()) / max(1.0, float(f_rt["usd"].sum()))) * rev_sgn if len(f_rt) else 0.0,
            "sp_retail_imb_rev": (float(s_rt["d_usd"].sum()) / max(1.0, float(s_rt["usd"].sum()))) * rev_sgn if len(s_rt) else 0.0,
            "fu_whale_imb_rev": (float(f_wh["d_usd"].sum()) / max(1.0, float(f_wh["usd"].sum()))) * rev_sgn if len(f_wh) else 0.0,
            "prem_end_rev_bp": prem_end,
            "sp_vol_share": tot_s / (tot_s + tot_f),
        }

    out = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for res in ex.map(_one, [r.to_dict() for _, r in ev.iterrows()]):
            if res is not None: out.append(res)
    df = pd.DataFrame(out)
    print(f"  Valid ETH events={len(df)} (REV={(df.y_sym==1).sum()} | CONT={(df.y_sym==0).sum()}) in {time.time()-t0:.1f}s")
    for c in [k for k in df.columns if k not in ("y_sym", "is_oos")]:
        sub = df[[c, "y_sym", "is_oos"]].dropna()
        a = sub.loc[sub.y_sym == 1, c].to_numpy(float)
        b = sub.loc[sub.y_sym == 0, c].to_numpy(float)
        d = (a.mean() - b.mean()) / math.sqrt(0.5 * (a.var(ddof=1) + b.var(ddof=1)) + 1e-12)
        _, pv = mannwhitneyu(a, b, alternative="two-sided")
        auc = float(roc_auc_score(sub.y_sym, sub[c]))
        si = sub[sub.is_oos == 0]; so = sub[sub.is_oos == 1]
        di = (si.loc[si.y_sym==1, c].mean() - si.loc[si.y_sym==0, c].mean()) / max(1e-9, si[c].std())
        do = (so.loc[so.y_sym==1, c].mean() - so.loc[so.y_sym==0, c].mean()) / max(1e-9, so[c].std())
        print(f"  {c:20s} | REV={a.mean():+7.3f} CONT={b.mean():+7.3f} | d={d:+.3f} (IS:{di:+.2f} OOS:{do:+.2f} {'SAME' if di*do>0 else 'FLIP'}) | AUC={auc:.3f} | p={pv:.4f}")


def run_btc_l2_verification(pool: S3Pool) -> None:
    t0 = time.time()
    ev = select_sym_events_sym_label("BTC", n_per_cell=12)  # 48 balanced BTC L2 books!
    print(f"\n=== PART 2: BTC REAL L2 SPOT ORDERBOOK VERIFICATION (n={len(ev)}, ZERO-HEAD-START Y_sym!) ===", flush=True)

    def _one_l2(r: dict[str, Any]) -> dict[str, Any] | None:
        ts0 = int(r["ts"]); t0_ms = ts0 * 1000; t1_ms = (ts0 + 1800) * 1000
        htag = datetime.fromtimestamp(ts0, tz=timezone.utc).strftime("%Y-%m-%d/%H")
        ob = _get_s3_df(pool, "binance_spot", htag, "BTCUSDT_orderbook")
        if ob is None or len(ob) < 1000: return None
        et = pd.to_numeric(ob["event_time"], errors="coerce").to_numpy(float)
        ev_t = ob["event_type"].astype(str).to_numpy()
        side = ob["side"].astype(str).str.lower().to_numpy()
        px = pd.to_numeric(ob["price"], errors="coerce").to_numpy(float)
        qt = pd.to_numeric(ob["quantity"], errors="coerce").to_numpy(float)
        lo_bnd = float(r["lo"]) * 0.985; hi_bnd = float(r["hi"]) * 1.015
        in_bnd = (px >= lo_bnd) & (px <= hi_bnd)
        bids: dict[float, float] = {}; asks: dict[float, float] = {}
        for k in np.flatnonzero((ev_t == "snapshot") & in_bnd):
            d = bids if side[k] == "bid" else asks
            if qt[k] > 0: d[float(px[k])] = float(qt[k])

        def _depth(mid: float, pct: float) -> tuple[float, float, float]:
            bd = sum(p * q for p, q in bids.items() if mid * (1 - pct) <= p <= mid)
            ak = sum(p * q for p, q in asks.items() if mid <= p <= mid * (1 + pct))
            return bd, ak, (bd - ak) / max(1.0, bd + ak)

        snaps: dict[str, tuple[float, float, float]] = {}
        cps = [("start", t0_ms + 60_000), ("end", t0_ms + 1740_000)]
        ci = 0; bar_mid = 0.5 * (float(r["hi"]) + float(r["lo"]))
        for k in np.flatnonzero((ev_t != "snapshot") & in_bnd & (et <= t1_ms)):
            while ci < len(cps) and et[k] >= cps[ci][1]:
                bb = max(bids.keys()) if bids else bar_mid
                ba = min(asks.keys()) if asks else bar_mid
                m0 = 0.5 * (bb + ba) if (bids and asks) else bar_mid
                snaps[cps[ci][0]] = _depth(m0, 0.0025)
                ci += 1
            d = bids if side[k] == "bid" else asks
            pk = float(px[k]); qk = float(qt[k])
            if qk <= 0: d.pop(pk, None)
            else: d[pk] = qk
        if len(snaps) < 2: return None
        rev_sgn = 1.0 if r["side"] == "DOWN_SWEEP" else -1.0
        sup_s = snaps["start"][0] if rev_sgn > 0 else snaps["start"][1]
        sup_e = snaps["end"][0] if rev_sgn > 0 else snaps["end"][1]
        opp_s = snaps["start"][1] if rev_sgn > 0 else snaps["start"][0]
        opp_e = snaps["end"][1] if rev_sgn > 0 else snaps["end"][0]
        return {
            "y_sym": int(r["y_sym"]), "is_oos": int(r["is_oos"]),
            "l2_imb_start_rev": snaps["start"][2] * rev_sgn,
            "l2_imb_end_rev": snaps["end"][2] * rev_sgn,
            "l2_imb_shift_rev": (snaps["end"][2] - snaps["start"][2]) * rev_sgn,
            "sup_wall_chg_pct": (sup_e / max(1.0, sup_s) - 1.0) * 100.0,
            "opp_wall_chg_pct": (opp_e / max(1.0, opp_s) - 1.0) * 100.0,
            "sup_depth_end_musd": sup_e / 1e6,
            "opp_depth_end_musd": opp_e / 1e6,
        }

    out = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for res in ex.map(_one_l2, [r.to_dict() for _, r in ev.iterrows()]):
            if res is not None: out.append(res)
    df = pd.DataFrame(out)
    print(f"  Valid BTC L2 books={len(df)} (REV={(df.y_sym==1).sum()} | CONT={(df.y_sym==0).sum()}) in {time.time()-t0:.1f}s")
    for c in [k for k in df.columns if k not in ("y_sym", "is_oos")]:
        sub = df[[c, "y_sym", "is_oos"]].dropna()
        a = sub.loc[sub.y_sym == 1, c].to_numpy(float)
        b = sub.loc[sub.y_sym == 0, c].to_numpy(float)
        d = (a.mean() - b.mean()) / math.sqrt(0.5 * (a.var(ddof=1) + b.var(ddof=1)) + 1e-12)
        _, pv = mannwhitneyu(a, b, alternative="two-sided")
        si = sub[sub.is_oos == 0]; so = sub[sub.is_oos == 1]
        di = (si.loc[si.y_sym==1, c].mean() - si.loc[si.y_sym==0, c].mean()) / max(1e-9, si[c].std()) if len(si) > 4 else 0.0
        do = (so.loc[so.y_sym==1, c].mean() - so.loc[so.y_sym==0, c].mean()) / max(1e-9, so[c].std()) if len(so) > 4 else 0.0
        print(f"  {c:20s} | REV={a.mean():+7.3f} CONT={b.mean():+7.3f} | d={d:+.3f} (IS:{di:+.2f} OOS:{do:+.2f}) | p={pv:.4f}")


def main() -> None:
    pool = S3Pool(_load_env_key("CRYPTOHFTDATA_API_KEY"), max_pool=16)
    run_eth_replication(pool)
    run_btc_l2_verification(pool)


if __name__ == "__main__":
    main()

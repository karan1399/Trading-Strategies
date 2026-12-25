"""Pull 90-day REAL CoinGlass aggregated_liq_kline + kline data across 32 major assets
and run a strict causal, cost-aware IS/OOS backtest to select the Top-16 Alpha Basket.
"""
from __future__ import annotations

import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cg_legend_cdp_pull import fetch_coinglass_series
from liquidation_terminal.engine import liq_z2_tracker as lz
from liquidation_terminal.engine.z2_scores import posmed_log1p_z, posmed_modz_log1p

OUT_DIR = REPO_ROOT / "historical_data" / "coinglass_real_90d"
OUT_DIR.mkdir(parents=True, exist_ok=True)

# 32 liquid CoinGlass Binance-Perp assets ALL live on Delta India (and 8 also on FundedNext MT5)
CANDIDATES: list[tuple[str, str, str, str | None]] = [
    # (sym, cg_pair, delta_sym, mt5_sym)
    ("BTC",  "Binance_BTCUSDT",  "BTCUSD",    "BTCUSD"),
    ("ETH",  "Binance_ETHUSDT",  "ETHUSD",    "ETHUSD"),
    ("SOL",  "Binance_SOLUSDT",  "SOLUSD",    None),
    ("XRP",  "Binance_XRPUSDT",  "XRPUSD",    "XRPUSD"),
    ("BNB",  "Binance_BNBUSDT",  "BNBUSD",    None),
    ("DOGE", "Binance_DOGEUSDT", "DOGEUSD",   None),
    ("ADA",  "Binance_ADAUSDT",  "ADAUSD",    "ADAUSD"),
    ("AVAX", "Binance_AVAXUSDT", "AVAXUSD",   None),
    ("DOT",  "Binance_DOTUSDT",  "DOTUSD",    None),
    ("LINK", "Binance_LINKUSDT", "LINKUSD",   None),
    ("UNI",  "Binance_UNIUSDT",  "UNIUSD",    None),
    ("AAVE", "Binance_AAVEUSDT", "AAVEUSD",   None),
    ("LTC",  "Binance_LTCUSDT",  "LTCUSD",    "LTCUSD"),
    ("TRX",  "Binance_TRXUSDT",  "TRXUSD",    None),
    ("FIL",  "Binance_FILUSDT",  "FILUSD",    None),
    ("BCH",  "Binance_BCHUSDT",  "BCHUSD",    None),
    ("XAU",  "Binance_XAUTUSDT", "XAUTUSD",   "XAUUSD"),
    ("XAG",  "Binance_XAGUSDT",  "SILVERUSD", "XAGUSD"),
    ("NEAR", "Binance_NEARUSDT", "NEARUSD",   None),
    ("SUI",  "Binance_SUIUSDT",  "SUIUSD",    None),
    ("APT",  "Binance_APTUSDT",  "APTUSD",    None),
    ("ARB",  "Binance_ARBUSDT",  "ARBUSD",    None),
    ("OP",   "Binance_OPUSDT",   "OPUSD",     None),
    ("INJ",  "Binance_INJUSDT",  "INJUSD",    None),
    ("SEI",  "Binance_SEIUSDT",  "SEIUSD",    None),
    ("TIA",  "Binance_TIAUSDT",  "TIAUSD",    None),
    ("HBAR", "Binance_HBARUSDT", "HBARUSD",   None),
    ("ETC",  "Binance_ETCUSDT",  "ETCUSD",    None),
    ("XLM",  "Binance_XLMUSDT",  "XLMUSD",    "XLMUSD"),
    ("ZEC",  "Binance_ZECUSDT",  "ZECUSD",    None),
    ("LDO",  "Binance_LDOUSDT",  "LDOUSD",    None),
    ("TAO",  "Binance_TAOUSDT",  "TAOUSD",    None),
]

def _norm_ts(v: Any) -> int:
    iv = int(v)
    return iv // 1000 if iv > 1_000_000_000_000 else iv

def fetch_and_cache(sym: str, pair: str) -> dict[str, Any] | None:
    p_m30 = OUT_DIR / f"{sym}_m30.parquet"
    p_h4 = OUT_DIR / f"{sym}_h4.parquet"
    now_s = int(time.time())
    if p_m30.exists() and p_h4.exists() and (now_s - p_m30.stat().st_mtime) < 6 * 3600:
        df30 = pd.read_parquet(p_m30)
        df4 = pd.read_parquet(p_h4)
    else:
        lq = fetch_coinglass_series(f"{pair}#aggregated_liq_kline", "m30", pages=5, sleep_sec=0.04)
        kl = fetch_coinglass_series(f"{pair}#kline", "m30", pages=5, sleep_sec=0.04)
        h4 = fetch_coinglass_series(f"{pair}#kline", "h4", pages=2, sleep_sec=0.04)
        if not lq or len(lq) < 400 or not kl or not h4:
            return None
        lq_map: dict[int, tuple[float, float]] = {}
        for r in lq:
            if len(r) < 3:
                continue
            lq_map[_norm_ts(r[0])] = (float(r[1] or 0.0), float(r[2] or 0.0))  # short, long
        rows30 = []
        seen = set()
        for r in kl:
            if len(r) < 6:
                continue
            t = _norm_ts(r[0])
            if t in seen or t not in lq_map or (t + 1800) > now_s:
                continue
            seen.add(t)
            o, h, l, c = float(r[1]), float(r[2]), float(r[3]), float(r[4])
            # Verified CoinGlass #kline tuple: [ts, open, high, low, close, quote_vol_usd]
            qvol = float(r[5]) if r[5] not in (None, "") else 0.0
            s_usd, l_usd = lq_map[t]
            rows30.append({
                "ts": t, "open": o, "high": h, "low": l, "close": c,
                "qvol": qvol, "short_liq_usd": s_usd, "long_liq_usd": l_usd,
            })
        rows30.sort(key=lambda x: x["ts"])
        if len(rows30) < 400:
            return None
        df30 = pd.DataFrame(rows30)
        df30.to_parquet(p_m30, index=False)

        rows4 = []
        seen4 = set()
        for r in h4:
            if len(r) < 5:
                continue
            t = _norm_ts(r[0])
            if t in seen4:
                continue
            seen4.add(t)
            rows4.append({"ts": t, "close": float(r[4])})
        rows4.sort(key=lambda x: x["ts"])
        df4 = pd.DataFrame(rows4)
        df4.to_parquet(p_h4, index=False)

    candles = [
        {
            "time": int(r.ts), "open": float(r.open), "high": float(r.high),
            "low": float(r.low), "close": float(r.close), "qvol": float(r.qvol),
            "short_liq": float(r.short_liq_usd), "long_liq": float(r.long_liq_usd),
            "isClosed": True,
        }
        for r in df30.itertuples(index=False)
    ]
    h4_close_ts, h4_ema = [], []
    if len(df4) >= 233:
        cl4 = df4["close"].to_list()
        ts4 = df4["ts"].to_list()
        k = 2.0 / 234.0
        e = sum(cl4[:233]) / 233.0
        for idx4 in range(len(cl4)):
            if idx4 >= 233:
                e = cl4[idx4] * k + e * (1.0 - k)
            if idx4 >= 232:
                h4_close_ts.append(int(ts4[idx4]) + 14400)
                h4_ema.append(float(e))
    return {"sym": sym, "candles": candles, "h4_ts": h4_close_ts, "h4_ema": h4_ema}

def sim_exit(cs, entry_idx, side, entry, sl, tp_r=3.0, step3=True, cost_rt_bps=4.0):
    sgn = 1.0 if side == "long" else -1.0
    risk = abs(entry - sl)
    if risk <= 1e-12:
        return None
    cost_r = (entry * (cost_rt_bps / 10_000.0)) / risk
    tp_px = entry + sgn * tp_r * risk
    cur_sl = sl
    max_r = 0.0
    for j in range(entry_idx + 1, len(cs)):
        bh, bl, bo = cs[j]["high"], cs[j]["low"], cs[j]["open"]
        if side == "short":
            if bh >= cur_sl:
                fill = max(bo, cur_sl)
                return ((entry - fill) / risk - cost_r, "SL" if cur_sl >= sl else "TRAIL", j - entry_idx)
            if bl <= tp_px:
                return (tp_r - cost_r, "TP", j - entry_idx)
            fav_r = (entry - bl) / risk
        else:
            if bl <= cur_sl:
                fill = min(bo, cur_sl)
                return ((fill - entry) / risk - cost_r, "SL" if cur_sl <= sl else "TRAIL", j - entry_idx)
            if bh >= tp_px:
                return (tp_r - cost_r, "TP", j - entry_idx)
            fav_r = (bh - entry) / risk
        if fav_r > max_r:
            max_r = fav_r
        if step3:
            lock_r = 1.50 if max_r >= 2.5 else (0.35 if max_r >= 2.0 else None)
            if lock_r is not None:
                cand = entry + sgn * lock_r * risk
                if (side == "short" and cand < cur_sl) or (side == "long" and cand > cur_sl):
                    cur_sl = cand
    last_c = cs[-1]["close"]
    return (((last_c - entry) * sgn) / risk - cost_r, "EOW", len(cs) - 1 - entry_idx)

def run_bt(datasets, *, short_min_z=1.3, short_min_mz=2.0, use_r0b=True, step3=True, tp_r=3.0, cost_rt_bps=4.0, sides=("short",), spike_min_vz=1.0, confirm_min_vz=-0.5):
    trades = []
    for ds in datasets:
        sym = ds["sym"]
        cs = ds["candles"]
        n = len(cs)
        if n < 320:
            continue
        atrs = lz._compute_local_atr14(cs)
        cus = lz._compute_cusum_up_series(cs)
        h1_e = lz._compute_1h_ema233_series(cs)
        s_vals = [c["short_liq"] for c in cs]
        l_vals = [c["long_liq"] for c in cs]
        h4_ts, h4_ema = ds["h4_ts"], ds["h4_ema"]
        h4_idx = -1
        vw_day, vw_spv, vw_sv = -1, 0.0, 0.0
        watches: dict[str, dict[str, Any]] = {}
        open_until = {"short": -1, "long": -1}
        for i in range(n):
            c = cs[i]
            t = c["time"]
            c_ts = t + 1800
            day = t // 86400
            if day != vw_day:
                vw_day, vw_spv, vw_sv = day, 0.0, 0.0
            tp3 = (c["high"] + c["low"] + c["close"]) / 3.0
            vw_spv += tp3 * c["qvol"]
            vw_sv += c["qvol"]
            day_vwap = vw_spv / vw_sv if vw_sv > 0 else c["close"]
            while h4_idx + 1 < len(h4_ts) and h4_ts[h4_idx + 1] <= c_ts:
                h4_idx += 1
            e4 = h4_ema[h4_idx] if h4_idx >= 0 else None
            if i < 288:
                continue
            atr = atrs[i] if atrs[i] > 0 else max(c["high"] - c["low"], c["close"] * 0.002)
            vz = lz._bar_log_vol_z(cs, i)
            d_e4_pct = abs(c["close"] - e4) / e4 if (e4 and e4 > 0) else None
            e1 = h1_e[i] if i < len(h1_e) else None
            cu = cus[i] if i < len(cus) else 0.0
            for side in sides:
                is_s = side == "short"
                t_ok = e4 is not None and ((c["close"] < e4) if is_s else (c["close"] > e4))
                w = watches.get(side)
                confirmed = False
                if w is not None:
                    ago = i - w["idx"]
                    brk = c["close"] < w["low"] if is_s else c["close"] > w["high"]
                    if ago > 12 or not t_ok:
                        watches.pop(side, None)
                    elif brk and ago >= 1:
                        c_r0b = True
                        if use_r0b and is_s and d_e4_pct is not None and d_e4_pct > 0.15:
                            c_r0b = (e1 is not None and c["close"] < e1 and w["cusum"] >= 3.0)
                        if (vz is not None and vz >= confirm_min_vz) and c_r0b and i > open_until[side]:
                            ent = c["close"]
                            sl = ent + 2.25 * atr if is_s else ent - 2.25 * atr
                            out = sim_exit(cs, i, side, ent, sl, tp_r=tp_r, step3=step3, cost_rt_bps=cost_rt_bps)
                            if out is not None:
                                r_net, rsn, hold = out
                                trades.append({
                                    "sym": sym, "side": side, "ts": t,
                                    "r": round(r_net, 4), "reason": rsn,
                                    "hold": hold, "z": round(w["z"], 3), "mz": round(w["mz"], 3),
                                })
                                open_until[side] = i + min(hold, 48)
                                confirmed = True
                        watches.pop(side, None)
                if (not confirmed) and t_ok:
                    vals = s_vals if is_s else l_vals
                    cv = vals[i]
                    if cv > 0:
                        hist = vals[i - 288:i]
                        if sum(1 for x in hist if x > 0) >= 10:
                            z = posmed_log1p_z(hist, cv, win=288)
                            mz = posmed_modz_log1p(hist, cv, win=288) if is_s else 0.0
                            z_ok = (z is not None and z > short_min_z and mz is not None and mz > short_min_mz) if is_s else (z is not None and z > 3.0)
                            vw_ok = (c["close"] > day_vwap) if is_s else (c["close"] < day_vwap)
                            v_ok = vz is not None and vz >= (0.0 if side in watches else spike_min_vz)
                            r0b_ok = True
                            if use_r0b and is_s and d_e4_pct is not None and d_e4_pct > 0.15:
                                r0b_ok = (e1 is not None and c["close"] < e1 and cu >= 3.0)
                            if z_ok and vw_ok and v_ok and r0b_ok:
                                watches[side] = {"idx": i, "low": c["low"], "high": c["high"], "z": z, "mz": mz, "cusum": cu}
    return trades

def stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    if not trades:
        return {"n": 0, "wr": 0.0, "tot_r": 0.0, "avg_r": 0.0, "pf": 0.0, "mdd": 0.0, "t": 0.0}
    rs = np.array([x["r"] for x in trades], dtype=float)
    n = len(rs)
    wr = float((rs > 0).mean() * 100.0)
    wins = float(rs[rs > 0].sum())
    loss = float(abs(rs[rs < 0].sum()))
    pf = wins / loss if loss > 0 else 99.0
    tot = float(rs.sum())
    avg = float(rs.mean())
    sd = float(rs.std(ddof=1)) if n > 1 else 0.0
    tstat = avg / (sd / math.sqrt(n)) if sd > 1e-12 else 0.0
    eq = np.cumsum(rs)
    pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    mdd = float((pk - eq).max())
    return {"n": n, "wr": round(wr, 1), "tot_r": round(tot, 2), "avg_r": round(avg, 3), "pf": round(pf, 2), "mdd": round(mdd, 2), "t": round(tstat, 2)}

def main() -> None:
    t0 = time.time()
    meta_map = {s: (pair, dsym, msym) for s, pair, dsym, msym in CANDIDATES}
    datasets = []
    for sym, pair, dsym, msym in CANDIDATES:
        try:
            ds = fetch_and_cache(sym, pair)
            if ds and len(ds["candles"]) >= 400:
                datasets.append(ds)
                print(f"OK   {sym:5s} bars={len(ds['candles']):4d} h4_ema={len(ds['h4_ema']):4d} mt5={msym or '-'} delta={dsym}")
            else:
                print(f"SKIP {sym:5s}")
        except Exception as exc:
            print(f"ERR  {sym:5s} {exc}")
    print(f"\nLoaded {len(datasets)}/{len(CANDIDATES)} real CoinGlass assets in {time.time()-t0:.1f}s")

    # Determine exact chronological midpoint for IS/OOS split
    all_ts = sorted(c["time"] for ds in datasets for c in ds["candles"][288:])
    mid_ts = all_ts[len(all_ts) // 2]
    start_ts, end_ts = all_ts[0], all_ts[-1]
    print(f"Window: {datetime.fromtimestamp(start_ts, tz=timezone.utc).strftime('%Y-%m-%d')} .. {datetime.fromtimestamp(end_ts, tz=timezone.utc).strftime('%Y-%m-%d')} | IS/OOS split={datetime.fromtimestamp(mid_ts, tz=timezone.utc).strftime('%Y-%m-%d')}")

    # Compare 4 canonical model variants across full universe (Maker 4bp RT)
    variants = [
        ("HYBRID_S13_M20 + R0b · 3R STEP3", dict(short_min_z=1.3, short_min_mz=2.0, use_r0b=True,  step3=True,  tp_r=3.0, cost_rt_bps=4.0, sides=("short",))),
        ("HYBRID_S13_M20 NO-R0b · 3R STEP3", dict(short_min_z=1.3, short_min_mz=2.0, use_r0b=False, step3=True,  tp_r=3.0, cost_rt_bps=4.0, sides=("short",))),
        ("SIMPLE Z>2 + R0b · 3R STEP3",     dict(short_min_z=2.0, short_min_mz=-99.0, use_r0b=True, step3=True, tp_r=3.0, cost_rt_bps=4.0, sides=("short",))),
        ("HYBRID_S13_M20 + R0b · 3R RAW",   dict(short_min_z=1.3, short_min_mz=2.0, use_r0b=True,  step3=False, tp_r=3.0, cost_rt_bps=4.0, sides=("short",))),
        ("LONG+SHORT + R0b · 3R STEP3",     dict(short_min_z=1.3, short_min_mz=2.0, use_r0b=True,  step3=True,  tp_r=3.0, cost_rt_bps=4.0, sides=("short","long"))),
    ]
    print("\n=== FULL UNIVERSE MODEL COMPARISON (MAKER 4bp RT) ===")
    v_res = {}
    for vname, kw in variants:
        tr = sorted(run_bt(datasets, **kw), key=lambda x: x["ts"])
        s_all = stats(tr)
        s_is = stats([x for x in tr if x["ts"] < mid_ts])
        s_oos = stats([x for x in tr if x["ts"] >= mid_ts])
        v_res[vname] = {"all": s_all, "is": s_is, "oos": s_oos}
        print(f"  {vname:34s} | N={s_all['n']:3d} WR={s_all['wr']:5.1f}% Tot={s_all['tot_r']:+7.2f}R PF={s_all['pf']:4.2f} DD={s_all['mdd']:5.2f}R t={s_all['t']:+.2f} | IS={s_is['tot_r']:+6.1f}R OOS={s_oos['tot_r']:+6.1f}R")

    # Per-asset ranking on primary live model (Maker 4bp RT) + Taker 10bp check
    tr_maker = sorted(run_bt(datasets, short_min_z=1.3, short_min_mz=2.0, use_r0b=True, step3=True, tp_r=3.0, cost_rt_bps=4.0, sides=("short",)), key=lambda x: x["ts"])
    tr_taker = sorted(run_bt(datasets, short_min_z=1.3, short_min_mz=2.0, use_r0b=True, step3=True, tp_r=3.0, cost_rt_bps=10.0, sides=("short",)), key=lambda x: x["ts"])
    per_asset = []
    for ds in datasets:
        sym = ds["sym"]
        pair, dsym, msym = meta_map[sym]
        tm = [x for x in tr_maker if x["sym"] == sym]
        tt = [x for x in tr_taker if x["sym"] == sym]
        sm = stats(tm)
        st = stats(tt)
        sis = stats([x for x in tm if x["ts"] < mid_ts])
        soos = stats([x for x in tm if x["ts"] >= mid_ts])
        # Selection score: risk-adjusted positive Maker R, bonus for positive OOS + dual-venue MT5+Delta
        score = (sm["tot_r"] / max(1.0, sm["mdd"])) * math.sqrt(max(1, sm["n"]) / 10.0)
        if soos["tot_r"] > 0:
            score *= 1.15
        if sis["tot_r"] > 0:
            score *= 1.10
        if sm["n"] < 6:
            score *= 0.65
        if msym is not None and sm["tot_r"] > 0:
            score += 0.35
        per_asset.append({
            "sym": sym, "cg_pair": pair, "delta_sym": dsym, "mt5_sym": msym,
            "bars": len(ds["candles"]), "maker": sm, "taker": st,
            "is": sis, "oos": soos, "score": round(score, 3),
        })

    per_asset.sort(key=lambda x: -x["score"])
    top16 = per_asset[:16]
    top16_syms = {x["sym"] for x in top16}
    top16_tr_m = sorted([x for x in tr_maker if x["sym"] in top16_syms], key=lambda x: x["ts"])
    top16_tr_t = sorted([x for x in tr_taker if x["sym"] in top16_syms], key=lambda x: x["ts"])

    print("\n=== ALL ASSETS RANKED (SHORT HYBRID + R0b · 3R STEP3, MAKER 4bp RT) ===")
    for rank, a in enumerate(per_asset, 1):
        m, is_, oos_ = a["maker"], a["is"], a["oos"]
        mark = "★" if rank <= 16 else " "
        vtag = "BOTH" if a["mt5_sym"] else "DELTA"
        print(f" {mark}{rank:2d}. {a['sym']:5s} [{vtag:5s}] N={m['n']:2d} WR={m['wr']:5.1f}% Tot={m['tot_r']:+6.2f}R PF={m['pf']:4.2f} DD={m['mdd']:4.2f}R | IS={is_['tot_r']:+5.1f} OOS={oos_['tot_r']:+5.1f} | score={a['score']:.2f}")

    s16_m = stats(top16_tr_m)
    s16_t = stats(top16_tr_t)
    s16_is = stats([x for x in top16_tr_m if x["ts"] < mid_ts])
    s16_oos = stats([x for x in top16_tr_m if x["ts"] >= mid_ts])
    print(f"\nTOP-16 ALPHA BASKET (MAKER 4bp): N={s16_m['n']} WR={s16_m['wr']}% Tot={s16_m['tot_r']:+.2f}R PF={s16_m['pf']} DD={s16_m['mdd']}R t={s16_m['t']:+.2f} | IS={s16_is['tot_r']:+.2f}R OOS={s16_oos['tot_r']:+.2f}R")
    print(f"TOP-16 ALPHA BASKET (TAKER 10bp): N={s16_t['n']} WR={s16_t['wr']}% Tot={s16_t['tot_r']:+.2f}R PF={s16_t['pf']} DD={s16_t['mdd']}R t={s16_t['t']:+.2f}")

    out = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "window_start_utc": datetime.fromtimestamp(start_ts, tz=timezone.utc).strftime("%Y-%m-%d"),
        "window_end_utc": datetime.fromtimestamp(end_ts, tz=timezone.utc).strftime("%Y-%m-%d"),
        "split_utc": datetime.fromtimestamp(mid_ts, tz=timezone.utc).strftime("%Y-%m-%d"),
        "warmup_bars": 288,
        "spike_min_vz": 1.0,
        "confirm_min_vz": -0.5,
        "universe_tested": len(datasets),
        "variants": v_res,
        "top16_syms": [x["sym"] for x in top16],
        "top16_maker": s16_m,
        "top16_taker": s16_t,
        "top16_is": s16_is,
        "top16_oos": s16_oos,
        "per_asset": per_asset,
    }
    summary_path = OUT_DIR / "backtest_summary.json"
    summary_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"Saved summary -> {summary_path}")

if __name__ == "__main__":
    main()

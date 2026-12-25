"""Explore & backtest MT5-tradable assets with real CoinGlass #aggregated_liq_kline data.

Runs the exact live :3058 Champion C model:
  CHAMPION_C_ALL32_MODZ30_WICK_VWAP11_R18_STRUCT20_TP6_STEP4R_TIER_NY1_OFF05
  - Pure ModZ > 3.0 (288-bar rolling posmed_modz_log1p)
  - UTC 00:00 reset VWAP HIGH_GE_CW 1.1 SD (wick >= VWAP +- 1.1 SD, close past VWAP)
  - VolZ spike >= 1.0, confirm >= -0.5
  - R0b stretch rescue > 18% from H4 EMA233 (needs H1 EMA233 + CUSUM >= 3.0)
  - Structural SL: max(2.0*ATR, min(4.5*ATR, spike_extreme +- 0.25*ATR))
  - TP 6.0R with STEP_4R trail (+2.0R->+0.35R, +2.5R->+1.50R, +3.5R->+2.50R)
  - Session tier: 1.0x NY (14-21 UTC), 0.5x Off-NY
Reports both Maker 4bp RT (apples-to-apples vs :3058 backtest_summary.json) AND
real FundedNext MT5 live spread RT cost + spread/SL ratio.
Also reports LONG side separately (same symmetric Champion C rules) for TradFi equity/index context.
"""
from __future__ import annotations

import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from liquidation_terminal.engine import liq_z2_tracker as lz
from liquidation_terminal.engine.z2_scores import posmed_log1p_z, posmed_modz_log1p
from research.optimize_coinglass_liq_bos_exhaustive import _h4_parquet_ema, _rsi14
from research.stage2_deep_quant_audit import sim_exit_ext
from research.stage3_vwap_band_optimization import _newey_west_t, attach_vwap_sd
from scripts.cg_legend_cdp_pull import fetch_coinglass_series

OUT_DIR = REPO_ROOT / "historical_data" / "coinglass_mt5_explore"
OUT_DIR.mkdir(parents=True, exist_ok=True)
EXISTING_DIR = REPO_ROOT / "historical_data" / "coinglass_real_90d"
SPLIT_REF_TS = int(datetime(2026, 11, 7, tzinfo=timezone.utc).timestamp())

# (label, cg_pair, mt5_sym, group, existing_sym_or_None)
UNIVERSE: list[tuple[str, str, str, str, str | None]] = [
    # --- Already integrated in :3058 for MT5 (8) ---
    ("BTC",      "Binance_BTCUSDT",   "BTCUSD", "INTEGRATED", "BTC"),
    ("ETH",      "Binance_ETHUSDT",   "ETHUSD", "INTEGRATED", "ETH"),
    ("XRP",      "Binance_XRPUSDT",   "XRPUSD", "INTEGRATED", "XRP"),
    ("XLM",      "Binance_XLMUSDT",   "XLMUSD", "INTEGRATED", "XLM"),
    ("ADA",      "Binance_ADAUSDT",   "ADAUSD", "INTEGRATED", "ADA"),
    ("LTC",      "Binance_LTCUSDT",   "LTCUSD", "INTEGRATED", "LTC"),
    ("XAU_XAUT", "Binance_XAUTUSDT",  "XAUUSD", "INTEGRATED", "XAU"),
    ("XAG",      "Binance_XAGUSDT",   "XAGUSD", "INTEGRATED", "XAG"),
    # --- Upgrade check on existing Gold ---
    ("XAU_BIN",  "Binance_XAUUSDT",   "XAUUSD", "UPGRADE_GOLD", None),
    # --- Already in :3058 32-asset universe, alias mismatch on MT5 ---
    ("DOGE",     "Binance_DOGEUSDT",  "DOGUSD", "CG32_ALIAS", "DOGE"),
    ("LINK",     "Binance_LINKUSDT",  "LNKUSD", "CG32_ALIAS", "LINK"),
    # --- New Crypto on MT5 ---
    ("XMR",      "Binance_XMRUSDT",   "XMRUSD", "NEW_CRYPTO", None),
    # --- New Commodities on MT5 ---
    ("USO_CL",   "Binance_CLUSDT",    "USOUSD", "NEW_COMMOD", None),
    ("UKO_BZ",   "Binance_BZUSDT",    "UKOUSD", "NEW_COMMOD", None),
    ("XPT",      "Binance_XPTUSDT",   "XPTUSD", "NEW_COMMOD", None),
    # --- New Index / Vol / FX Proxies on MT5 ---
    ("NDX_QQQ",  "Binance_QQQUSDT",   "NDX100", "NEW_INDEX", None),
    ("SPX_SPY",  "Binance_SPYUSDT",   "SPX500", "NEW_INDEX", None),
    ("US2K_IWM", "Binance_IWMUSDT",   "US2000", "NEW_INDEX", None),
    ("JP225_EWJ","Binance_EWJUSDT",   "JP225",  "NEW_INDEX", None),
    ("VIX_UVXY", "Binance_UVXYUSDT",  "VIX",    "NEW_INDEX", None),
    ("USDJPY",   "Bybit_USDJPYUSDT",  "USDJPY", "NEW_FX",    None),
    # --- New US Equities on MT5 ---
    ("NVDA",     "Binance_NVDAUSDT",  "NVDA",   "NEW_EQ_US", None),
    ("TSLA",     "Binance_TSLAUSDT",  "TSLA",   "NEW_EQ_US", None),
    ("GOOG",     "Binance_GOOGLUSDT", "GOOG",   "NEW_EQ_US", None),
    ("INTC",     "Binance_INTCUSDT",  "INTC",   "NEW_EQ_US", None),
    ("AMD",      "Binance_AMDUSDT",   "AMD",    "NEW_EQ_US", None),
    ("AAPL",     "Binance_AAPLUSDT",  "AAPL",   "NEW_EQ_US", None),
    ("META",     "Binance_METAUSDT",  "META",   "NEW_EQ_US", None),
    ("MSFT",     "Binance_MSFTUSDT",  "MSFT",   "NEW_EQ_US", None),
    ("AMZN",     "Binance_AMZNUSDT",  "AMZN",   "NEW_EQ_US", None),
    ("BABA",     "Binance_BABAUSDT",  "BABA",   "NEW_EQ_US", None),
    ("NFLX",     "Binance_NFLXUSDT",  "NFLX",   "NEW_EQ_US", None),
    ("KO",       "Binance_KOUSDT",    "KO",     "NEW_EQ_US", None),
    ("NKE",      "Binance_NKEUSDT",   "NKE",    "NEW_EQ_US", None),
    ("SPCX",     "Binance_SPCXUSDT",  "SPCX",   "NEW_EQ_US", None),
]


def _norm_ts(v: Any) -> int:
    iv = int(v)
    return iv // 1000 if iv > 1_000_000_000_000 else iv


def fetch_pair(label: str, cg_pair: str, existing_sym: str | None) -> tuple[pd.DataFrame | None, pd.DataFrame | None, str]:
    p30_new = OUT_DIR / f"{label}_m30.parquet"
    p4_new = OUT_DIR / f"{label}_h4.parquet"
    if p30_new.exists() and p4_new.exists():
        return pd.read_parquet(p30_new), pd.read_parquet(p4_new), "CACHE_NEW"
    # Pull fresh real CoinGlass (max 5 pages = up to ~5000 m30 bars, ~104d)
    kl = fetch_coinglass_series(f"{cg_pair}#kline", "m30", pages=5, sleep_sec=0.05)
    lq = fetch_coinglass_series(f"{cg_pair}#aggregated_liq_kline", "m30", pages=5, sleep_sec=0.05)
    h4 = fetch_coinglass_series(f"{cg_pair}#kline", "h4", pages=2, sleep_sec=0.05)
    if (not kl or not lq) and existing_sym:
        p30_ex = EXISTING_DIR / f"{existing_sym}_m30.parquet"
        p4_ex = EXISTING_DIR / f"{existing_sym}_h4.parquet"
        if p30_ex.exists() and p4_ex.exists():
            return pd.read_parquet(p30_ex), pd.read_parquet(p4_ex), "CACHE_EX"
    if not kl or not lq:
        return None, None, "EMPTY"

    lq_map: dict[int, tuple[float, float]] = {}
    for r in lq:
        if len(r) < 3 or r[0] is None:
            continue
        t = _norm_ts(r[0])
        lq_map[t] = (float(r[1] or 0.0), float(r[2] or 0.0))

    rows = []
    seen = set()
    for r in kl:
        if len(r) < 6 or r[0] is None or r[4] is None:
            continue
        t = _norm_ts(r[0])
        if t in seen:
            continue
        seen.add(t)
        slq, llq = lq_map.get(t, (0.0, 0.0))
        rows.append({
            "ts": t, "open": float(r[1]), "high": float(r[2]),
            "low": float(r[3]), "close": float(r[4]), "qvol": float(r[5] or 0.0),
            "short_liq_usd": slq, "long_liq_usd": llq,
        })
    df30 = pd.DataFrame(rows).sort_values("ts").reset_index(drop=True)
    # Trim leading bars before first liquidation data if asset has long pre-liq history?
    # Keep full kline so EMA/ATR warm up cleanly; report first_nz_ts honestly!
    h4_rows = []
    seen4 = set()
    for r in (h4 or []):
        if len(r) < 5 or r[0] is None or r[4] is None:
            continue
        t = _norm_ts(r[0])
        if t in seen4:
            continue
        seen4.add(t)
        h4_rows.append({"ts": t, "open": float(r[1]), "high": float(r[2]), "low": float(r[3]), "close": float(r[4])})
    df4 = pd.DataFrame(h4_rows).sort_values("ts").reset_index(drop=True) if h4_rows else pd.DataFrame(columns=["ts", "open", "high", "low", "close"])
    if len(df30) > 0:
        df30.to_parquet(p30_new, index=False)
    if len(df4) > 0:
        df4.to_parquet(p4_new, index=False)
    return df30, df4, "LIVE_CG"


def build_pre(label: str, df30: pd.DataFrame, df4: pd.DataFrame) -> dict[str, Any] | None:
    if df30 is None or len(df30) < 350:
        return None
    df30 = df30.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    cs = [
        {
            "time": int(r.ts), "open": float(r.open), "high": float(r.high),
            "low": float(r.low), "close": float(r.close), "qvol": float(r.qvol),
            "short_liq": float(r.short_liq_usd), "long_liq": float(r.long_liq_usd),
        }
        for r in df30.itertuples(index=False)
    ]
    n = len(cs)
    ts = np.array([c["time"] for c in cs], dtype=np.int64)
    o = np.array([c["open"] for c in cs], dtype=np.float64)
    h = np.array([c["high"] for c in cs], dtype=np.float64)
    l = np.array([c["low"] for c in cs], dtype=np.float64)
    cl = np.array([c["close"] for c in cs], dtype=np.float64)
    qv = np.array([c["qvol"] for c in cs], dtype=np.float64)
    slq = np.array([c["short_liq"] for c in cs], dtype=np.float64)
    llq = np.array([c["long_liq"] for c in cs], dtype=np.float64)

    atrs = np.array(lz._compute_local_atr14(cs), dtype=np.float64)
    atrs = np.where(atrs > 0, atrs, np.maximum(h - l, cl * 0.002))
    cus = np.array(lz._compute_cusum_up_series(cs), dtype=np.float64)
    h1_e = np.array([np.nan if x is None else float(x) for x in lz._compute_1h_ema233_series(cs)], dtype=np.float64)

    logqv = np.log1p(np.maximum(0.0, qv))
    vz = np.full(n, np.nan, dtype=np.float64)
    for i in range(48, n):
        w = logqv[i - 48:i]
        sd = w.std()
        if sd >= 1e-6:
            vz[i] = (logqv[i] - w.mean()) / sd

    sz = np.full(n, np.nan, dtype=np.float64)
    smz = np.full(n, np.nan, dtype=np.float64)
    lz_a = np.full(n, np.nan, dtype=np.float64)
    lmz = np.full(n, np.nan, dtype=np.float64)
    s_list = slq.tolist()
    l_list = llq.tolist()
    for i in range(288, n):
        if s_list[i] > 0.0:
            hist = s_list[i - 288:i]
            if sum(1 for x in hist if x > 0.0) >= 10:
                z = posmed_log1p_z(hist, s_list[i], win=288)
                mz = posmed_modz_log1p(hist, s_list[i], win=288)
                if z is not None:
                    sz[i] = z
                if mz is not None:
                    smz[i] = mz
        if l_list[i] > 0.0:
            hist = l_list[i - 288:i]
            if sum(1 for x in hist if x > 0.0) >= 10:
                z = posmed_log1p_z(hist, l_list[i], win=288)
                mz = posmed_modz_log1p(hist, l_list[i], win=288)
                if z is not None:
                    lz_a[i] = z
                if mz is not None:
                    lmz[i] = mz

    h4_len = len(df4) if df4 is not None else 0
    if df4 is not None and len(df4) >= 233:
        df4s = df4.sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        ema4_233 = _h4_parquet_ema(ts, df4s["ts"].to_numpy(dtype=np.int64), df4s["close"].to_numpy(dtype=np.float64), 233)
    else:
        ema4_233 = np.full(n, np.nan, dtype=np.float64)

    hours = ((ts % 86400) // 3600).astype(np.int32)
    nz_s = int((slq > 0).sum())
    nz_l = int((llq > 0).sum())
    nz_any = int(((slq > 0) | (llq > 0)).sum())
    first_nz_idx = next((idx for idx in range(n) if slq[idx] > 0 or llq[idx] > 0), None)
    d = {
        "sym": label, "n": n, "ts": ts, "o": o, "h": h, "l": l, "c": cl, "qv": qv,
        "slq": slq, "llq": llq, "atr": atrs, "cusum": cus, "ema1_233": h1_e,
        "ema4_233": ema4_233, "vz": vz, "sz": sz, "smz": smz, "lz": lz_a, "lmz": lmz,
        "hour": hours, "h4_bars": h4_len, "h4_valid": int(np.isfinite(ema4_233).sum()),
        "nz_s": nz_s, "nz_l": nz_l, "nz_any": nz_any,
        "first_ts": int(ts[0]), "last_ts": int(ts[-1]),
        "first_nz_ts": int(ts[first_nz_idx]) if first_nz_idx is not None else None,
        "bars_since_first_nz": (n - first_nz_idx) if first_nz_idx is not None else 0,
    }
    attach_vwap_sd([d])
    return d


def run_champ_c_side(
    d: dict[str, Any],
    *,
    side: str = "short",
    cost_rt_bps: float = 4.0,
    require_h4_ema: bool = True,
) -> list[dict[str, Any]]:
    is_s = side == "short"
    n = d["n"]
    ts, h, l, cl, atr = d["ts"], d["h"], d["l"], d["c"], d["atr"]
    vwap, vsd = d["vwap_utc"], d["vwap_sd"]
    vz = d["vz"]
    mz_arr = d["smz"] if is_s else d["lmz"]
    liq_arr = d["slq"] if is_s else d["llq"]
    cu, e1_arr, ema_arr, hour = d["cusum"], d["ema1_233"], d["ema4_233"], d["hour"]

    trades: list[dict[str, Any]] = []
    w = None
    open_until = -1
    for i in range(288, n - 1):
        px, hi, lo, ai = float(cl[i]), float(h[i]), float(l[i]), float(atr[i])
        vzi, vwi, sdi = float(vz[i]), float(vwap[i]), float(vsd[i])
        e4 = float(ema_arr[i])
        d_e4 = abs(px - e4) / e4 if (not math.isnan(e4) and e4 > 0.0) else math.nan
        e1 = float(e1_arr[i])
        cui = float(cu[i])
        is_ny = 14 <= int(hour[i]) < 21
        if require_h4_ema:
            t_ok = (not math.isnan(e4)) and ((px < e4) if is_s else (px > e4))
        else:
            t_ok = True
        confirmed = False
        if w is not None:
            ago = i - w["idx"]
            brk = (px < w["low"]) if is_s else (px > w["high"])
            if ago > 12 or not t_ok:
                w = None
            elif brk and ago >= 1:
                c_r0b = True
                if is_s and require_h4_ema and (not math.isnan(d_e4)) and d_e4 > 0.18:
                    c_r0b = (not math.isnan(e1)) and px < e1 and w["cusum"] >= 3.0
                if (not math.isnan(vzi)) and vzi >= -0.5 and c_r0b and i > open_until:
                    if is_s:
                        ds = abs((w["high"] + 0.25 * ai) - px)
                    else:
                        ds = abs(px - (w["low"] - 0.25 * ai))
                    dist = max(2.0 * ai, min(4.5 * ai, ds))
                    sl_px = (px + dist) if is_s else (px - dist)
                    sl_bps = (dist / px * 10000.0) if px > 0 else 0.0
                    rn, rsn, hold = sim_exit_ext(
                        d, i, side, px, sl_px, tp_r=6.0, trail_mode="STEP_4R", cost_rt_bps=cost_rt_bps
                    )
                    mult = 1.0 if is_ny else 0.5
                    trades.append({
                        "sym": d["sym"], "side": side, "ts": int(ts[i]),
                        "r": rn * mult, "r_raw": rn, "mult": mult, "reason": rsn,
                        "hold": hold, "sl_bps": sl_bps,
                    })
                    open_until = i + min(hold, 48)
                    confirmed = True
                w = None
        vw_ok = ((px > vwi) and (hi >= vwi + 1.1 * sdi)) if is_s else ((px < vwi) and (lo <= vwi - 1.1 * sdi))
        if (not confirmed) and t_ok and float(liq_arr[i]) > 0.0 and vw_ok:
            mz = float(mz_arr[i])
            if (not math.isnan(mz)) and mz > 3.0:
                need_vz = 0.0 if w is not None else 1.0
                if (not math.isnan(vzi)) and vzi >= need_vz:
                    r0b_ok = True
                    if is_s and require_h4_ema and (not math.isnan(d_e4)) and d_e4 > 0.18:
                        r0b_ok = (not math.isnan(e1)) and px < e1 and cui >= 3.0
                    if r0b_ok:
                        w = {"idx": i, "low": lo, "high": hi, "mz": mz, "cusum": cui}
    return trades


def summarize(tr: list[dict[str, Any]], split_ts: int) -> dict[str, Any]:
    if not tr:
        return {"n": 0, "wr": 0.0, "tot_r": 0.0, "avg_r": 0.0, "pf": 0.0, "mdd": 0.0, "t_hac": 0.0, "is_n": 0, "is_r": 0.0, "oos_n": 0, "oos_r": 0.0, "med_sl_bps": 0.0}
    tr = sorted(tr, key=lambda x: x["ts"])
    rs = np.array([x["r"] for x in tr], dtype=np.float64)
    tot = float(rs.sum())
    wr = float((rs > 0).mean() * 100.0)
    gp = float(rs[rs > 0].sum())
    gl = float(-rs[rs < 0].sum())
    pf = gp / gl if gl > 1e-12 else 99.0
    eq = np.cumsum(rs)
    pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    dd = float((pk - eq).max())
    is_r = [x["r"] for x in tr if x["ts"] < split_ts]
    oos_r = [x["r"] for x in tr if x["ts"] >= split_ts]
    return {
        "n": len(rs), "wr": round(wr, 1), "tot_r": round(tot, 2),
        "avg_r": round(tot / len(rs), 3), "pf": round(pf, 2), "mdd": round(dd, 2),
        "t_hac": round(_newey_west_t(rs), 2),
        "is_n": len(is_r), "is_r": round(sum(is_r), 2),
        "oos_n": len(oos_r), "oos_r": round(sum(oos_r), 2),
        "med_sl_bps": round(float(np.median([x["sl_bps"] for x in tr])), 1),
    }


def main() -> None:
    import MetaTrader5 as mt5
    mt5_specs: dict[str, dict[str, Any]] = {}
    if mt5.initialize():
        for _, _, msym, _, _ in UNIVERSE:
            if msym in mt5_specs:
                continue
            inf = mt5.symbol_info(msym)
            tk = mt5.symbol_info_tick(msym)
            mid = ((tk.bid + tk.ask) / 2.0) if (tk and tk.bid > 0 and tk.ask > 0) else 0.0
            sp_bps = ((tk.ask - tk.bid) / mid * 10000.0) if mid > 0 else 9999.0
            mt5_specs[msym] = {
                "sp_bps": round(sp_bps, 2),
                "mid": round(mid, 5),
                "vmin": float(inf.volume_min) if inf else None,
                "csize": float(inf.trade_contract_size) if inf else None,
                "path": inf.path if inf else "",
            }
        mt5.shutdown()

    t0 = time.time()
    print(f"Fetching real CoinGlass m30 (5 pages) + h4 (2 pages) for {len(UNIVERSE)} MT5-matched assets...")
    fetched: dict[str, tuple[pd.DataFrame | None, pd.DataFrame | None, str]] = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(fetch_pair, lbl, cgp, exs): lbl for lbl, cgp, _, _, exs in UNIVERSE}
        for fu in as_completed(futs):
            lbl = futs[fu]
            try:
                fetched[lbl] = fu.result()
            except Exception as e:
                print(f"  ERR {lbl}: {e}")
                fetched[lbl] = (None, None, f"ERR:{e}")
    print(f"Fetch done in {time.time()-t0:.1f}s\n")

    results = []
    hdr = (
        f"{'LBL':9s} {'MT5':7s} {'GRP':12s} {'BARS':>4s} {'NZ%':>5s} {'H4V':>4s} {'SPbp':>6s} | "
        f"{'S_N':>3s} {'S_WR':>5s} {'S_R4bp':>7s} {'S_PF':>4s} {'S_DD':>5s} {'S_MT5R':>7s} {'SP/SL':>5s} | "
        f"{'L_N':>3s} {'L_R4bp':>7s} {'L_MT5R':>7s}"
    )
    print(hdr)
    print("-" * len(hdr))
    for lbl, cgp, msym, grp, exs in UNIVERSE:
        df30, df4, src = fetched.get(lbl, (None, None, "MISSING"))
        sp = mt5_specs.get(msym, {}).get("sp_bps", 9999.0)
        d = build_pre(lbl, df30, df4)
        if d is None:
            print(f"{lbl:9s} {msym:7s} {grp:12s} {'0':>4s} {'-':>5s} {'-':>4s} {sp:6.1f} | src={src}")
            results.append({"label": lbl, "cg_pair": cgp, "mt5_sym": msym, "group": grp, "status": src, "bars": 0})
            continue
        # Dynamic chronological 50/50 split on bars after warmup (or 2026-11-07 if window spans it)
        start_eff = d["ts"][288] if d["n"] > 288 else d["ts"][0]
        end_eff = d["ts"][-1]
        split_ts = SPLIT_REF_TS if (start_eff < SPLIT_REF_TS < end_eff) else int((start_eff + end_eff) // 2)
        h4_ok = d["h4_valid"] >= 100
        # Exact Champion C SHORT (Maker 4bp & MT5 live spread RT)
        tr_s_4 = run_champ_c_side(d, side="short", cost_rt_bps=4.0, require_h4_ema=h4_ok)
        tr_s_mt = run_champ_c_side(d, side="short", cost_rt_bps=sp, require_h4_ema=h4_ok)
        # Symmetric Champion C LONG (for TradFi bull-regime visibility!)
        tr_l_4 = run_champ_c_side(d, side="long", cost_rt_bps=4.0, require_h4_ema=h4_ok)
        tr_l_mt = run_champ_c_side(d, side="long", cost_rt_bps=sp, require_h4_ema=h4_ok)
        ms4 = summarize(tr_s_4, split_ts)
        msmt = summarize(tr_s_mt, split_ts)
        ml4 = summarize(tr_l_4, split_ts)
        mlmt = summarize(tr_l_mt, split_ts)
        sp_sl = (sp / ms4["med_sl_bps"]) if ms4["med_sl_bps"] > 0 else ((sp / ml4["med_sl_bps"]) if ml4["med_sl_bps"] > 0 else 0.0)
        nz_pct = 100.0 * d["nz_any"] / max(1, d["n"])
        first_dt = datetime.fromtimestamp(d["first_ts"], tz=timezone.utc).strftime("%m-%d")
        last_dt = datetime.fromtimestamp(d["last_ts"], tz=timezone.utc).strftime("%m-%d")
        fnz_dt = datetime.fromtimestamp(d["first_nz_ts"], tz=timezone.utc).strftime("%m-%d") if d["first_nz_ts"] else "NONE"
        print(
            f"{lbl:9s} {msym:7s} {grp:12s} {d['n']:4d} {nz_pct:4.1f}% {d['h4_valid']:4d} {sp:6.1f} | "
            f"{ms4['n']:3d} {ms4['wr']:4.1f}% {ms4['tot_r']:+7.2f} {ms4['pf']:4.2f} {ms4['mdd']:5.2f} {msmt['tot_r']:+7.2f} {sp_sl:5.2f} | "
            f"{ml4['n']:3d} {ml4['tot_r']:+7.2f} {mlmt['tot_r']:+7.2f}  [{first_dt}..{last_dt}, nz0={fnz_dt}{'' if h4_ok else ',NO_H4E233'}]"
        )
        results.append({
            "label": lbl, "cg_pair": cgp, "mt5_sym": msym, "group": grp, "src": src,
            "bars": d["n"], "h4_bars": d["h4_bars"], "h4_valid": d["h4_valid"], "h4_ema_enforced": h4_ok,
            "nz_s": d["nz_s"], "nz_l": d["nz_l"], "nz_any": d["nz_any"], "nz_pct": round(nz_pct, 1),
            "first_utc": datetime.fromtimestamp(d["first_ts"], tz=timezone.utc).strftime("%Y-%m-%d"),
            "last_utc": datetime.fromtimestamp(d["last_ts"], tz=timezone.utc).strftime("%Y-%m-%d"),
            "first_nz_utc": datetime.fromtimestamp(d["first_nz_ts"], tz=timezone.utc).strftime("%Y-%m-%d") if d["first_nz_ts"] else None,
            "mt5_sp_bps": sp,
            "mt5_spec": mt5_specs.get(msym, {}),
            "sp_to_sl_ratio": round(sp_sl, 3),
            "short_4bp": ms4, "short_mt5sp": msmt,
            "long_4bp": ml4, "long_mt5sp": mlmt,
            "split_utc": datetime.fromtimestamp(split_ts, tz=timezone.utc).strftime("%Y-%m-%d"),
        })

    out_path = OUT_DIR / "results.json"
    out_path.write_text(json.dumps({
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "model": "CHAMPION_C_MODZ30_WICK_VWAP11_R18_STRUCT20_TP6_STEP4R_TIER_NY1_OFF05",
        "results": results,
    }, indent=2), encoding="utf-8")
    print(f"\nSaved {out_path}")


if __name__ == "__main__":
    main()

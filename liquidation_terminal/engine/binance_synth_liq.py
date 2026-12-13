"""Pure-Binance Futures Synthetic Liquidation Builder, Live REST Collector & Z2+SQZ Scanner.

Constructs causal CoinGlass-concept synthetic liquidations strictly from Binance Futures data
(zero CoinGlass dependency):
  - 1m sequential drawdown/run-up & taker excess (from local parquet OR live /fapi/v1/klines)
  - 5m/15m/30m Open Interest flushes & Long/Short crowding (/futures/data/openInterestHist + top/global L/S)
  - 8h Funding priors (/fapi/v1/fundingRate)
  - Universal OI-normalized Orderflow Hurdle+GBDT + 4-tier resting leverage pool (`synth_liq_orderflow`)
  - Causal `posmed_log1p_z(W=288)` spike detector & `30M_DUAL_Z2_SQZ` signal evaluation (`liq_z2_tracker`).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
from typing import Any, Sequence
import urllib.parse

import duckdb
import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from liquidation_terminal.engine import liq_z2_tracker as z2_mod  # noqa: E402
from liquidation_terminal.engine import orderflow_liq_db as of_db  # noqa: E402
from liquidation_terminal.engine.synth_liq_orderflow import (  # noqa: E402
    TF_SECONDS,
    load_orderflow_bundle_for_symbol,
    predict_orderflow_liquidations_multires,
)

FAPI_BASE = "https://fapi.binance.com"
DEFAULT_CRYPTO_SYMS: tuple[str, ...] = z2_mod.ALL_Z2_SYMBOLS[:41]
def _binance_get(path: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> Any:
    from liquidation_terminal.server.inhouse_liq_engine import _http_get_json

    query = f"?{urllib.parse.urlencode(params)}" if params else ""
    return _http_get_json(f"{FAPI_BASE}{path}{query}", timeout=timeout)


def fetch_binance_klines(sym: str, interval: str = "30m", limit: int = 1000, end_ms: int | None = None) -> pd.DataFrame:
    """Fetch paginated closed+forming Binance USDT-M klines cleanly without third-party APIs."""
    pair = sym.upper() if sym.upper().endswith("USDT") else f"{sym.upper()}USDT"
    tf_map = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}
    step_ms = tf_map[interval] * 1000
    rows_all: dict[int, dict[str, Any]] = {}
    cur_end = end_ms
    rem = int(limit)
    while rem > 0:
        batch = min(1500, rem)
        p: dict[str, Any] = {"symbol": pair, "interval": interval, "limit": batch}
        if cur_end is not None:
            p["endTime"] = int(cur_end)
        raw = _binance_get("/fapi/v1/klines", p)
        if not isinstance(raw, list) or not raw:
            break
        for r in raw:
            ts = int(r[0]) // 1000
            rows_all[ts] = {
                "ts": ts,
                "o": float(r[1]),
                "h": float(r[2]),
                "l": float(r[3]),
                "c": float(r[4]),
                "vol": float(r[5]),
                "qvol": float(r[7]),
                "trades_cnt": int(r[8]),
                "tbv": float(r[9]),
                "tbv_qvol": float(r[10]),
            }
        oldest_ms = int(raw[0][0])
        if len(raw) < batch or oldest_ms <= step_ms:
            break
        cur_end = oldest_ms - 1
        rem -= len(raw)
    if not rows_all:
        return pd.DataFrame()
    return pd.DataFrame([rows_all[k] for k in sorted(rows_all)])


def fetch_binance_oi_and_ls(sym: str, period: str = "5m", limit: int = 500) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Fetch paginated Binance openInterestHist and globalLongShortAccountRatio (preferring 5m resolution)."""
    pair = sym.upper() if sym.upper().endswith("USDT") else f"{sym.upper()}USDT"
    oi_rows_map: dict[int, dict[str, Any]] = {}
    cur_end: int | None = None
    rem = max(1, int(limit))
    while rem > 0:
        batch = min(500, rem)
        p: dict[str, Any] = {"symbol": pair, "period": period, "limit": batch}
        if cur_end is not None:
            p["endTime"] = int(cur_end)
        oi_raw = _binance_get("/futures/data/openInterestHist", p)
        if not isinstance(oi_raw, list) or not oi_raw:
            break
        for r in oi_raw:
            if "timestamp" in r:
                ts_v = int(r["timestamp"]) // 1000
                oi_rows_map[ts_v] = {
                    "ts": ts_v,
                    "oi_coin": float(r["sumOpenInterest"]),
                    "oi_usd": float(r["sumOpenInterestValue"]),
                }
        oldest_ms = min(int(r["timestamp"]) for r in oi_raw if "timestamp" in r)
        if len(oi_raw) < batch or oldest_ms <= 60_000:
            break
        cur_end = oldest_ms - 1
        rem -= len(oi_raw)
    oi_df = pd.DataFrame([oi_rows_map[k] for k in sorted(oi_rows_map)]) if oi_rows_map else pd.DataFrame()

    ls_rows_map: dict[int, dict[str, Any]] = {}
    try:
        ls_cur_end: int | None = None
        ls_rem = max(1, int(limit))
        while ls_rem > 0:
            batch = min(500, ls_rem)
            p_ls: dict[str, Any] = {"symbol": pair, "period": period, "limit": batch}
            if ls_cur_end is not None:
                p_ls["endTime"] = int(ls_cur_end)
            ls_raw = _binance_get("/futures/data/globalLongShortAccountRatio", p_ls)
            if not isinstance(ls_raw, list) or not ls_raw:
                break
            for r in ls_raw:
                if "timestamp" in r and "longShortRatio" in r:
                    ts_v = int(r["timestamp"]) // 1000
                    ls_rows_map[ts_v] = {"ts": ts_v, "global_ls": float(r["longShortRatio"])}
            oldest_ms = min(int(r["timestamp"]) for r in ls_raw if "timestamp" in r)
            if len(ls_raw) < batch or oldest_ms <= 60_000:
                break
            ls_cur_end = oldest_ms - 1
            ls_rem -= len(ls_raw)
    except Exception:
        pass
    ls_df = pd.DataFrame([ls_rows_map[k] for k in sorted(ls_rows_map)]) if ls_rows_map else pd.DataFrame()
    return oi_df, ls_df


def fetch_binance_funding(sym: str, limit: int = 200) -> pd.DataFrame:
    pair = sym.upper() if sym.upper().endswith("USDT") else f"{sym.upper()}USDT"
    try:
        raw = _binance_get("/fapi/v1/fundingRate", {"symbol": pair, "limit": min(1000, limit)})
        rows = [{"fts": int(r["fundingTime"]) // 1000, "fr_o": float(r["fundingRate"])} for r in (raw or []) if "fundingTime" in r]
        return pd.DataFrame(rows).sort_values("fts").reset_index(drop=True) if rows else pd.DataFrame()
    except Exception:
        return pd.DataFrame()


def load_pure_binance_series(
    sym: str,
    tf: str = "30m",
    lookback_days: int = 30,
    live: bool = False,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Assemble pure-Binance target bars + 4H trend bars with zero CoinGlass inputs."""
    sym_u = sym.upper().replace("USDT", "").strip()
    tf_norm = tf.lower().strip()
    if tf_norm in ("30m", "m30"):
        tf_key, tf_sec, bn_int, oi_per = "m30", 1800, "30m", "30m"
    elif tf_norm in ("15m", "m15"):
        tf_key, tf_sec, bn_int, oi_per = "m15", 900, "15m", "15m"
    elif tf_norm in ("1h", "h1"):
        tf_key, tf_sec, bn_int, oi_per = "h1", 3600, "1h", "1h"
    elif tf_norm in ("4h", "h4"):
        tf_key, tf_sec, bn_int, oi_per = "h4", 14400, "4h", "4h"
    else:
        raise ValueError(f"Unsupported tf={tf}")

    k1_df = pd.DataFrame()
    m5_df = pd.DataFrame()
    fp_df = pd.DataFrame()
    bars = pd.DataFrame()
    t4h = pd.DataFrame()

    if live:
        need_bars = max(350, int(math.ceil(lookback_days * 86400 / tf_sec)))
        now_s = int(time.time())
        bars = fetch_binance_klines(sym_u, interval=bn_int, limit=need_bars)
        t4h = fetch_binance_klines(sym_u, interval="4h", limit=max(320, int(math.ceil(lookback_days * 6)) + 260))
        # Always pull native 5m OI/LSR matching compute_orderflow_liq_features (capped cleanly for Binance 30d history)
        need_5m = min(3000, max(500, lookback_days * 288))
        oi_df, ls_df = fetch_binance_oi_and_ls(sym_u, period="5m", limit=need_5m)
        fr_df = fetch_binance_funding(sym_u, limit=max(90, lookback_days * 3 + 10))
        # Fetch multi-day 1m candles cleanly (capped at 7d = 10,080 bars) to sharpen intrabar MDD/MRU
        try:
            need_1m = min(10080, max(1500, lookback_days * 1440))
            k1_live = fetch_binance_klines(sym_u, interval="1m", limit=need_1m)
            if not k1_live.empty:
                k1_live = k1_live[k1_live["ts"] + 60 <= now_s]
                if not k1_live.empty:
                    k1_df = k1_live.rename(columns={"ts": "bar_1m", "o": "open", "h": "high", "l": "low", "c": "close", "vol": "volume", "tbv": "taker_buy_vol", "trades_cnt": "count"})
        except Exception:
            pass
        if not bars.empty:
            bars["close_ts"] = bars["ts"] + tf_sec
            bars = bars[bars["close_ts"] <= now_s].reset_index(drop=True)
            if not t4h.empty:
                t4h = t4h[t4h["ts"] + 14400 <= now_s].reset_index(drop=True)
            if not oi_df.empty and not bars.empty:
                bars = pd.merge_asof(bars.sort_values("close_ts"), oi_df.rename(columns={"ts": "ots"}), left_on="close_ts", right_on="ots", direction="backward", tolerance=900, allow_exact_matches=False).rename(columns={"ots": "oi_observed_ts"})
                bars["oi_c"] = bars["oi_usd"]
                m5_df = oi_df.copy()
                if not ls_df.empty:
                    m5_df = pd.merge_asof(m5_df.sort_values("ts"), ls_df.rename(columns={"ts": "lts"}), left_on="ts", right_on="lts", direction="backward").drop(columns=["lts"])
            if not fr_df.empty and not bars.empty:
                bars = pd.merge_asof(bars.sort_values("ts"), fr_df, left_on="ts", right_on="fts", direction="backward").drop(columns=["fts"])
                bars["fr"] = bars["fr_o"]
    else:
        pair = f"{sym_u}USDT"
        from historical_data.paths import agg_tail_path, funding_path, klines_path, metrics_full_path

        k1_p = klines_path(pair, "1M", base_dir=of_db.BINANCE_FP_DIR)
        if k1_p.exists():
            con = duckdb.connect()
            try:
                max_ts = int(con.execute(f"SELECT COALESCE(MAX(bar_1m), 0) FROM '{str(k1_p)}'").fetchone()[0] or 0)
                min_ts = max(0, max_ts - lookback_days * 86400)
                min_h4 = max(0, max_ts - (lookback_days + 50) * 86400)
                k1_df = con.execute(
                    f"SELECT bar_1m, open, high, low, close, volume, taker_buy_vol, count FROM '{str(k1_p)}' WHERE bar_1m >= {int(min_ts)} ORDER BY bar_1m"
                ).fetchdf()
                if not k1_df.empty:
                    bars = con.execute(
                        f"""
                        SELECT (bar_1m // {tf_sec}) * {tf_sec} AS ts,
                               ((bar_1m // {tf_sec}) * {tf_sec}) + {tf_sec} AS close_ts,
                               arg_min(open, bar_1m) AS o, MAX(high) AS h, MIN(low) AS l, arg_max(close, bar_1m) AS c,
                               SUM(volume) AS vol, SUM(taker_buy_vol) AS tbv,
                               SUM(volume * close) AS qvol, SUM(taker_buy_vol * close) AS tbv_qvol,
                               SUM(count) AS trades_cnt
                        FROM k1_df GROUP BY 1, 2 ORDER BY 1
                        """
                    ).fetchdf()
                t4h = con.execute(
                    f"""
                    SELECT (bar_1m // 14400) * 14400 AS ts,
                           arg_min(open, bar_1m) AS o, MAX(high) AS h, MIN(low) AS l, arg_max(close, bar_1m) AS c
                    FROM '{str(k1_p)}' WHERE bar_1m >= {int(min_h4)}
                    GROUP BY 1 ORDER BY 1
                    """
                ).fetchdf()
                m5_p = metrics_full_path(pair, base_dir=of_db.BINANCE_FP_DIR)
                if m5_p.exists():
                    m5_df = con.execute(
                        f"SELECT ts, oi_coin, oi_usd, top_ls, global_ls FROM '{str(m5_p)}' WHERE ts >= {int(min_ts - 7200)} ORDER BY ts"
                    ).fetchdf()
                fr_p = funding_path(pair, base_dir=of_db.BINANCE_FP_DIR)
                if fr_p.exists() and not bars.empty:
                    fr_df = con.execute(f"SELECT ts AS fts, funding_rate AS fr_o FROM '{str(fr_p)}' ORDER BY ts").fetchdf()
                    bars = pd.merge_asof(bars.sort_values("ts"), fr_df, left_on="ts", right_on="fts", direction="backward").drop(columns=["fts"])
                    bars["fr"] = bars["fr_o"]
                fp_p = agg_tail_path(pair, base_dir=of_db.BINANCE_FP_DIR)
                if fp_p.exists():
                    fp_df = con.execute(
                        f"SELECT bar_1m, buy_usd, sell_usd FROM '{str(fp_p)}' WHERE bar_1m >= {int(min_ts)}"
                    ).fetchdf()
            finally:
                con.close()
            if not bars.empty and not m5_df.empty:
                bars = pd.merge_asof(
                    bars.sort_values("close_ts"), m5_df.rename(columns={"ts": "mts"}),
                    left_on="close_ts", right_on="mts", direction="backward", tolerance=900, allow_exact_matches=False,
                ).drop(columns=["mts"])
                bars["oi_c"] = bars["oi_usd"]

    if bars.empty:
        return bars, t4h

    # Attach causal pure-Binance synthetic liquidation (`synth_of_l`, `synth_of_s`, `synth_eq_l`, `synth_eq_s`)
    bundle = load_orderflow_bundle_for_symbol(sym_u, prefer_oi_normalized_for_binance_only=True)
    syn = predict_orderflow_liquidations_multires(
        bars, tf_name=tf_key,
        k1_df=(k1_df if not k1_df.empty else None),
        metrics_5m_df=(m5_df if not m5_df.empty else None),
        footprint_df=(fp_df if not fp_df.empty else None),
        oi_is_coin=False,
        bundle=bundle,
        prefer_multi_venue=False,
    )
    bars["synth_eq_l"] = syn["eq_l"]
    bars["synth_eq_s"] = syn["eq_s"]
    bars["synth_of_l"] = syn["algo_l"]
    bars["synth_of_s"] = syn["algo_s"]
    bars["intra_mdd"] = syn["intra_mdd"]
    bars["intra_mru"] = syn["intra_mru"]

    from liquidation_terminal.engine.z2_scores import score_z2_bar
    score_inputs = bars[["ts", "qvol", "synth_of_l", "synth_of_s"]].rename(columns={
        "ts": "time", "synth_of_l": "synthLongLiqUsd", "synth_of_s": "synthShortLiqUsd",
    }).assign(liqSource="synth_of").to_dict("records")
    scores = [score_z2_bar(score_inputs, i, tf_sec) for i in range(len(score_inputs))]
    for side in ("long", "short"):
        bars[f"z_{side}_liq"] = [score[side]["z"] if score[side] else np.nan for score in scores]
        bars[f"z_{side}_eligible"] = [bool(score[side] and score[side]["eligible"]) for score in scores]
    return bars, t4h


def scan_binance_z2_signals(
    sym: str,
    tf: str = "30m",
    lookback_days: int = 30,
    live: bool = False,
) -> dict[str, Any]:
    """Scan pure-Binance synthetic liquidations through `30M_DUAL_Z2_SQZ` (`Z2` + `SQZ`)."""
    tf_norm = tf.lower().strip()
    if tf_norm not in ("30m", "m30"):
        return {
            "sym": sym.upper(),
            "ok": False,
            "error": f"30M_DUAL_Z2_SQZ requires 30m bars (got {tf})",
            "signals": [],
            "watches": [],
        }
    bars, t4h = load_pure_binance_series(sym, tf=tf, lookback_days=lookback_days, live=live)
    if bars.empty or t4h.empty:
        return {"sym": sym.upper(), "ok": False, "signals": [], "watches": []}
    cs = [
        {
            "time": int(r["ts"]),
            "open": float(r["o"]),
            "high": float(r["h"]),
            "low": float(r["l"]),
            "close": float(r["c"]),
            "qvol": float(r.get("qvol") or 0.0),
            "fr": float(r.get("fr_o") or 0.0),
            "liqSource": "synth_of",
            "synthLongLiqUsd": float(r["synth_of_l"]),
            "synthShortLiqUsd": float(r["synth_of_s"]),
            "isClosed": True,
        }
        for r in bars.to_dict("records")
    ]
    tcs = [
        {"time": int(r["ts"]), "open": float(r["o"]), "high": float(r["h"]), "low": float(r["l"]), "close": float(r["c"])}
        for r in t4h.to_dict("records")
    ]
    cutoff = int(bars["ts"].iloc[-1]) + 1800
    res = z2_mod.scan_candles_z2_state(sym, cs, tcs, cutoff, tail_is_forming=False)
    res["ok"] = True
    res["bars"] = len(bars)
    res["nz_l_pct"] = round(float((bars["synth_of_l"] > 0).mean() * 100.0), 1)
    res["nz_s_pct"] = round(float((bars["synth_of_s"] > 0).mean() * 100.0), 1)
    return res


def main() -> int:
    parser = argparse.ArgumentParser(description="Pure-Binance Synthetic Liquidation generator & Z2+SQZ scanner.")
    parser.add_argument("--syms", type=str, default="BTC,ETH,SOL,ADA,AVAX", help="Comma list or ALL_LOCAL / ALL_CRYPTO")
    parser.add_argument("--tf", type=str, default="30m", help="Timeframe: 15m, 30m, 1h, 4h")
    parser.add_argument("--days", type=int, default=30, help="Lookback days")
    parser.add_argument("--live", action="store_true", help="Pull fresh bars directly from Binance Futures REST API")
    args = parser.parse_args()

    raw_s = args.syms.strip().upper()
    if raw_s == "ALL_CRYPTO":
        syms = list(DEFAULT_CRYPTO_SYMS)
    elif raw_s == "ALL_LOCAL":
        from historical_data.paths import klines_path
        syms = [s for s in DEFAULT_CRYPTO_SYMS if klines_path(f"{s}USDT", "1M", base_dir=of_db.BINANCE_FP_DIR).exists()]
    else:
        syms = [s.strip() for s in raw_s.split(",") if s.strip()]

    tot_w = tot_l = 0
    tot_r = 0.0
    print(f"Running Pure-Binance Synth Liq ({args.tf}, {args.days}d, live={args.live}) across {len(syms)} symbols...", flush=True)
    with ThreadPoolExecutor(max_workers=4 if args.live else 2) as ex:
        futs = [(sym, ex.submit(scan_binance_z2_signals, sym, args.tf, args.days, args.live)) for sym in syms]
        for sym, fut in futs:
            try:
                res = fut.result()
            except Exception as exc:
                print(f"  {sym:8s} ERROR: {exc}", flush=True)
                continue
            if not res.get("ok"):
                print(f"  {sym:8s} unavailable", flush=True)
                continue
            sigs = res.get("signals", [])
            w = sum(1 for s in sigs if s.get("tradeStatus") == "TP")
            l = sum(1 for s in sigs if s.get("tradeStatus") == "SL")
            nr = sum(float(s.get("realizedR") or 0.0) for s in sigs if s.get("tradeStatus") in ("TP", "SL"))
            tot_w += w; tot_l += l; tot_r += nr
            ws_cnt = len(res.get("watches", []))
            print(
                f"  {sym:8s} bars={res['bars']:4d} nz(L/S)={res['nz_l_pct']:5.1f}%/{res['nz_s_pct']:5.1f}% "
                f"side={str(res.get('allowedSide')):<5s} watches={ws_cnt} sigs={len(sigs):2d} ({w}W/{l}L {nr:+6.2f}R)",
                flush=True,
            )
    cl = tot_w + tot_l
    print(f"TOTAL CLOSED ({args.tf}): {tot_w}W/{tot_l}L WR={(tot_w/cl*100 if cl else 0):.1f}% NetR={tot_r:+.2f}R", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

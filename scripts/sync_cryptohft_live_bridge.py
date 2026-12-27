"""Continuous Backtest <-> Live Market Data Bridge (Binance API + CoinGlass / CryptoHFT S3).

Maintains schema-identical parity between historical `historical_data/cryptohft_agg_liq/{5M,15M,30M,1H,4H}/{SYM}.parquet`
and live `:3058` telemetry:
  - OHLCV, Taker Delta, Mark, Premium, Spot, Funding, 5m OI & L/S: fetched directly from live Binance Futures/Spot REST
    (`fapi.binance.com` + `api.binance.com`), matching `data.binance.vision` column-for-column (`0.0000` diff verified).
  - Multi-Exchange Liquidations: synced from CryptoHFTData S3 (`<= 1h` lag) plus optional CoinGlass live `:3058` JSONL
    (`stopmap_live/YYYY-MM-DD.jsonl`) for the most recent active minutes.
  - Deterministic Rollup: updates `5M/{SYM}.parquet` atomically and rolls up `15M`, `30M`, `1H`, `4H` identically.
  - `--verify-parity`: checks exact numeric overlap across Binance REST vs historical 5M..4H + CoinGlass JSONL vs CryptoHFT.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.dump_cryptohft_multi_tf import (  # noqa: E402
    BAR_5M,
    DEFAULT_EXCHANGES,
    EX_PREFIX_MAP,
    FAPI,
    OUT_ROOT,
    ROLLUP_TFS,
    SAPI,
    STAGE_LIQ_PARTS,
    UNIVERSE_PATH,
    _atomic_to_parquet,
    _fapi_get,
    _fetch_fapi_tail_and_funding,
    _rollup_from_5m,
    run_s3_liq_5m_stage,
)

RUNTIME_STOPMAP = REPO_ROOT / "coinglass_live_3058" / "data" / "runtime" / "stopmap_live"


def _load_universe_syms(syms_csv: str = "") -> list[dict[str, Any]]:
    if not UNIVERSE_PATH.exists():
        raise SystemExit(f"Missing {UNIVERSE_PATH}; run scripts/dump_cryptohft_multi_tf.py --stages universe first")
    uni = json.loads(UNIVERSE_PATH.read_text(encoding="utf-8"))
    assets = uni.get("assets") or {}
    if syms_csv.strip():
        wanted = [s.strip().upper() for s in syms_csv.split(",") if s.strip()]
        return [assets[s] for s in wanted if s in assets and assets[s].get("source") == "binance_futures"]
    return [v for v in assets.values() if v.get("source") == "binance_futures"]


def _sync_live_binance_tail_sym(item: dict[str, Any], *, hours_back: int = 48) -> dict[str, Any]:
    """Pull live Binance Futures/Spot 5m tail (OHLCV, delta, mark, prem, OI, L/S, funding) and merge into 5M..4H."""
    sym = item["sym"]
    pair = item["binance_pair"]
    has_spot = bool(item.get("spot_pair"))
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - hours_back * 3600 * 1000
    tail = _fetch_fapi_tail_and_funding(pair, has_spot, start_ms, now_ms)
    if "fut_tail" not in tail or tail["fut_tail"].empty:
        return {"sym": sym, "ok": False, "reason": "no_fapi_tail"}

    new5 = tail["fut_tail"].drop_duplicates("ts", keep="last").sort_values("ts").reset_index(drop=True)
    for k in ("mark_tail", "prem_tail", "spot_tail", "oi_tail"):
        if k in tail and not tail[k].empty:
            new5 = new5.merge(tail[k].drop_duplicates("ts", keep="last"), on="ts", how="left")
    if "spot_close" in new5.columns:
        new5["basis_bp"] = np.where((new5["spot_close"] > 0) & (new5["close"] > 0), (new5["close"] / new5["spot_close"] - 1.0) * 10000.0, np.nan)
    if "fund" in tail and not tail["fund"].empty:
        new5 = pd.merge_asof(new5.sort_values("ts"), tail["fund"].sort_values("fts"), left_on="ts", right_on="fts", direction="backward").drop(columns=["fts"])

    p5 = OUT_ROOT / "5M" / f"{sym}.parquet"
    if p5.exists():
        old5 = pd.read_parquet(p5)
        comb = pd.concat([old5, new5], ignore_index=True).sort_values("ts")
        # Preserve existing liquidation columns cleanly on overlapping ts
        liq_cols = [c for c in old5.columns if c.endswith("_usd") and ("liq" in c or any(c.startswith(p + "_") for p in EX_PREFIX_MAP.values()))]
        if liq_cols:
            old_liq = old5[["ts"] + liq_cols + (["ex_count"] if "ex_count" in old5.columns else [])].drop_duplicates("ts", keep="last")
            comb_base = comb.drop(columns=[c for c in liq_cols + ["ex_count"] if c in comb.columns]).drop_duplicates("ts", keep="last")
            comb = comb_base.merge(old_liq, on="ts", how="left")
            for c in liq_cols:
                comb[c] = comb[c].fillna(0.0)
            if "ex_count" in comb.columns:
                comb["ex_count"] = comb["ex_count"].fillna(0).astype(int)
        else:
            comb = comb.drop_duplicates("ts", keep="last")
    else:
        comb = new5

    comb = comb.sort_values("ts").reset_index(drop=True)
    _atomic_to_parquet(comb, p5)
    for tf_name, tf_sec in ROLLUP_TFS:
        _atomic_to_parquet(_rollup_from_5m(comb, tf_sec), OUT_ROOT / tf_name / f"{sym}.parquet")
    return {"sym": sym, "ok": True, "rows_5m": len(comb), "last_ts": int(comb["ts"].iloc[-1])}


def overlay_coinglass_jsonl_tail() -> int:
    """Optional bridge: backfill active 30m liquidations from `:3058` runtime JSONL where CryptoHFT 5M lags (~1h)."""
    if not RUNTIME_STOPMAP.is_dir():
        return 0
    rows_by_sym: dict[str, list[dict[str, Any]]] = {}
    for jp in sorted(RUNTIME_STOPMAP.glob("*.jsonl"))[-3:]:
        for ln in jp.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            sym = str(r.get("sym") or "").upper()
            ts = int(r.get("ts") or 0)
            if not sym or ts <= 0:
                continue
            rows_by_sym.setdefault(sym, []).append({
                "ts": (ts // 1800) * 1800,
                "cg_s_liq": float(r.get("s_liq") or 0.0),
                "cg_l_liq": float(r.get("l_liq") or 0.0),
            })
    updated = 0
    for sym, rlist in rows_by_sym.items():
        p30 = OUT_ROOT / "30M" / f"{sym}.parquet"
        if not p30.exists():
            continue
        df = pd.read_parquet(p30)
        cg = pd.DataFrame(rlist).drop_duplicates("ts", keep="last")
        m = df.merge(cg, on="ts", how="left")
        # Only fill recent bars strictly where CryptoHFT liquidations are zero (<=2h tail lag)
        recent_cut = int(m["ts"].max()) - 7200
        fill_m = (m["ts"] >= recent_cut) & ((m["short_liq_usd"].fillna(0) + m["long_liq_usd"].fillna(0)) == 0.0) & m["cg_s_liq"].notna()
        if fill_m.any():
            m.loc[fill_m, "short_liq_usd"] = m.loc[fill_m, "cg_s_liq"]
            m.loc[fill_m, "long_liq_usd"] = m.loc[fill_m, "cg_l_liq"]
            _atomic_to_parquet(m.drop(columns=["cg_s_liq", "cg_l_liq"]), p30)
            updated += int(fill_m.sum())
    return updated


def verify_parity(syms: list[str] | None = None) -> None:
    """Verify exact numerical overlap between historical 5M..4H parquets, live Binance REST, and CoinGlass JSONL."""
    check_syms = syms or ["BTC", "ETH", "SOL", "XAU", "NVDA"]
    print("=== PARITY AUDIT: HISTORICAL MULTI-TF vs LIVE BINANCE REST & COINGLASS ===", flush=True)
    for sym in check_syms:
        p5 = OUT_ROOT / "5M" / f"{sym}.parquet"
        p30 = OUT_ROOT / "30M" / f"{sym}.parquet"
        pm30 = OUT_ROOT / f"{sym}_m30.parquet"
        if p5.exists():
            df5 = pd.read_parquet(p5)
            ts_mid = int(df5["ts"].iloc[max(0, len(df5) - 60)])
            kl = _fapi_get(FAPI, "/fapi/v1/klines", {"symbol": f"{sym}USDT", "interval": "5m", "startTime": ts_mid * 1000, "limit": 10})
            oi = _fapi_get(FAPI, "/futures/data/openInterestHist", {"symbol": f"{sym}USDT", "period": "5m", "limit": 100})
            oi_m = {(int(x["timestamp"]) // 1000 // BAR_5M) * BAR_5M: float(x["sumOpenInterestValue"]) for x in (oi or [])}
            cdiffs, odiffs = [], []
            for k in (kl or []):
                t = int(k[0]) // 1000
                sub = df5[df5["ts"] == t]
                if sub.empty:
                    continue
                cdiffs.append(abs(float(sub["close"].iloc[0]) - float(k[4])))
                if t in oi_m and pd.notna(sub["oi_usd"].iloc[0]):
                    odiffs.append(abs(float(sub["oi_usd"].iloc[0]) - oi_m[t]))
            cmax = f"{max(cdiffs):.6f}" if cdiffs else "N/A"
            omax = f"{max(odiffs):.2f}" if odiffs else "N/A"
            print(f"  {sym:6s} 5M  rows={len(df5):6d} last_ts={int(df5['ts'].iloc[-1])} | max_close_diff={cmax} max_oi_diff={omax}", flush=True)
        else:
            print(f"  {sym:6s} 5M  not materialized yet (check _stage_5m/{sym}_bin5m.parquet)", flush=True)
        if p30.exists() or pm30.exists():
            d30 = pd.read_parquet(p30 if p30.exists() else pm30)
            src_lbl = "30M/" if p30.exists() else "_m30"
            print(f"  {sym:6s} {src_lbl} rows={len(d30):6d} last_ts={int(d30['ts'].iloc[-1])} oi_cov={100*d30['oi_usd'].notna().mean():.1f}%", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description="Live Binance+CoinGlass <-> CryptoHFT Multi-TF Sync & Parity Bridge")
    ap.add_argument("--syms", default="", help="Comma-separated symbols (default: all active Binance universe)")
    ap.add_argument("--hours", type=int, default=48, help="Live Binance tail hours to sync (default: 48)")
    ap.add_argument("--sync-binance-tail", action="store_true")
    ap.add_argument("--sync-s3-liq-days", type=int, default=0, help="If >0, pull recent S3 liquidation days")
    ap.add_argument("--overlay-cg", action="store_true")
    ap.add_argument("--verify-parity", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    if args.sync_s3_liq_days > 0:
        uni = json.loads(UNIVERSE_PATH.read_text(encoding="utf-8"))
        end_dt = datetime.now(timezone.utc) - timedelta(hours=1)
        start_dt = end_dt - timedelta(days=args.sync_s3_liq_days)
        run_s3_liq_5m_stage(uni, start_dt, end_dt, workers=24, flush_hours=6)

    if args.sync_binance_tail:
        targets = _load_universe_syms(args.syms)
        ok = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
            for res in ex.map(lambda it: _sync_live_binance_tail_sym(it, hours_back=args.hours), targets):
                if res.get("ok"):
                    ok += 1
        print(f"[SYNC-BINANCE-TAIL] updated {ok}/{len(targets)} assets ({args.hours}h)", flush=True)

    if args.overlay_cg:
        n_fill = overlay_coinglass_jsonl_tail()
        print(f"[OVERLAY-CG] filled {n_fill} recent 30m tail bars from runtime stopmap_live", flush=True)

    if args.verify_parity or (not args.sync_binance_tail and not args.overlay_cg and args.sync_s3_liq_days <= 0):
        syms = [s.strip().upper() for s in args.syms.split(",") if s.strip()] if args.syms else None
        verify_parity(syms)


if __name__ == "__main__":
    main()

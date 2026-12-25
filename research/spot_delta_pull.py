"""Pull real CoinGlass multi-timeframe OHLC + Aggregated Liq + Spot/Futures Taker Delta datasets."""
from __future__ import annotations

import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.cg_legend_cdp_pull import fetch_coinglass_series  # noqa: E402

OUT_DIR = REPO_ROOT / "historical_data" / "coinglass_spot_delta"
SUMMARY_PATH = REPO_ROOT / "historical_data" / "coinglass_real_90d" / "backtest_summary.json"
EXS_SPOT = "Binance,OKX,Bybit,Coinbase,Bitfinex,Kraken,Bitstamp,Crypto.com"
EXS_FUT = "Binance,OKX,Bybit,Bitget,Gate,Coinbase,Hyperliquid"
TOP10_MTF = ("BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "ADA", "AVAX", "SUI", "LINK")


def _norm_ts(v: Any) -> int:
    iv = int(v)
    return iv // 1000 if iv > 1_000_000_000_000 else iv


def _pull_one(sym: str, cg_pair: str, tf: str, pages: int = 5) -> dict[str, Any]:
    out_path = OUT_DIR / f"{sym}_{tf}.parquet"
    if out_path.exists() and out_path.stat().st_size > 10000:
        df0 = pd.read_parquet(out_path)
        if len(df0) >= 400:
            t0 = datetime.fromtimestamp(int(df0["ts"].iloc[0]), tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
            t1 = datetime.fromtimestamp(int(df0["ts"].iloc[-1]), tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
            return {"sym": sym, "tf": tf, "ok": True, "n": int(len(df0)), "t0": t0, "t1": t1, "cached": True}
    now_i = int(time.time())
    tf_sec = {"m1": 60, "m3": 180, "m5": 300, "m15": 900, "m30": 1800, "h1": 3600}[tf]

    def _safe_fetch(tag: str) -> list[Any]:
        for att in range(4):
            try:
                return fetch_coinglass_series(tag, tf, pages=pages, sleep_sec=0.06)
            except Exception as exc:
                if att == 3:
                    raise exc
                time.sleep(2.0 * (att + 1))
        return []

    kl = _safe_fetch(f"{cg_pair}#kline")
    lq = _safe_fetch(f"{cg_pair}#aggregated_liq_kline")
    sp = _safe_fetch(f"{EXS_SPOT}#{sym}#aggregated_spot_buy_sell_usd")
    fu = _safe_fetch(f"{EXS_FUT}#{sym}#aggregated_buy_sell_usd")

    if not kl or not sp:
        return {"sym": sym, "tf": tf, "ok": False, "n": 0, "err": f"kl={len(kl)} sp={len(sp)}"}

    lq_m = {_norm_ts(r[0]): (float(r[1] or 0.0), float(r[2] or 0.0)) for r in lq if len(r) >= 3}
    sp_m = {_norm_ts(r[0]): (float(r[1] or 0.0), float(r[2] or 0.0)) for r in sp if len(r) >= 3}
    fu_m = {_norm_ts(r[0]): (float(r[1] or 0.0), float(r[2] or 0.0)) for r in fu if len(r) >= 3}

    recs = []
    seen = set()
    for r in kl:
        if len(r) < 6:
            continue
        t = _norm_ts(r[0])
        if t in seen or (t + tf_sec) > now_i:
            continue
        if t not in sp_m:
            continue
        seen.add(t)
        s_liq, l_liq = lq_m.get(t, (0.0, 0.0))
        sp_buy, sp_sell = sp_m[t]
        fu_buy, fu_sell = fu_m.get(t, (0.0, 0.0))
        recs.append({
            "ts": t,
            "open": float(r[1]),
            "high": float(r[2]),
            "low": float(r[3]),
            "close": float(r[4]),
            "qvol": float(r[5] or 0.0),
            "short_liq_usd": s_liq,
            "long_liq_usd": l_liq,
            "spot_buy_usd": sp_buy,
            "spot_sell_usd": sp_sell,
            "spot_delta_usd": sp_buy - sp_sell,
            "fut_buy_usd": fu_buy,
            "fut_sell_usd": fu_sell,
            "fut_delta_usd": fu_buy - fu_sell,
        })
    if not recs:
        return {"sym": sym, "tf": tf, "ok": False, "n": 0, "err": "no_overlap"}
    df = pd.DataFrame(recs).sort_values("ts").reset_index(drop=True)
    df.to_parquet(out_path, index=False)
    t0 = datetime.fromtimestamp(int(df["ts"].iloc[0]), tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
    t1 = datetime.fromtimestamp(int(df["ts"].iloc[-1]), tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
    return {
        "sym": sym,
        "tf": tf,
        "ok": True,
        "n": int(len(df)),
        "t0": t0,
        "t1": t1,
        "liq_nz": int(((df["short_liq_usd"] > 0) | (df["long_liq_usd"] > 0)).sum()),
        "sp_nz": int((df["spot_buy_usd"] + df["spot_sell_usd"] > 0).sum()),
        "fu_nz": int((df["fut_buy_usd"] + df["fut_sell_usd"] > 0).sum()),
    }


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    bs = json.loads(SUMMARY_PATH.read_text(encoding="utf-8"))
    meta = {a["sym"]: a["cg_pair"] for a in bs["per_asset"]}
    tradfi = {"XAG", "XAU", "CL", "BZ", "NVDA", "TQQQ"}
    crypto30 = sorted(s for s in bs["all36_syms"] if s not in tradfi)

    jobs: list[tuple[str, str, str, int]] = []
    for s in crypto30:
        jobs.append((s, meta[s], "m30", 5))
    for tf in ("m15", "m5", "m3", "m1"):
        for s in TOP10_MTF:
            jobs.append((s, meta[s], tf, 5))

    print(f"Starting {len(jobs)} CoinGlass pulls (30 crypto m30 + 10 majors x m1/m3/m5/m15)...", flush=True)
    t_start = time.time()
    results = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(_pull_one, s, p, tf, pg): (s, tf) for s, p, tf, pg in jobs}
        done = 0
        for f in as_completed(futs):
            res = f.result()
            results.append(res)
            done += 1
            if not res["ok"] or done % 10 == 0 or done == len(jobs):
                print(f"  [{done:2d}/{len(jobs)}] {res['sym']} {res['tf']} ok={res['ok']} n={res['n']} {res.get('t0','')}..{res.get('t1','')} {res.get('err','')}", flush=True)

    manifest = {
        "pulled_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_sec": round(time.time() - t_start, 1),
        "jobs": len(jobs),
        "ok": sum(1 for r in results if r["ok"]),
        "files": sorted(results, key=lambda x: (x["tf"], x["sym"])),
    }
    (OUT_DIR / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"DONE: {manifest['ok']}/{manifest['jobs']} ok in {manifest['elapsed_sec']}s -> {OUT_DIR}")


if __name__ == "__main__":
    main()

"""Browser integration server: TEST DATA ONLY, never imported by the launcher.

Uses the production HTTP handlers, chart/footprint/signal computations and UI.
Only external market/ledger boundaries are replaced with deterministic fixtures.
No execution engine is constructed. All outbound urllib requests fail closed.
"""
import math
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from liquidation_terminal.server import inhouse_liq_engine as engine
from liquidation_terminal.server import inhouse_fp_signals as fp
from liquidation_terminal.server import inhouse_liq_server as server
from liquidation_terminal.server import inhouse_sweep_hazard as sweep
from liquidation_terminal.server import inhouse_fx_engine as fx
from liquidation_terminal.server import inhouse_quant_models as quant


def offline(*args, **kwargs):
    raise RuntimeError("Browser TEST fixture server forbids external network access")


urllib.request.urlopen = offline


def klines(sym="BTC", tf="15m", *args, **kwargs):
    step = engine.TF_MINUTES[tf] * 60
    end = int(time.time()) // step * step
    base = {"BTC": 40000, "ETH": 2000, "SOL": 100}.get(sym, 100)
    out = []
    for i in range(320):
        op = base * (1 + .001 * math.sin(i / 5) + i * .00002)
        close = op + base * .0005 * math.cos(i / 3)
        out.append(dict(ts=end - (319 - i) * step, o=op, h=max(op, close) + base * .0004,
                        l=min(op, close) - base * .0004, c=close, vol=100, qvol=base * 100,
                        taker_buy_qvol=base * 55))
    return out


def hybrid(sym, tf, win, **kwargs):
    rows = klines(sym, tf)
    return rows, {r["ts"]: 100000 + 20000 * math.sin(i / 5) for i, r in enumerate(rows)}, {
        "klineSource": "DETERMINISTIC BROWSER TEST FIXTURE", "oiSource": "TEST FIXTURE", "liveStats": live(sym)}


def live(sym="BTC"):
    return {"ok": True, "sym": sym, "lastPrice": klines(sym)[-1]["c"], "pct24h": 1.25,
            "vol24hUsd": 5000000, "liveOiUsd": 2000000, "liveOiCoin": 100, "generatedAt": int(time.time())}


def buckets(bsym, bar_sec, tmin, tmax, tick):
    result = {}
    for ts in range(tmin, tmax + 1, bar_sec):
        base = {"BTCUSDT": 40000, "ETHUSDT": 2000}.get(bsym, 100)
        px = round(base / tick) * tick
        result[ts] = {px: (20, 30), px + tick: (10, 40), px - tick: (30, 10)}
    return result, "DETERMINISTIC TEST FIXTURE", {}


engine.load_hybrid_klines_and_oi = hybrid
engine.fetch_binance_klines = klines
engine.fetch_binance_live_stats = live
engine._lookup_orderflow_liq_overlay = lambda sym, tf, rows, **kw: ([None] * len(rows), [None] * len(rows), ["synth_tf"] * len(rows))
fp._load_parquet_fp_buckets_ex = buckets
server.fetch_binance_klines = klines
server.fetch_binance_live_stats = live
server.build_light_bos_candles = lambda sym, tf, win: [dict(time=c["ts"], open=c["o"], high=c["h"], low=c["l"], close=c["c"]) for c in klines(sym, tf)]
server.build_live_engine_payload = lambda: {"ok": True, "mode": "TEST FIXTURE", "execution_enabled": False,
    "updated_at": datetime.now(timezone.utc).isoformat(),
    "active_setups": [], "recent_actions": [], "positions": [], "pnl_summary": {}, "mt5_status": {"connected": False}}
TAPE_TS = int(time.time() * 1000)
server.fetch_live_liq_tape = lambda sym, limit, min_usd: {"ok": True, "events": [
    {"t": TAPE_TS, "sym": "BTC" if sym == "ALL" else sym, "venue": "binance", "side": "long", "price": 40000, "qty": 10, "usd": 400000}
] if min_usd <= 400000 else []}
server.fetch_live_icebergs = lambda **kw: {"ok": True, "events": [{
    "id": "TEST-ICE", "sym": kw.get("sym", "BTC"), "venue": "binance", "side": "buy", "price": 40000,
    "bucketPrice": 40000, "totalUsd": 600000, "totalQty": 15, "fills": 10, "avgClipUsd": 60000,
    "maxClipUsd": 60000, "cv": .1, "depthUsd": 100000, "hiddenMult": 6, "kind": "RELOAD", "score": 90,
    "status": "ACTIVE", "firstTs": TAPE_TS - 30000, "lastTs": TAPE_TS, "durationSec": 30}]}
server.fetch_live_deep_trades = lambda **kw: {"ok": True, "events": [{
    "id": "TEST-DEEP", "sym": kw.get("sym", "BTC"), "venue": "binance", "side": "buy", "price": 40000,
    "qty": 20, "usd": 800000, "t": TAPE_TS, "tag": "SWEEP"}]}
server.fetch_live_dom_snapshot = lambda sym, levels: {"ok": True, "sym": sym, "binStep": 10,
    "bestBid": 40000, "bestAsk": 40010, "midPrice": 40005, "spreadBps": 2.5, "bidTotalUsd": 100000,
    "askTotalUsd": 80000, "imbalancePct": 11.1, "bids": [{"price": 40000, "totalUsd": 100000, "totalQty": 2.5, "cumUsd": 100000, "bnUsd": 100000, "okxUsd": 0, "bybUsd": 0}],
    "asks": [{"price": 40010, "totalUsd": 80000, "totalQty": 2, "cumUsd": 80000, "bnUsd": 80000, "okxUsd": 0, "bybUsd": 0}], "generatedAt": int(time.time())}
server.fetch_live_gex_levels = lambda **kw: {"ok": True, "available": False, "reason": "No options in TEST FIXTURE", "levels": [], "strikes": []}
server.fetch_live_whale_orders = lambda **kw: {"ok": True, "orders": [{"id": "TEST-WHALE", "address": "test-fixture-not-a-wallet", "shortAddress": "test", "displayName": "TEST Whale",
    "hasName": True, "nameSource": "custom", "hyperdashUrl": "https://example.invalid/test-fixture", "accountValueUsd": 1000000,
    "dayVlmUsd": 2000000, "allTimePnlUsd": 100000, "coin": "BTC", "sym": kw.get("sym", "BTC"), "side": "buy",
    "price": 40000, "sz": 25, "origSz": 25, "usd": 1000000, "orderType": "Limit", "isTrigger": False,
    "reduceOnly": False, "isPositionTpsl": False, "isTwoSided": False, "styleTag": "DIR", "isSmartMoney": True,
    "distPct": -.1, "timestamp": TAPE_TS, "posSide": None}], "wallets": [], "trackedWallets": 1,
    "namedWallets": 0, "activeWalletsWithOrders": 0, "count": 0, "stats": {}}
sweep.fetch_live_sweep_timing = lambda sym, **kw: {"ok": True, "symbol": sym, "computed_at_ms": int(time.time()*1000),
    "spot_price": 40000, "short_walls_above": [], "long_walls_below": [], "hottest_zone": None, "dual_wall_first_passage_race": None}
sweep.fetch_multi_asset_sweep_radar = lambda **kw: {"ok": True, "items": [], "count": 0, "generated_at_ms": int(time.time()*1000)}
# Positive quant path uses production equations and deterministic input boundaries.
# Unknown brokerage equity remains zero; this never certifies live recommendations.
engine.fetch_live_dom_snapshot = server.fetch_live_dom_snapshot
fx.fetch_yahoo_series = lambda ticker, **kw: klines("TEST-MACRO", "1h")
server.build_quant_telemetry = quant.build_quant_telemetry

# Institutional fixtures exercise the production parser and HTTP/cache paths.
# These invented balances / txids are test inputs, never wallet research evidence.
def institutional_json(path):
    if path == "/blocks":
        return [{"height": 1_000_000, "timestamp": int(time.time())}]
    address = path.split("/")[2]
    entry = next(e for e in server.institutional_flows.registry()["entries"] if e["address"] == address)
    amount = 100_000_000 if entry["id"] == "blackrock-ibit-btc" else 200_000_000
    if path.endswith("/txs"):
        return [{"txid": "a" * 64, "fee": 1000,
                 "vin": [{"prevout": {"value": amount + 1000, "scriptpubkey_address": "TEST-OTHER-ADDRESS"}}],
                 "vout": [{"value": amount, "scriptpubkey_address": address}],
                 "status": {"confirmed": True, "block_height": 999_990, "block_time": int(time.time()) - 6000}}]
    return {"address": address, "chain_stats": {"funded_txo_sum": amount, "spent_txo_sum": 0, "tx_count": 1},
            "mempool_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0, "tx_count": 0}}


server.institutional_flows._json = institutional_json
original_institutional_snapshot = server.institutional_flows._snapshot

def institutional_snapshot(entry):
    return {**original_institutional_snapshot(entry), "provider": "DETERMINISTIC BROWSER TEST FIXTURE (not live chain data)"}


server.institutional_flows._snapshot = institutional_snapshot

if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp_dir:
        store = server.LiveTradeStore(Path(tmp_dir) / "browser-fixture.db")
        server.set_live_store(store)
        server._resolve_dry_marks = lambda _store: {}
        try:
            with server.ReusableThreadingHTTPServer(("127.0.0.1", 3061), server.LiqHandler) as httpd:
                httpd.execution_control_enabled = False
                print("BROWSER TEST FIXTURES ONLY http://127.0.0.1:3061", flush=True)
                httpd.serve_forever()
        finally:
            store.close()

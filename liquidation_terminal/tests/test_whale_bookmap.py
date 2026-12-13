from __future__ import annotations

import time

from liquidation_terminal.server import inhouse_liq_engine as eng
from liquidation_terminal.server import inhouse_whale_bookmap as wb


def test_whale_bookmap_fx_returns_unsupported() -> None:
    res = wb.build_whale_bookmap_payload("EURUSD")
    assert res["ok"] is True
    assert res["supported"] is False
    assert res["openWalls"] == []
    assert res["bookmapBands"] == []


def test_whale_bookmap_parses_open_history_imbalance_and_bubbles(monkeypatch) -> None:
    now_ms = int(time.time() * 1000)
    monkeypatch.setattr(
        eng,
        "load_hybrid_klines_and_oi",
        lambda sym, tf="15m", win="24h", include_live_stats=False: ([{"ts": now_ms // 1000 - 900, "c": 3740.0}], [], {}),
    )

    def fake_cg(url: str, ttl_s: float = 8.0):
        if "support/v3" in url:
            return {
                "futures": [
                    {"exchange": "Binance", "instruments": [{"instrumentId": "XAUUSDT"}]},
                    {"exchange": "OKX", "instruments": [{"instrumentId": "XAU-USDT-SWAP"}]},
                ],
                "spot": [],
            }
        if "finish/v3" in url and "Binance" in url:
            return [{
                "instrument": {"exName": "Binance", "contractType": "TRADIFI_PERPETUAL", "type": 1},
                "list": [
                    {
                        "id": 9001,
                        "price": 3760.0,
                        "side": 1,
                        "startTime": now_ms - 7200_000,
                        "currentTime": now_ms - 1800_000,
                        "endTime": now_ms - 1800_000,
                        "startUsd": 600_000.0,
                        "currentUsd": 600_000.0,
                        "volUsd": 0.0,
                        "count": 0,
                        "state": 2,
                    }
                ],
            }]
        if "largeTakerOrder/v3" in url and "Binance" in url:
            return [{
                "instrument": {"exName": "Binance", "contractType": "TRADIFI_PERPETUAL", "type": 1},
                "list": [
                    {
                        "id": 1001,
                        "price": 3755.0,
                        "side": 1,
                        "startTime": now_ms - 1200_000,
                        "currentTime": now_ms,
                        "startUsd": 1_200_000.0,
                        "currentUsd": 1_100_000.0,
                        "volUsd": 100_000.0,
                        "count": 4,
                        "state": 1,
                    },
                    {
                        "id": 1002,
                        "price": 3720.0,
                        "side": 2,
                        "startTime": now_ms - 600_000,
                        "currentTime": now_ms,
                        "startUsd": 500_000.0,
                        "currentUsd": 500_000.0,
                        "volUsd": 0.0,
                        "count": 0,
                        "state": 1,
                    },
                ],
            }]
        if "api/largeOrder" in url:
            return [{
                "instrument": {"exName": "Binance"},
                "list": [
                    {"id": 501, "createTime": now_ms - 300_000, "price": 3741.5, "volUsd": 220_000.0, "side": 2, "exchangeName": "Binance"},
                    {"id": 502, "createTime": now_ms - 180_000, "price": 3739.0, "volUsd": 180_000.0, "side": 1, "exchangeName": "OKX"},
                ],
            }]
        return []

    monkeypatch.setattr(eng, "_cg_fetch_decrypted", fake_cg)
    out = wb.build_whale_bookmap_payload("XAU", min_usd=250_000.0, band_pct=2.0)
    assert out["ok"] is True
    assert out["supported"] is True
    assert out["lastPrice"] == 3740.0
    assert out["openCount"] == 2
    assert out["historyCount"] == 1
    assert out["nearestAsk"]["price"] == 3755.0
    assert out["nearestAsk"]["status"] == "Partially filled"
    assert out["nearestBid"]["price"] == 3720.0
    assert out["largestWall"]["remainingUsd"] == 1_100_000.0
    assert out["imbalance"]["bidUsd"] == 500_000.0
    assert out["imbalance"]["askUsd"] == 1_100_000.0
    assert len(out["bookmapBands"]) == 3
    assert [t["side"] for t in out["largeTrades"]] == ["buy", "sell"]

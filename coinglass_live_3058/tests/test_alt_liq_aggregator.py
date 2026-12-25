"""Unit tests for scripts/alt_liq_aggregator.py (sign, OKX ctVal, BitMEX dedup, 429 backoff)."""
from __future__ import annotations

import pandas as pd
import pytest

from scripts.alt_liq_aggregator import (
    format_chft_symbol,
    normalize_liq_events,
)


def test_format_chft_symbol_mapping() -> None:
    assert format_chft_symbol("binance_futures", "btc") == "BTCUSDT"
    assert format_chft_symbol("bybit", "XAU") == "XAUUSDT"
    assert format_chft_symbol("okx_futures", "ETH") == "ETH-USDT-SWAP"
    assert format_chft_symbol("bitmex", "BTC") == "XBTUSD"


def test_normalize_side_mapping_and_fallback_price() -> None:
    ts0 = 1798113600  # exact 30m boundary
    df = pd.DataFrame([
        # Forced BUY closes a SHORT -> short_liq_usd = 0.5 * 50000 = 25000
        {"event_time": ts0 * 1000 + 100, "side": "BUY", "quantity": "0.5", "average_price": "50000", "price": "50100"},
        # Forced SELL closes a LONG, avg_price=0 -> fallback to price=49000 -> long_liq_usd = 1.0 * 49000
        {"event_time": ts0 * 1000 + 200, "side": "SELL", "quantity": "1.0", "average_price": "0", "price": "49000"},
    ])
    out = normalize_liq_events(df, "binance_futures", bar_sec=1800)
    assert len(out) == 1
    assert int(out.iloc[0]["ts"]) == ts0
    assert out.iloc[0]["short_liq_usd"] == pytest.approx(25000.0)
    assert out.iloc[0]["long_liq_usd"] == pytest.approx(49000.0)


def test_okx_ctval_prevents_100x_overstatement() -> None:
    ts0 = 1798113600
    df = pd.DataFrame([
        {"event_time": ts0 * 1000, "side": "BUY", "quantity": "10", "average_price": "50000", "price": "50000"},
    ])
    # Without ctVal=0.01 this would read $500,000 instead of $5,000
    out = normalize_liq_events(df, "okx_futures", ct_val=0.01, bar_sec=1800)
    assert out.iloc[0]["short_liq_usd"] == pytest.approx(5000.0)
    assert out.iloc[0]["long_liq_usd"] == pytest.approx(0.0)


def test_bitmex_nanosecond_ts_and_duplicate_removal() -> None:
    ts0 = 1798113600
    df = pd.DataFrame([
        {"event_time": ts0 * 1_000_000_000, "side": "SELL", "quantity": "2.0", "average_price": "50000", "price": "50000"},
        {"event_time": (ts0 + 5) * 1_000_000_000, "side": "SELL", "quantity": "2.0", "average_price": "50000", "price": "50000"},
    ])
    out = normalize_liq_events(df, "bitmex", bar_sec=1800)
    assert len(out) == 1
    assert out.iloc[0]["long_liq_usd"] == pytest.approx(100000.0)


def test_fetch_one_s3_key_distinguishes_404_from_transient_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts.dump_cryptohft_48_liq import _fetch_one_s3_key
    monkeypatch.setattr("scripts.dump_cryptohft_48_liq.time.sleep", lambda _s: None)

    class _FakeClient:
        def __init__(self, err_msg: str) -> None:
            self.err_msg = err_msg
            self.calls = 0

        def get_object(self, **_kw: object) -> object:
            self.calls += 1
            raise RuntimeError(self.err_msg)

    class _FakePool:
        def __init__(self, err_msg: str) -> None:
            self.bucket = "b"
            self.client = _FakeClient(err_msg)

        def refresh(self) -> None:
            pass

    p404 = _FakePool("An error occurred (NoSuchKey) 404")
    assert _fetch_one_s3_key(p404, "k") == ("NOT_FOUND", None)  # type: ignore[arg-type]
    assert p404.client.calls == 1

    p503 = _FakePool("ServiceUnavailable 503 SlowDown")
    assert _fetch_one_s3_key(p503, "k") == ("ERROR", None)  # type: ignore[arg-type]
    assert p503.client.calls == 5


def test_list_hour_matches_supports_zst_and_plain_parquet() -> None:
    from scripts.dump_cryptohft_48_liq import _build_key_target_map, _list_hour_matches

    tmap = _build_key_target_map(["BTC", "ETH"], ("binance_futures", "okx_futures"))

    class _FakeS3:
        def list_objects_v2(self, **kw: object) -> dict[str, object]:
            return {
                "Contents": [
                    {"Key": "binance_futures/2025-07-01/12/BTCUSDT_liquidations.parquet.zst"},
                    {"Key": "binance_futures/2025-07-01/12/ETHUSDT_liquidations.parquet"},
                    {"Key": "binance_futures/2025-07-01/12/BTCUSDT_aggTrades.parquet.zst"},
                ],
                "IsTruncated": False,
            }

    class _FakePool:
        bucket = "b"
        client = _FakeS3()

    hits = _list_hour_matches(_FakePool(), "binance_futures", "2025-07-01/12", tmap["binance_futures"])  # type: ignore[arg-type]
    assert hits == [
        ("binance_futures/2025-07-01/12/BTCUSDT_liquidations.parquet.zst", "BTC"),
        ("binance_futures/2025-07-01/12/ETHUSDT_liquidations.parquet", "ETH"),
    ]


def test_read_pq_decompresses_zstd_stream() -> None:
    import io
    import zstandard
    from scripts.dump_cryptohft_48_liq import _read_pq

    df = pd.DataFrame([{"ts": 1798113600, "x": 1.5}])
    buf = io.BytesIO()
    df.to_parquet(buf, index=False)
    comp = zstandard.ZstdCompressor().compress(buf.getvalue())
    out = _read_pq(comp)
    assert len(out) == 1
    assert out.iloc[0]["x"] == pytest.approx(1.5)

"""Tests for canonical historical_data layout, path resolver, and pure multi-TF + 4H ladder builders."""
from __future__ import annotations

from pathlib import Path
import numpy as np
import pandas as pd
import pytest

from exchange_feed.backtesting.fast_kernels import (
    agg_tf_va_levels_nb,
    parallel_build_asset_multi_tf_arrays,
)
from historical_data.paths import (
    BINANCE_DIR,
    DELTA_DIR,
    MT5_DIR,
    agg_monthly_dir,
    agg_tail_path,
    canon_tf,
    delta_ohlc_path,
    funding_path,
    klines_path,
    m1_ohlc_path,
    meta_json_path,
    metrics_full_path,
    metrics_tail_path,
    orderflow_4h_ladder_dir,
    orderflow_tf_path,
    portfolio_dir,
    spec_path,
)


def test_canonical_path_resolver_and_legacy_fallback(tmp_path: Path):
    assert BINANCE_DIR.name == "binance_footprint"
    assert DELTA_DIR.name == "delta_exchange"
    assert MT5_DIR.name == "mt5_parquet"
    assert canon_tf("m15") == "15M"
    assert canon_tf("4h") == "4H"

    # Canonical write destinations
    assert orderflow_tf_path("btcusdt", "5m", tmp_path, for_write=True) == tmp_path / "5M" / "BTCUSDT.parquet"
    assert orderflow_tf_path("ETHUSDT", "15m", tmp_path, for_write=True) == tmp_path / "15M" / "ETHUSDT.parquet"
    assert orderflow_tf_path("ETHUSDT", "1h", tmp_path, for_write=True) == tmp_path / "1H" / "ETHUSDT.parquet"
    assert orderflow_4h_ladder_dir("SOLUSDT", tmp_path, for_write=True) == tmp_path / "4H_tick_ladder" / "SOLUSDT"
    assert klines_path("BTCUSDT", "15m", tmp_path, for_write=True) == tmp_path / "raw" / "klines" / "15M" / "BTCUSDT.parquet"
    assert agg_monthly_dir("BTCUSDT", tmp_path, for_write=True) == tmp_path / "raw" / "aggtrades_1m_ladder" / "monthly" / "BTCUSDT"
    assert delta_ohlc_path("BTCUSD", "4h", tmp_path, for_write=True) == tmp_path / "ohlc" / "4H" / "BTCUSD.parquet"

    # Legacy fallback when canonical absent & legacy present (for monkeypatched unit test dirs)
    (tmp_path / "cache").mkdir(parents=True)
    legacy_4h = tmp_path / "cache" / "AVAXUSDT_4h.parquet"
    legacy_4h.write_bytes(b"legacy")
    assert orderflow_tf_path("AVAXUSDT", "4H", tmp_path) == legacy_4h

    # Canonical takes precedence over legacy once both exist
    canon_4h = orderflow_tf_path("AVAXUSDT", "4H", tmp_path, for_write=True)
    canon_4h.write_bytes(b"canon")
    assert orderflow_tf_path("AVAXUSDT", "4H", tmp_path) == canon_4h

    # All helper paths create parents when for_write=True
    for p in (
        agg_tail_path("BTCUSDT", tmp_path, for_write=True),
        metrics_full_path("BTCUSDT", tmp_path, for_write=True),
        metrics_tail_path("BTCUSDT", tmp_path, for_write=True),
        funding_path("BTCUSDT", tmp_path, for_write=True),
        m1_ohlc_path("BTCUSDT", tmp_path, for_write=True),
        meta_json_path("BTCUSDT", tmp_path, for_write=True),
        spec_path("s.json", tmp_path, for_write=True),
        portfolio_dir("p", tmp_path, for_write=True),
    ):
        assert p.parent.is_dir()


def test_parallel_multi_tf_and_4h_ladder_exact_conservation(tmp_path: Path):
    """Verify pure aggTrades aggregation preserves exact volume, trades, USD, VAL<=POC<=VAH across 5M..4H + 4H ladder."""
    t0 = 1767225600  # 2026-01-01 00:00:00 UTC (exact 4H boundary)
    rows = []
    # Build 2 full 4H bars (480 minutes), 3 price levels per minute
    rng = np.random.default_rng(42)
    for m in range(480):
        bts = t0 + m * 60
        base = 1000.0 + 0.05 * (m % 60)
        o_px = round(base, 2)
        h_px = round(base + 3.0, 2)
        l_px = round(base - 1.0, 2)
        c_px = round(base + 1.5, 2)
        for lvl_off in (0.0, 1.0, 2.0):
            pb = round(l_px + lvl_off, 2)
            bq = float(rng.uniform(1.0, 5.0))
            sq = float(rng.uniform(1.0, 5.0))
            bt = int(rng.integers(5, 30))
            st = int(rng.integers(5, 30))
            rows.append({
                "bar_1m": bts,
                "price_bucket": pb,
                "buy_trades": bt,
                "sell_trades": st,
                "buy_qty": bq,
                "sell_qty": sq,
                "buy_usd": bq * pb,
                "sell_usd": sq * pb,
                "open": o_px,
                "high": h_px,
                "low": l_px,
                "close": c_px,
                "symbol": "TESTUSDT",
            })
    src_df = pd.DataFrame(rows)
    mon_p = tmp_path / "TESTUSDT_2026-01.parquet"
    src_df.to_parquet(mon_p, index=False)

    specs = (
        ("5M", 300, 2.5, 1.0),
        ("15M", 900, 4.0, 1.0),
        ("1H", 3600, 6.5, 1.0),
        ("2H", 7200, 10.0, 1.0),
        ("4H", 14400, 16.0, 1.0),
    )
    m1_dict, tf_out, ladder_pl = parallel_build_asset_multi_tf_arrays(
        [str(mon_p)], None, tf_specs=specs, adaptive_tick=True, max_workers=2, build_4h_ladder=True, include_va=True
    )

    assert len(m1_dict["bar_1m"]) == 480
    expected_counts = {"5M": 96, "15M": 32, "1H": 8, "2H": 4, "4H": 2}
    tot_bq = float(src_df["buy_qty"].sum())
    tot_sq = float(src_df["sell_qty"].sum())
    tot_nt = int((src_df["buy_trades"] + src_df["sell_trades"]).sum())

    for tf_tag, exp_n in expected_counts.items():
        d = tf_out[tf_tag]
        assert len(d["ts"]) == exp_n
        assert np.all(np.diff(d["ts"]) > 0)
        assert float(d["bv"].sum()) == pytest.approx(tot_bq, rel=1e-12)
        assert float(d["sv"].sum()) == pytest.approx(tot_sq, rel=1e-12)
        assert int(d["nt"].sum()) == tot_nt
        assert np.all(d["val"] <= d["poc"] + 1e-9)
        assert np.all(d["poc"] <= d["vah"] + 1e-9)

    assert ladder_pl is not None
    lad = ladder_pl.to_pandas()
    assert set(lad["ts"].unique()) == {t0, t0 + 14400}
    assert float(lad["buy_qty"].sum()) == pytest.approx(tot_bq, rel=1e-12)
    assert float(lad["sell_qty"].sum()) == pytest.approx(tot_sq, rel=1e-12)
    assert float(lad["buy_usd"].sum()) == pytest.approx(float(src_df["buy_usd"].sum()), rel=1e-12)
    assert int((lad["buy_trades"] + lad["sell_trades"]).sum()) == tot_nt
    for ts_4h, bv_bar in zip(tf_out["4H"]["ts"], tf_out["4H"]["bv"]):
        assert float(lad[lad["ts"] == ts_4h]["buy_qty"].sum()) == pytest.approx(float(bv_bar), rel=1e-12)


def test_va_greedy_poc_expansion_edge_cases():
    g_ts = np.array([1000], dtype=np.int64)
    g_tk = np.array([1.0], dtype=np.float64)
    lvl_ts = np.array([1000, 1000, 1000, 1000], dtype=np.int64)
    lvl_pb = np.array([100.0, 101.0, 102.0, 103.0], dtype=np.float64)
    lvl_bv = np.array([5.0, 40.0, 20.0, 5.0], dtype=np.float64)
    lvl_sv = np.array([5.0, 10.0, 10.0, 5.0], dtype=np.float64)
    val_a, vah_a = agg_tf_va_levels_nb(g_ts, g_tk, lvl_ts, lvl_pb, lvl_bv, lvl_sv, 0.70)
    assert float(val_a[0]) == pytest.approx(101.0)
    assert float(vah_a[0]) == pytest.approx(102.0)


def test_build_pure_mtf_and_4h_ladder_end_to_end(tmp_path: Path):
    """Verify build_pure_mtf_and_4h_ladder writes 5M..4H bars, yearly 4H ladder, causal metrics/funding, and trims partial bars."""
    from datetime import datetime, timezone
    from exchange_feed.data_pipeline.binance_mtf_dumper import build_pure_mtf_and_4h_ladder

    sym = "SMKUSDT"
    t0 = 1767225600  # 2026-01-01 00:00:00 UTC
    # 540 mins (9 hours): 2 complete 4H bars [00:00..04:00, 04:00..08:00] + 1 incomplete hour [08:00..09:00]
    rows = []
    for m in range(540):
        bts = t0 + m * 60
        px = 100.0 + 0.01 * m
        rows.append({
            "bar_1m": bts, "price_bucket": float(int(px)), "buy_trades": 3, "sell_trades": 2,
            "buy_qty": 1.5, "sell_qty": 1.0, "buy_usd": 1.5 * px, "sell_usd": 1.0 * px,
            "open": px, "high": px + 0.5, "low": px - 0.5, "close": px + 0.1, "symbol": sym,
        })
    mon_p = agg_monthly_dir(sym, tmp_path, for_write=True) / f"{sym}_2026-01.parquet"
    pd.DataFrame(rows).to_parquet(mon_p, index=False)

    # Funding at t0-3600 (active before bar 0 close) and t0+20000 (between bar 0 close and bar 1 close)
    pd.DataFrame({"ts": [t0 - 3600, t0 + 20000], "funding_rate": [0.0001, -0.0002]}).to_parquet(
        funding_path(sym, tmp_path, for_write=True), index=False
    )
    pd.DataFrame({
        "ts": [t0 + 300 * k for k in range(100)],
        "oi_coin": [1000.0 + k for k in range(100)],
        "oi_usd": [100000.0 + 100 * k for k in range(100)],
        "top_ls": [1.2] * 100, "global_ls": [1.1] * 100, "taker_ls": [0.95] * 100,
    }).to_parquet(metrics_full_path(sym, tmp_path, for_write=True), index=False)

    # Set now_dt = 2026-01-02 00:00 UTC so yesterday = 2026-01-01 -> all closed bars up to m1_max_end (09:00 UTC) stay,
    # meaning 4H bar #3 (08:00..12:00 UTC, end_ts=12:00 > 09:00) MUST be excluded!
    res = build_pure_mtf_and_4h_ladder(
        sym, base_dir=tmp_path, now_dt=datetime(2026, 1, 2, 0, 5, tzinfo=timezone.utc), workers=2
    )
    assert res["tfs"]["5M"]["rows"] == 108
    assert res["tfs"]["15M"]["rows"] == 36
    assert res["tfs"]["1H"]["rows"] == 9
    assert res["tfs"]["2H"]["rows"] == 4
    assert res["tfs"]["4H"]["rows"] == 2
    assert res["ladder_4h"]["year_list"] == [2026]

    df4 = pd.read_parquet(orderflow_tf_path(sym, "4H", tmp_path))
    assert list(df4["fund_bp"]) == pytest.approx([1.0, -2.0])
    assert df4["oi_coin"].notna().all()
    assert meta_json_path(sym, tmp_path).is_file()
    assert m1_ohlc_path(sym, tmp_path).is_file()
    lad = pd.read_parquet(orderflow_4h_ladder_dir(sym, tmp_path) / f"{sym}_2026.parquet")
    assert set(lad["ts"].unique()) == {t0, t0 + 14400}
    assert float(lad["buy_qty"].sum()) == pytest.approx(float(df4["bv"].sum()))


def test_download_file_range_resume_and_404(tmp_path: Path, monkeypatch):
    """Verify _download_file resumes partial streams via HTTP Range and raises FileNotFoundError on 404."""
    import urllib.error
    from exchange_feed.data_pipeline import history_dumper

    payload = b"0123456789ABCDEF" * 4096  # 64 KiB
    split = 20000
    calls: list[dict[str, str]] = []

    class _FakeResp:
        def __init__(self, data: bytes, status: int, headers: dict[str, str], fail_after: bool = False):
            self._data = data
            self._pos = 0
            self.status = status
            self.headers = headers
            self._fail_after = fail_after

        def read(self, n: int = -1) -> bytes:
            if self._pos >= len(self._data):
                if self._fail_after:
                    raise TimeoutError("simulated mid-stream stall")
                return b""
            chunk = self._data[self._pos:] if n < 0 else self._data[self._pos:self._pos + n]
            self._pos += len(chunk)
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, timeout=30.0):
        hdrs = {k.lower(): v for k, v in req.header_items()}
        calls.append(hdrs)
        rng = hdrs.get("range")
        if rng is None:
            return _FakeResp(
                payload[:split],
                200,
                {"Content-Length": str(len(payload))},
                fail_after=True,
            )
        assert rng == f"bytes={split}-"
        return _FakeResp(
            payload[split:],
            206,
            {"Content-Range": f"bytes {split}-{len(payload) - 1}/{len(payload)}"},
            fail_after=False,
        )

    monkeypatch.setattr(history_dumper.urllib.request, "urlopen", _fake_urlopen)
    monkeypatch.setattr(history_dumper.time, "sleep", lambda _s: None)

    out = tmp_path / "sample.zip"
    history_dumper._download_file("https://example.invalid/sample.zip", out, timeout=5.0, retries=3)
    assert out.read_bytes() == payload
    assert len(calls) == 2 and "range" not in calls[0] and calls[1]["range"] == f"bytes={split}-"

    def _raise_404(req, timeout=30.0):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(history_dumper.urllib.request, "urlopen", _raise_404)
    missing = tmp_path / "missing.zip"
    with pytest.raises(FileNotFoundError):
        history_dumper._download_file("https://example.invalid/missing.zip", missing, timeout=5.0, retries=2)
    assert not missing.exists()



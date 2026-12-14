"""Offline HTTP regression tests. Execution writes use a fake store only."""
import http.client
import json
import threading
from types import SimpleNamespace

import pytest

from liquidation_terminal.server import inhouse_liq_server as server


@pytest.fixture
def terminal_http(monkeypatch):
    writes = []
    store = SimpleNamespace(set_execution_enabled=lambda enabled, actor: writes.append((enabled, actor)) or {"ok": True})
    monkeypatch.setattr(server, "get_live_store", lambda: store)
    monkeypatch.setattr(server, "build_live_engine_payload", lambda: {"ok": True, "execution_enabled": False})
    srv = server.ReusableThreadingHTTPServer(("127.0.0.1", 0), server.LiqHandler)
    worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    worker.start()
    def request(path="/api/liq/live-engine/toggle", body=None, headers=None, method="POST"):
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=3)
        defaults = {"Content-Type": "application/json", "X-Terminal-Token": server.get_csrf_token()}
        defaults.update(headers or {})
        raw = json.dumps(body if body is not None else {"enabled": False})
        try:
            conn.request(method, path, body=raw if method == "POST" else None, headers=defaults)
            response = conn.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            conn.close()
    yield request, writes, srv.server_port
    srv.shutdown()
    srv.server_close()
    worker.join(timeout=3)


@pytest.mark.parametrize("enabled", ["false", "true", 0, 1, None, [], {}])
def test_toggle_rejects_non_boolean_without_touching_store(terminal_http, enabled):
    request, writes, _ = terminal_http
    assert request(body={"enabled": enabled})[0] == 400
    assert writes == []


@pytest.mark.parametrize("body", [[], True, "enabled", {"actor": "ui"}])
def test_toggle_requires_object_and_enabled_field(terminal_http, body):
    request, writes, _ = terminal_http
    assert request(body=body)[0] == 400
    assert writes == []


def test_toggle_accepts_actual_boolean_with_same_origin_and_token(terminal_http):
    request, writes, port = terminal_http
    assert request(body={"enabled": False}, headers={"Origin": f"http://127.0.0.1:{port}"})[0] == 200
    assert writes == [(False, "ui")]


@pytest.mark.parametrize("origin", ["http://localhost.evil.test", "http://localhost:9999", "https://other.e2b.app", "null"])
def test_cross_origin_toggle_is_rejected(terminal_http, origin):
    request, writes, _ = terminal_http
    assert request(headers={"Origin": origin})[0] == 403
    assert writes == []


def test_token_content_type_and_body_size_checks(terminal_http):
    request, writes, _ = terminal_http
    assert request(headers={"X-Terminal-Token": "invalid"})[0] == 403
    assert request(headers={"Content-Type": "application/jsonp"})[0] == 415
    assert request(body={"enabled": False, "actor": "x" * 5000})[0] == 413
    assert writes == []


@pytest.mark.parametrize("authority", ["evil.test", "localhost.evil.test", "localhost@evil.test", "localhost:bad"])
def test_get_rejects_dns_rebinding_hosts(terminal_http, authority):
    request, _, _ = terminal_http
    assert request(path="/", method="GET", headers={"Host": authority})[0] == 403


def test_health_index_and_preview_host_remain_available(terminal_http):
    request, _, _ = terminal_http
    status, raw, headers = request(path="/health", method="GET")
    assert status == 200 and json.loads(raw)["ok"] is True
    assert headers["X-Content-Type-Options"] == "nosniff"
    status, raw, _ = request(path="/", method="GET", headers={"Host": "3057-preview.e2b.app"})
    assert status == 200 and b'terminal-csrf' in raw
    assert b'unpkg.com' not in raw


@pytest.mark.parametrize("query", ["min_usd=NaN", "min_usd=inf", "min_usd=-1", "limit=-5", "limit=999999999", "levels=0"])
def test_invalid_numeric_queries_are_client_errors(terminal_http, query):
    request, _, _ = terminal_http
    status, raw, _ = request(path=f"/api/liq/tape?{query}", method="GET")
    assert status == 400, raw


def test_ui_only_disables_execution_at_http_boundary(terminal_http, monkeypatch):
    request, writes, _ = terminal_http
    monkeypatch.setattr(server.ReusableThreadingHTTPServer, "execution_control_enabled", False)
    status, raw, _ = request(path="/api/liq/live-engine", method="GET")
    assert status == 200 and json.loads(raw)["execution_control_available"] is False
    assert request(body={"enabled": True})[0] == 403
    assert writes == []


@pytest.mark.parametrize("path,builder,key", [
    ("/api/liq/live?sym=BTC", "fetch_binance_live_stats", "lastPrice"),
    ("/api/liq/dom?sym=BTC", "fetch_live_dom_snapshot", "midPrice"),
])
@pytest.mark.parametrize("price", [None, 0, -1, float("nan"), float("inf")])
def test_missing_market_data_is_unavailable_not_healthy_zero(terminal_http, monkeypatch, path, builder, key, price):
    request, _, _ = terminal_http
    monkeypatch.setattr(server, "CACHE", server.TTLCache())
    monkeypatch.setattr(server, builder, lambda *a, **kw: {"ok": True, key: price})
    status, raw, _ = request(path=path, method="GET")
    assert status == 502
    assert "Market feed unavailable" in json.loads(raw)["error"]


@pytest.mark.parametrize("path,builder,key", [
    ("/api/liq/live?sym=BTC", "fetch_binance_live_stats", "lastPrice"),
    ("/api/liq/dom?sym=BTC", "fetch_live_dom_snapshot", "midPrice"),
])
def test_valid_market_data_remains_available(terminal_http, monkeypatch, path, builder, key):
    request, _, _ = terminal_http
    monkeypatch.setattr(server, "CACHE", server.TTLCache())
    monkeypatch.setattr(server, builder, lambda *a, **kw: {"ok": True, key: 40000})
    status, raw, _ = request(path=path, method="GET")
    assert status == 200
    assert json.loads(raw)[key] == 40000


@pytest.mark.parametrize("path,builder", [
    ("tape", "fetch_live_liq_tape"), ("icebergs", "fetch_live_icebergs"),
    ("deep-trades", "fetch_live_deep_trades"), ("whales", "fetch_live_whale_orders"),
])
@pytest.mark.parametrize("available", [False, True])
def test_upstream_coverage_at_http_boundary(terminal_http, monkeypatch, path, builder, available):
    request, _, _ = terminal_http
    monkeypatch.setattr(server, "CACHE", server.TTLCache())
    monkeypatch.setattr(server, builder, lambda *a, **kw: {"ok": True, "available": available,
        "degraded": not available, "reason": "Market feed unavailable", "sourceHealth": {}, "events": []})
    status, raw, _ = request(path=f"/api/liq/{path}?sym=BTC", method="GET")
    payload = json.loads(raw)
    assert status == (200 if available else 502)
    assert payload["ok"] is available
    assert "sourceHealth" in payload


def test_institutional_registry_monitor_validation_and_unavailability(terminal_http, monkeypatch):
    request, writes, _ = terminal_http
    status, raw, _ = request(path="/api/liq/institutions", method="GET")
    assert status == 200 and len(json.loads(raw)["entries"]) == 4
    assert request(path="/api/liq/institutional-flows?id=https://evil.test", method="GET")[0] == 400
    assert request(path="/api/liq/institutional-flows?id=blackrock-buidl-ethereum", method="GET")[0] == 400
    monkeypatch.setattr(server.institutional_flows, "monitor", lambda _: {"ok": False, "available": False, "error": "offline", "events": None})
    status, raw, _ = request(path="/api/liq/institutional-flows?id=blackrock-ibit-btc", method="GET")
    assert status == 502 and json.loads(raw)["events"] is None
    assert writes == []


def test_signals_endpoint_parallel_cache_build_handles_force_kwarg(terminal_http, monkeypatch):
    request, _, _ = terminal_http
    monkeypatch.setattr(server, "CACHE", server.TTLCache())
    sample_candles = [
        {"time": 1_700_000_000 + i * 900, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.2}
        for i in range(60)
    ]
    monkeypatch.setattr(
        server,
        "build_chart_payload",
        lambda sym, tf="15m", window="7d", model_id=1, mode="coin": {
            "ok": True,
            "stale": False,
            "barMinutes": 15,
            "candles": sample_candles,
            "walls": [],
        },
    )
    monkeypatch.setattr(server, "_get_htf_bos_context", lambda *a, **kw: (None, None))
    monkeypatch.setattr(
        server,
        "compute_signals_and_study",
        lambda sym, candles, bar_minutes, walls, **kw: {
            "ok": True,
            "sym": sym,
            "totalBars": len(candles),
            "signals": [],
            "activeBosWatches": [],
        },
    )
    status, raw, _ = request(path="/api/liq/signals?sym=BTC&tf=15m&window=7d&model=1&mode=coin", method="GET")
    assert status == 200
    payload = json.loads(raw)
    assert payload["ok"] is True
    assert payload["sym"] == "BTC"


def test_origin_may_match_forwarded_host_from_preview_proxy(terminal_http):
    """Arena preview proxy rewrites Host to loopback but the browser Origin stays
    on the *.e2b.app target (carried in X-Forwarded-Host) — must not be rejected."""
    request, writes, _ = terminal_http
    status, _, _ = request(
        body={"enabled": False},
        headers={
            "Origin": "https://3057-preview.e2b.app",
            "X-Forwarded-Host": "3057-preview.e2b.app",
        },
    )
    assert status == 200
    assert writes == [(False, "ui")]


def test_origin_still_rejected_when_forwarded_host_mismatches(terminal_http):
    request, writes, _ = terminal_http
    status, _, _ = request(
        body={"enabled": False},
        headers={
            "Origin": "https://evil.example",
            "X-Forwarded-Host": "3057-preview.e2b.app",
        },
    )
    assert status == 403
    status, _, _ = request(
        body={"enabled": False},
        headers={
            "Origin": "https://evil.example",
            "X-Forwarded-Host": "evil.example",
        },
    )
    # evil.example is not a valid authority (not loopback / *.e2b.app), so the
    # forwarded host cannot be used to legitimise the origin.
    assert status == 403
    assert writes == []


def test_forwarded_host_cannot_bypass_dns_rebinding_guard(terminal_http):
    request, _, _ = terminal_http
    status, _, _ = request(
        path="/",
        method="GET",
        headers={"Host": "evil.test", "X-Forwarded-Host": "3057-preview.e2b.app"},
    )
    assert status == 403


def test_csrf_token_persists_across_process_restarts(tmp_path):
    from liquidation_terminal.server.inhouse_liq_server import _load_or_create_csrf_token

    path = tmp_path / "session_csrf.token"
    first = _load_or_create_csrf_token(path)
    assert path.is_file()
    second = _load_or_create_csrf_token(path)
    assert second == first
    # Corrupt/invalid file content falls back to a fresh token without crashing.
    path.write_text("x", encoding="utf-8")
    third = _load_or_create_csrf_token(path)
    assert len(third) >= 16 and third != "x"


def test_health_exposes_bridge_recent_flag(terminal_http):
    request, _, _ = terminal_http
    status, raw, _ = request(path="/health", method="GET")
    assert status == 200
    payload = json.loads(raw)
    assert payload["ok"] is True
    assert isinstance(payload.get("bridge_recent"), bool)


def test_http_keep_alive_advertises_long_timeout_and_reuses_socket(terminal_http):
    request, _, port = terminal_http
    status, raw, headers = request(path="/health", method="GET")
    assert status == 200
    assert "timeout=65" in headers.get("Keep-Alive", "")
    assert server.LiqHandler.timeout >= 75.0
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        for _ in range(2):
            conn.request("GET", "/health", headers={"Host": "127.0.0.1"})
            resp = conn.getresponse()
            assert resp.status == 200
            assert json.loads(resp.read())["ok"] is True
    finally:
        conn.close()

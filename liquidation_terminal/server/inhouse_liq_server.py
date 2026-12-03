#!/usr/bin/env python3
"""
inhouse_liq_server.py — Production Localhost In-House Liquidation Legend & Footprint Signal Analyzer
Serves the compiled Tailwind CSS v4 + TypeScript 5 UI on http://127.0.0.1:3057 backed by
inhouse_liq_engine.py + inhouse_fp_signals.py (100% Binance Exchange-Direct, zero CoinGlass API calls).
"""

from __future__ import annotations

import argparse
import hmac
import json
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Tuple
from urllib.parse import parse_qs, urlparse

SERVER_DIR = Path(__file__).resolve().parent
PKG_ROOT = SERVER_DIR.parent
ROOT_DIR = PKG_ROOT.parent
UI_DIR = PKG_ROOT / "ui"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from liquidation_terminal.server.inhouse_liq_engine import (  # noqa: E402
    MODEL_SPECS,
    TF_MINUTES,
    WINDOW_DAYS,
    build_chart_payload,
    build_multi_tf_confluence,
    fetch_binance_live_stats,
    fetch_live_deep_trades,
    fetch_live_dom_snapshot,
    fetch_live_gex_levels,
    fetch_live_icebergs,
    fetch_live_liq_tape,
)
from liquidation_terminal.server.inhouse_fp_signals import build_footprint_bars, compute_signals_and_study  # noqa: E402
from liquidation_terminal.server.inhouse_whale_tracker import fetch_live_whale_orders  # noqa: E402
from liquidation_terminal.engine.liq_fp_live_engine import CORE_UNIVERSE, DEFAULT_STATE_PATH  # noqa: E402
from liquidation_terminal.engine.live_trade_store import DEFAULT_DB_PATH, LiveTradeStore  # noqa: E402

_LIVE_STORE: LiveTradeStore | None = None
_STORE_LOCK = threading.Lock()
_SESSION_CSRF_TOKEN: str = secrets.token_urlsafe(24)


def get_csrf_token() -> str:
    return _SESSION_CSRF_TOKEN


def _render_index_html() -> bytes:
    html = (UI_DIR / "index.html").read_text(encoding="utf-8")
    meta = f'<meta name="terminal-csrf" content="{_SESSION_CSRF_TOKEN}" />'
    if 'name="terminal-csrf"' not in html and "</head>" in html:
        html = html.replace("</head>", f"  {meta}\n</head>", 1)
    return html.encode("utf-8")


def set_live_store(store: LiveTradeStore | None) -> None:
    global _LIVE_STORE
    with _STORE_LOCK:
        _LIVE_STORE = store


def get_live_store() -> LiveTradeStore:
    global _LIVE_STORE
    with _STORE_LOCK:
        if _LIVE_STORE is None:
            _LIVE_STORE = LiveTradeStore(DEFAULT_DB_PATH)
        return _LIVE_STORE


def build_live_engine_payload(store: LiveTradeStore | None = None) -> Dict[str, Any]:
    """Serve live/dry closed-candle P3 setups, SQLite persistent PnL, trades, toggle switch & logs."""
    st_store = store or get_live_store()
    db_snap = st_store.get_dashboard_snapshot(log_limit=120, trade_limit=120)
    state: Dict[str, Any] = dict(db_snap.get("latest_snapshot") or {})
    if not state and DEFAULT_STATE_PATH.exists():
        try:
            state = json.loads(DEFAULT_STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            state = {}
    mi = state.get("model_info", {}) or {}
    exec_on = bool(db_snap.get("execution_enabled", False))
    return {
        "ok": True,
        "v3_active": bool(mi.get("version") == "liq_fp_ensemble_v3"),
        "shadow_symbols": ["XAUUSDT"],
        "execution_enabled": exec_on,
        "execution_toggled_ts": db_snap.get("execution_toggled_ts", 0),
        "breaker_state": db_snap.get("breaker_state", {}),
        "mode": "LIVE" if exec_on else "DRY",
        "last_scan_mode": state.get("mode", "DRY"),
        "strategy_profile": state.get("strategy_profile", "P3_PURE (4H WT_LIQ_TREND_CONT + 1H WT_LIQ_1H_CONT)"),
        "mt5_status": state.get("mt5_status", {}),
        "updated_at": state.get("updated_at", ""),
        "equity_usd": state.get("equity_usd", 0.0),
        "book_risk_usd": state.get("book_risk_usd", 0.0),
        "core_universe": CORE_UNIVERSE,
        "asset_tfs": state.get("asset_tfs", {}),
        "model_info": mi,
        "active_setups": state.get("active_setups", []),
        "closed_signals": state.get("closed_signals", []),
        "recent_actions": state.get("recent_actions", []),
        "trail_edits": state.get("trail_edits", []),
        "open_positions": state.get("open_positions", []),
        "pending_orders": state.get("pending_orders", []),
        "trades": state.get("trades", []),
        "db_trades": db_snap.get("db_trades", []),
        "pnl_summary": db_snap.get("pnl_summary", {}),
        "trading_logs": db_snap.get("trading_logs", []),
        "replay_stats": state.get("replay_stats", {}),
    }

SYM_RE = re.compile(r"^[A-Za-z0-9]{1,15}$")
START_TIME = time.time()


class TTLCache:
    """Thread-safe TTL cache with stale-on-error fallback and single-flight dedupe."""

    def __init__(self, max_items: int = 128) -> None:
        self._lock = threading.Lock()
        self._data: Dict[Tuple[Any, ...], Tuple[float, Any]] = {}
        self._inflight: Dict[Tuple[Any, ...], threading.Event] = {}
        self._max = max_items

    def get_or_build(self, key: Tuple[Any, ...], ttl_s: float, builder) -> Any:
        now = time.time()
        with self._lock:
            entry = self._data.get(key)
            if entry and (now - entry[0]) < ttl_s:
                return entry[1]
            ev = self._inflight.get(key)
            if ev is None:
                ev = threading.Event()
                self._inflight[key] = ev
                owner = True
            else:
                owner = False

        if not owner:
            ev.wait(timeout=30.0)
            with self._lock:
                entry = self._data.get(key)
                if entry:
                    return entry[1]
            return builder()

        try:
            val = builder()
            with self._lock:
                if len(self._data) >= self._max:
                    oldest = min(self._data.items(), key=lambda kv: kv[1][0])[0]
                    self._data.pop(oldest, None)
                self._data[key] = (time.time(), val)
            return val
        except Exception:
            with self._lock:
                stale = self._data.get(key)
            if stale:
                out = dict(stale[1])
                out["stale"] = True
                return out
            raise
        finally:
            with self._lock:
                done_ev = self._inflight.pop(key, None)
                if done_ev:
                    done_ev.set()

    def count(self) -> int:
        with self._lock:
            return len(self._data)


CACHE = TTLCache(max_items=160)


class LiqHandler(BaseHTTPRequestHandler):
    def _send_bytes(self, code: int, content_type: str, body: bytes) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            return

    def _send_json(self, code: int, obj: Any) -> None:
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        self._send_bytes(code, "application/json; charset=utf-8", body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)

        if parsed.path in ("/", "/index.html"):
            self._send_bytes(200, "text/html; charset=utf-8", _render_index_html())
            return

        if parsed.path in ("/favicon.ico", "/favicon.svg"):
            svg_icon = (
                b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                b'<rect width="32" height="32" rx="8" fill="#060913"/>'
                b'<rect x="1.5" y="1.5" width="29" height="29" rx="6.5" fill="none" stroke="#38bdf8" stroke-opacity="0.45"/>'
                b'<path d="M7 21L13 13L18 17L25 8" fill="none" stroke="#00e5a8" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round"/>'
                b'<circle cx="25" cy="8" r="2.6" fill="#22d3ee"/>'
                b'</svg>'
            )
            self._send_bytes(200, "image/svg+xml", svg_icon)
            return

        if parsed.path == "/assets/app.css":
            self._send_bytes(200, "text/css; charset=utf-8", (UI_DIR / "dist" / "app.css").read_bytes())
            return

        if parsed.path == "/assets/app.js":
            self._send_bytes(200, "application/javascript; charset=utf-8", (UI_DIR / "dist" / "app.js").read_bytes())
            return

        if parsed.path == "/assets/liq_alert.mp3":
            self._send_bytes(200, "audio/mpeg", (UI_DIR / "assets" / "liq_alert.mp3").read_bytes())
            return

        if parsed.path == "/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "inhouse-liq-legend-pro",
                    "uptime_s": round(time.time() - START_TIME, 1),
                    "cache_entries": CACHE.count(),
                },
            )
            return

        qs = parse_qs(parsed.query)
        sym = qs.get("sym", qs.get("symbol", ["SOL"]))[0].upper().strip()
        if not SYM_RE.match(sym):
            self._send_json(400, {"ok": False, "error": f"Invalid symbol: {sym}"})
            return

        if parsed.path == "/api/liq/live":
            try:
                payload = CACHE.get_or_build(
                    ("live", sym),
                    ttl_s=0.8,
                    builder=lambda: {"ok": True, **fetch_binance_live_stats(sym)},
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/chart":
            tf = qs.get("tf", ["15m"])[0].lower().strip()
            win = qs.get("window", ["7d"])[0].lower().strip()
            mode = qs.get("mode", ["coin"])[0].lower().strip()
            try:
                model = int(qs.get("model", ["1"])[0])
            except ValueError:
                model = 0
            if tf not in TF_MINUTES or win not in WINDOW_DAYS or model not in MODEL_SPECS or mode not in ("coin", "pair"):
                self._send_json(400, {"ok": False, "error": "Invalid tf/window/model/mode parameter"})
                return
            ttl = 4.0 if win in ("12h", "24h", "1d", "3d", "5d", "7d", "14d", "30d") else 30.0
            try:
                payload = CACHE.get_or_build(
                    ("chart", sym, tf, win, model, mode),
                    ttl_s=ttl,
                    builder=lambda: build_chart_payload(sym, tf=tf, window=win, model_id=model, mode=mode),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/signals":
            tf = qs.get("tf", ["15m"])[0].lower().strip()
            win = qs.get("window", ["7d"])[0].lower().strip()
            mode = qs.get("mode", ["coin"])[0].lower().strip()
            try:
                model = int(qs.get("model", ["1"])[0])
            except ValueError:
                model = 0
            if tf not in TF_MINUTES or win not in WINDOW_DAYS or model not in MODEL_SPECS or mode not in ("coin", "pair"):
                self._send_json(400, {"ok": False, "error": "Invalid tf/window/model/mode parameter"})
                return
            ttl = 20.0 if win in ("12h", "24h", "1d", "3d", "5d", "7d", "14d", "30d") else 60.0
            try:
                def _build_sigs():
                    chart_p = CACHE.get_or_build(
                        ("chart", sym, tf, win, model, mode),
                        ttl_s=ttl,
                        builder=lambda: build_chart_payload(sym, tf=tf, window=win, model_id=model, mode=mode),
                    )
                    return compute_signals_and_study(
                        sym,
                        chart_p["candles"],
                        chart_p["barMinutes"],
                        chart_p.get("walls"),
                    )

                payload = CACHE.get_or_build(("sigs", sym, tf, win, model, mode), ttl_s=ttl, builder=_build_sigs)
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path in ("/api/liq/fp", "/api/liq/footprint"):
            tf = qs.get("tf", ["15m"])[0].lower().strip()
            win = qs.get("window", ["7d"])[0].lower().strip()
            mode = qs.get("mode", ["coin"])[0].lower().strip()
            try:
                model = int(qs.get("model", ["1"])[0])
                start_ts = int(qs["start"][0]) if "start" in qs else None
                end_ts = int(qs["end"][0]) if "end" in qs else None
                tick_mult = float(qs.get("tick_mult", ["1.0"])[0])
                imb_ratio = float(qs.get("imb_ratio", ["3.0"])[0])
            except ValueError:
                model, start_ts, end_ts, tick_mult, imb_ratio = 0, None, None, 1.0, 3.0
            tick_mult = max(0.25, min(25.0, tick_mult))
            imb_ratio = max(1.2, min(10.0, imb_ratio))
            if tf not in TF_MINUTES or win not in WINDOW_DAYS or model not in MODEL_SPECS or mode not in ("coin", "pair"):
                self._send_json(400, {"ok": False, "error": "Invalid tf/window/model/mode parameter"})
                return
            ttl = 4.0
            try:
                def _build_fp():
                    chart_p = CACHE.get_or_build(
                        ("chart", sym, tf, win, model, mode),
                        ttl_s=4.0,
                        builder=lambda: build_chart_payload(sym, tf=tf, window=win, model_id=model, mode=mode),
                    )
                    return build_footprint_bars(
                        sym,
                        chart_p["candles"],
                        chart_p["barMinutes"],
                        start_ts=start_ts,
                        end_ts=end_ts,
                        max_bars=180,
                        tick_mult=tick_mult,
                        imb_ratio=imb_ratio,
                    )

                payload = CACHE.get_or_build(
                    ("fp", sym, tf, win, model, mode, start_ts, end_ts, round(tick_mult, 2), round(imb_ratio, 2)),
                    ttl_s=ttl,
                    builder=_build_fp,
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/confluence":
            mode = qs.get("mode", ["coin"])[0].lower().strip()
            try:
                model = int(qs.get("model", ["1"])[0])
            except ValueError:
                model = 0
            if model not in MODEL_SPECS or mode not in ("coin", "pair"):
                self._send_json(400, {"ok": False, "error": "Invalid model/mode parameter"})
                return
            try:
                payload = CACHE.get_or_build(
                    ("conf", sym, model, mode),
                    ttl_s=60.0,
                    builder=lambda: build_multi_tf_confluence(sym, model_id=model, mode=mode),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path in ("/api/liq/live-engine", "/api/live/engine"):
            self._send_json(200, build_live_engine_payload())
            return

        if parsed.path == "/api/liq/tape":
            try:
                limit = int(qs.get("limit", ["120"])[0])
            except ValueError:
                limit = 120
            try:
                payload = CACHE.get_or_build(
                    ("tape", sym, limit),
                    ttl_s=1.5,
                    builder=lambda: fetch_live_liq_tape(sym=sym, limit=limit),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/icebergs":
            try:
                limit = int(qs.get("limit", ["100"])[0])
            except ValueError:
                limit = 100
            try:
                min_usd = float(qs.get("min_usd", ["5000"])[0])
            except ValueError:
                min_usd = 5000.0
            try:
                payload = CACHE.get_or_build(
                    ("icebergs", sym, limit, int(min_usd)),
                    ttl_s=1.5,
                    builder=lambda: fetch_live_icebergs(sym=sym, limit=limit, min_usd=min_usd),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/dom":
            try:
                levels = int(qs.get("levels", ["24"])[0])
            except ValueError:
                levels = 24
            try:
                payload = CACHE.get_or_build(
                    ("dom", sym, levels),
                    ttl_s=1.0,
                    builder=lambda: fetch_live_dom_snapshot(sym=sym, levels=levels),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/deep-trades":
            try:
                limit = int(qs.get("limit", ["100"])[0])
            except ValueError:
                limit = 100
            try:
                min_usd = float(qs.get("min_usd", ["15000"])[0])
            except ValueError:
                min_usd = 15000.0
            try:
                payload = CACHE.get_or_build(
                    ("deep-trades", sym, limit, int(min_usd)),
                    ttl_s=1.5,
                    builder=lambda: fetch_live_deep_trades(sym=sym, limit=limit, min_usd=min_usd),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/gex":
            try:
                payload = CACHE.get_or_build(
                    ("gex", sym),
                    ttl_s=25.0,
                    builder=lambda: fetch_live_gex_levels(sym=sym),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/sweep-timing":
            from liquidation_terminal.server.inhouse_sweep_hazard import fetch_live_sweep_timing

            tf = qs.get("tf", ["15m"])[0].lower().strip()
            win = qs.get("window", ["7d"])[0].lower().strip()
            mode = qs.get("mode", ["coin"])[0].lower().strip()
            try:
                model = int(qs.get("model", ["1"])[0])
            except ValueError:
                model = 1
            if tf not in TF_MINUTES:
                tf = "15m"
            if win not in WINDOW_DAYS:
                win = "7d"
            if model not in MODEL_SPECS:
                model = 1
            if mode not in ("coin", "pair"):
                mode = "coin"

            try:
                def _build_st():
                    cp = CACHE.get_or_build(
                        ("chart", sym, tf, win, model, mode),
                        ttl_s=8.0,
                        builder=lambda: build_chart_payload(sym, tf=tf, window=win, model_id=model, mode=mode),
                    )
                    return fetch_live_sweep_timing(sym=sym, chart_payload=cp)

                payload = CACHE.get_or_build(
                    ("sweep-timing", sym, tf, win, model, mode),
                    ttl_s=8.0,
                    builder=_build_st,
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/universe":
            from liquidation_terminal.server.inhouse_sweep_hazard import DEFAULT_RADAR_SYMS, RADAR_PACKS

            self._send_json(
                200,
                {
                    "ok": True,
                    "default_radar_syms": list(DEFAULT_RADAR_SYMS),
                    "packs": {k: list(v) for k, v in RADAR_PACKS.items()},
                },
            )
            return

        if parsed.path == "/api/liq/sweep-radar":
            from liquidation_terminal.server.inhouse_sweep_hazard import DEFAULT_RADAR_SYMS, RADAR_PACKS, fetch_multi_asset_sweep_radar

            pack = qs.get("pack", [""])[0].lower().strip()
            pack_syms = RADAR_PACKS.get(pack)
            raw_syms = qs.get("syms", [",".join(pack_syms or DEFAULT_RADAR_SYMS)])[0]
            syms_list = [x.strip().upper() for x in raw_syms.split(",") if x.strip() and SYM_RE.match(x.strip().upper())][:20]
            if not syms_list:
                syms_list = list(pack_syms or DEFAULT_RADAR_SYMS)
            mode = qs.get("mode", ["coin"])[0].lower().strip()
            if mode not in ("coin", "pair"):
                mode = "coin"
            try:
                model = int(qs.get("model", ["1"])[0])
            except ValueError:
                model = 1
            if model not in MODEL_SPECS:
                model = 1

            try:
                payload = CACHE.get_or_build(
                    ("sweep-radar", pack, tuple(syms_list), model, mode),
                    ttl_s=30.0,
                    builder=lambda: fetch_multi_asset_sweep_radar(syms=syms_list, model_id=model, mode=mode),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/whales":
            scope = str(qs.get("scope", ["sym"])[0]).lower()
            if scope not in ("sym", "all"):
                scope = "sym"
            try:
                limit = int(qs.get("limit", ["120"])[0])
            except ValueError:
                limit = 120
            try:
                min_usd = float(qs.get("min_usd", ["25000"])[0])
            except ValueError:
                min_usd = 25000.0
            named_only = str(qs.get("named_only", ["0"])[0]).strip().lower() in ("1", "true", "yes")
            smart_only = str(qs.get("smart_only", ["0"])[0]).strip().lower() in ("1", "true", "yes")
            custom_raw = str(qs.get("custom", [""])[0])
            try:
                payload = CACHE.get_or_build(
                    ("whales", sym, scope, limit, int(min_usd), named_only, smart_only, custom_raw[:256]),
                    ttl_s=10.0,
                    builder=lambda: fetch_live_whale_orders(
                        sym=sym,
                        scope=scope,
                        min_usd=min_usd,
                        limit=limit,
                        named_only=named_only,
                        smart_only=smart_only,
                        custom_raw=custom_raw,
                    ),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/liq/live-engine/toggle":
            host_hdr = str(self.headers.get("Host") or "").split(":")[0].lower().strip()
            allowed_host = host_hdr in ("", "127.0.0.1", "localhost", "[::1]") or host_hdr.endswith(".e2b.app")
            if not allowed_host:
                self._send_json(403, {"ok": False, "error": f"Disallowed Host header: {host_hdr}"})
                return
            origin_hdr = str(self.headers.get("Origin") or "").strip().lower()
            allowed_origin = (
                not origin_hdr
                or origin_hdr.startswith(("http://127.0.0.1", "http://localhost", "https://127.0.0.1", "https://localhost"))
                or (origin_hdr.startswith("https://") and origin_hdr.endswith(".e2b.app"))
            )
            if not allowed_origin:
                self._send_json(403, {"ok": False, "error": "Disallowed cross-origin request"})
                return
            ctype = str(self.headers.get("Content-Type") or "").lower()
            if not ctype.startswith("application/json"):
                self._send_json(415, {"ok": False, "error": "Content-Type must be application/json"})
                return
            tok_hdr = str(self.headers.get("X-Terminal-Token") or "").strip()
            if not tok_hdr or not hmac.compare_digest(tok_hdr, _SESSION_CSRF_TOKEN):
                self._send_json(403, {"ok": False, "error": "Invalid or missing X-Terminal-Token"})
                return
            try:
                clen = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(min(max(clen, 0), 65536)) if clen > 0 else b"{}"
                req = json.loads(raw.decode("utf-8") or "{}")
                if "enabled" not in req:
                    self._send_json(400, {"ok": False, "error": "Missing 'enabled' boolean"})
                    return
                res = get_live_store().set_execution_enabled(
                    bool(req["enabled"]),
                    actor=str(req.get("actor", "ui"))[:40],
                )
                self._send_json(200, {**res, **build_live_engine_payload()})
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def log_message(self, format: str, *args: Any) -> None:
        return


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def finish_request(self, request, client_address) -> None:
        import socket
        try:
            request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass
        super().finish_request(request, client_address)


def main() -> int:
    ap = argparse.ArgumentParser(description="Production Localhost In-House Liquidation Legend Server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=3057)
    args = ap.parse_args()
    srv = ReusableThreadingHTTPServer((args.host, args.port), LiqHandler)
    print(f"[InHouseLiqLegend] Listening on http://{args.host}:{args.port} (Tailwind v4 + TS + Signals Pro)", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

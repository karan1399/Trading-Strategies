"""HTTP server for the CoinGlass 48-Asset Tri-Layout Live Terminal (:3058)."""
from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from urllib.parse import parse_qs, urlparse

from coinglass_live_3058.engine import CG3058Engine
from coinglass_live_3058.inst_tracker import HyperliquidInstTracker
from coinglass_live_3058.ray_tracker import RayTracker
from coinglass_live_3058.store import CG3058Store

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_INDEX = STATIC_DIR / "index.html"


def make_handler(
    engine: CG3058Engine,
    store: CG3058Store,
    ray_tracker: RayTracker | None = None,
    inst_tracker: HyperliquidInstTracker | None = None,
):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _safe_send(self, code: int, content_type: str, raw: bytes) -> None:
            try:
                self.send_response(code)
                if content_type:
                    self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if raw:
                    self.wfile.write(raw)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                return

        def _json(self, code: int, payload: Any) -> None:
            self._safe_send(code, "application/json; charset=utf-8", json.dumps(payload).encode("utf-8"))

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/favicon.ico":
                self._safe_send(204, "", b"")
                return
            if path == "/":
                self._safe_send(200, "text/html; charset=utf-8", STATIC_INDEX.read_bytes())
                return
            if path.startswith("/static/"):
                rel = path[len("/static/"):].lstrip("/")
                try:
                    static_root = STATIC_DIR.resolve()
                    target = (static_root / rel).resolve()
                    if target.is_relative_to(static_root) and target.is_file():
                        ext = target.suffix.lower()
                        ctype = {
                            ".png": "image/png",
                            ".svg": "image/svg+xml",
                            ".jpg": "image/jpeg",
                            ".webp": "image/webp",
                            ".css": "text/css; charset=utf-8",
                        }.get(ext)
                        if ctype:
                            self._safe_send(200, ctype, target.read_bytes())
                            return
                except Exception:
                    pass
                self._json(404, {"ok": False, "error": "static_not_found"})
                return
            if path == "/api/status":
                self._json(200, engine.status_payload())
                return
            if path == "/api/signals":
                limit = 100
                if "?" in self.path:
                    qs = parse_qs(self.path.split("?", 1)[1])
                    try:
                        limit = int((qs.get("limit") or ["100"])[0])
                    except Exception:
                        limit = 100
                st = store.snapshot_signals_trades(limit=limit)
                self._json(200, {"ok": True, "signals": st["signals"], "trades": st["trades"], "summary": st["summary"]})
                return
            if path == "/api/performance":
                self._json(200, {"ok": True, **store.snapshot_strategy_perf()})
                return
            if path == "/api/logs":
                self._json(200, {"ok": True, "logs": store.recent_logs(120)})
                return
            if path == "/api/backtest":
                self._json(200, {"ok": True, **(engine.backtest_summary or {})})
                return
            if path == "/api/equity-curve":
                ec_p = Path(__file__).resolve().parent / "data" / "runtime" / "equity_curve.json"
                if ec_p.exists():
                    self._json(200, {"ok": True, **json.loads(ec_p.read_text(encoding="utf-8"))})
                else:
                    self._json(200, {"ok": False, "points": []})
                return
            if path == "/api/equity-curve-5k":
                ec5_p = Path(__file__).resolve().parent / "data" / "runtime" / "equity_curve_5k.json"
                if ec5_p.exists():
                    self._json(200, {"ok": True, **json.loads(ec5_p.read_text(encoding="utf-8"))})
                else:
                    self._json(200, {"ok": False, "points": []})
                return
            if path == "/api/alpha-baskets":
                ab_p = Path(__file__).resolve().parent / "data" / "runtime" / "alpha_baskets.json"
                if ab_p.exists():
                    self._json(200, {"ok": True, **json.loads(ab_p.read_text(encoding="utf-8"))})
                else:
                    self._json(200, {"ok": False, "baskets": {}})
                return
            if path == "/api/rays":
                if ray_tracker is None:
                    self._json(200, {"ok": False, "ready": False, "rows": [], "alerts": [], "latest_seq": 0})
                else:
                    self._json(200, ray_tracker.payload())
                return
            if path == "/api/inst-orders":
                if inst_tracker is None:
                    self._json(200, {"ok": False, "ready": False, "wallets": [], "positions": [], "open_orders": []})
                else:
                    qs = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                    coin_q = (qs.get("coin") or [""])[0]
                    try:
                        lim_q = int((qs.get("limit") or ["120"])[0])
                    except ValueError:
                        lim_q = 120
                    self._json(200, inst_tracker.payload(coin=coin_q, limit=lim_q))
                return
            self._json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/inst-orders/refresh":
                origin = (self.headers.get("Origin") or "").strip()
                if origin:
                    parsed_host = (urlparse(origin).hostname or "").lower()
                    if parsed_host not in ("127.0.0.1", "localhost"):
                        self._json(403, {"ok": False, "error": "forbidden_origin"})
                        return
                if inst_tracker is not None:
                    inst_tracker.request_refresh()
                    self._json(200, {"ok": True, "refreshing": True})
                else:
                    self._json(503, {"ok": False, "error": "inst_tracker_disabled"})
                return
            if path == "/api/rays/refresh":
                origin = (self.headers.get("Origin") or "").strip()
                if origin:
                    parsed_host = (urlparse(origin).hostname or "").lower()
                    if parsed_host not in ("127.0.0.1", "localhost"):
                        self._json(403, {"ok": False, "error": "forbidden_origin"})
                        return
                if ray_tracker is not None:
                    ray_tracker.request_refresh()
                    self._json(200, {"ok": True, "refreshing": True})
                else:
                    self._json(503, {"ok": False, "error": "ray_tracker_disabled"})
                return
            if path == "/api/toggle":
                origin = (self.headers.get("Origin") or "").strip()
                if origin:
                    parsed_host = (urlparse(origin).hostname or "").lower()
                    if parsed_host not in ("127.0.0.1", "localhost"):
                        self._json(403, {"ok": False, "error": "forbidden_origin"})
                        return
                ln = int(self.headers.get("Content-Length") or "0")
                try:
                    body = json.loads(self.rfile.read(ln).decode("utf-8")) if ln > 0 else {}
                except Exception:
                    self._json(400, {"ok": False, "error": "bad_json"})
                    return
                venue = str(body.get("venue") or "").lower()
                enabled = bool(body.get("enabled"))
                if venue not in ("delta", "mt5", "ct_long", "fund_z", "h4_bidir", "perpdisc", "sp_ema1597", "sp_ema1597_only", "brk4h", "vwap4h", "vwap6h", "tl4h", "nest4h1h", "fib_gp", "comm7", "pb_short", "ray_day", "bos5m"):
                    self._json(400, {"ok": False, "error": "invalid_venue"})
                    return
                if enabled and venue != "sp_ema1597_only" and not bool(body.get("confirm")):
                    self._json(400, {"ok": False, "error": "confirm_required"})
                    return
                key = {
                    "delta": "delta_exec_enabled",
                    "mt5": "mt5_exec_enabled",
                    "ct_long": "ct_long_exec_enabled",
                    "fund_z": "fund_z_exec_enabled",
                    "h4_bidir": "h4_bidir_exec_enabled",
                    "perpdisc": "perpdisc_exec_enabled",
                    "sp_ema1597": "sp_ema1597_exec_enabled",
                    "sp_ema1597_only": "sp_ema1597_only_mode",
                    "brk4h": "brk4h_exec_enabled",
                    "vwap4h": "vwap4h_exec_enabled",
                    "vwap6h": "vwap6h_exec_enabled",
                    "tl4h": "tl4h_exec_enabled",
                    "nest4h1h": "nest4h1h_exec_enabled",
                    "fib_gp": "fib_gp_exec_enabled",
                    "comm7": "comm7_exec_enabled",
                    "pb_short": "pb_short_exec_enabled",
                    "ray_day": "ray_day_exec_enabled",
                    "bos5m": "bos5m_exec_enabled",
                }[venue]
                store.set_kv(key, enabled)
                if venue == "sp_ema1597_only":
                    store.log("TOGGLE", f"SP_EMA1597_ONLY mode set to {'ON (new entries limited to SP-1597 DRY; open SL/trails protected)' if enabled else 'OFF (all lanes active)'}")
                else:
                    store.log("TOGGLE", f"{venue.upper()} execution set to {'ON (LIVE)' if enabled else 'OFF (DRY)'}")
                self._json(200, {"ok": True, "venue": venue, "enabled": enabled})
                return
            self._json(404, {"ok": False, "error": "not_found"})

    return Handler


def _ensure_headless_stdio(log_path: Path | None = None) -> None:
    """Ensure pythonw.exe / hidden WMI launches write stdout/stderr safely without allocating a console."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    target = log_path or (Path(__file__).resolve().parent / "data" / "cg3058_server.log")
    target.parent.mkdir(parents=True, exist_ok=True)
    fh = open(target, "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = fh
    if sys.stderr is None:
        sys.stderr = fh


def main() -> None:
    _ensure_headless_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=3058)
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--no-poll", action="store_true")
    args = ap.parse_args()

    store = CG3058Store()
    engine = CG3058Engine(store)
    ray_tracker = RayTracker(engine)
    inst_tracker = HyperliquidInstTracker()
    if not args.no_poll:
        engine.start(interval_sec=args.interval)
        ray_tracker.start()
        inst_tracker.start()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(engine, store, ray_tracker, inst_tracker))
    print(f"[CG-3058] Serving Real-Time CoinGlass 48-Asset Tri-Layout Terminal at http://127.0.0.1:{args.port}/ (assets={len(engine.assets)}, interval={args.interval}s)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        inst_tracker.stop()
        ray_tracker.stop()
        engine.stop()
        store.close()


if __name__ == "__main__":
    main()

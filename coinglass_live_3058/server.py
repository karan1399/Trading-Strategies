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

from coinglass_live_3058.engine import CG3058Engine
from coinglass_live_3058.store import CG3058Store

STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"


def make_handler(engine: CG3058Engine, store: CG3058Store):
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
            if path == "/api/status":
                self._json(200, engine.status_payload())
                return
            if path == "/api/signals":
                limit = 100
                if "?" in self.path:
                    from urllib.parse import parse_qs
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
                ec_p = Path(__file__).resolve().parents[1] / "historical_data" / "coinglass_real_90d" / "equity_curve.json"
                if ec_p.exists():
                    self._json(200, {"ok": True, **json.loads(ec_p.read_text(encoding="utf-8"))})
                else:
                    self._json(200, {"ok": False, "points": []})
                return
            self._json(404, {"ok": False, "error": "not_found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/toggle":
                ln = int(self.headers.get("Content-Length") or "0")
                try:
                    body = json.loads(self.rfile.read(ln).decode("utf-8")) if ln > 0 else {}
                except Exception:
                    self._json(400, {"ok": False, "error": "bad_json"})
                    return
                venue = str(body.get("venue") or "").lower()
                enabled = bool(body.get("enabled"))
                if venue not in ("delta", "mt5", "ct_long", "fund_z", "h4_bidir", "perpdisc"):
                    self._json(400, {"ok": False, "error": "invalid_venue"})
                    return
                if enabled and not bool(body.get("confirm")):
                    self._json(400, {"ok": False, "error": "confirm_required"})
                    return
                key = {
                    "delta": "delta_exec_enabled",
                    "mt5": "mt5_exec_enabled",
                    "ct_long": "ct_long_exec_enabled",
                    "fund_z": "fund_z_exec_enabled",
                    "h4_bidir": "h4_bidir_exec_enabled",
                    "perpdisc": "perpdisc_exec_enabled",
                }[venue]
                store.set_kv(key, enabled)
                store.log("TOGGLE", f"{venue.upper()} execution set to {'ON (LIVE)' if enabled else 'OFF (DRY)'}")
                self._json(200, {"ok": True, "venue": venue, "enabled": enabled})
                return
            self._json(404, {"ok": False, "error": "not_found"})

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=3058)
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--no-poll", action="store_true")
    args = ap.parse_args()

    store = CG3058Store()
    engine = CG3058Engine(store)
    if not args.no_poll:
        engine.start(interval_sec=args.interval)
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(engine, store))
    print(f"[CG-3058] Serving Real-Time CoinGlass 48-Asset Tri-Layout Terminal at http://127.0.0.1:{args.port}/ (assets={len(engine.assets)}, interval={args.interval}s)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        engine.stop()
        store.close()


if __name__ == "__main__":
    main()

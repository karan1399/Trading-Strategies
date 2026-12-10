#!/usr/bin/env python3
"""
arena_terminal_launch.py — Arena-side launcher for the :3057 liquidation terminal.

Why this exists
---------------
`desk/AUTHORITY.md` §1 makes Antigravity the SOLE execution authority (Delta Exchange
+ MT5).  Arena may analyse and propose; it may never arm, amend or cancel an order.
The stock launcher (`liquidation_terminal/start_live_terminal.py`) starts the P3
execution worker and leaves `execution_control_enabled = True`, which exposes
`/api/liq/live-engine/toggle` and `/api/liq/live-engine/dry-action`.

This launcher starts the READ-ONLY analysis surface only:
  * no P3 execution worker (no MT5/Delta client is ever contacted)
  * `execution_control_enabled = False` → every execution-control route answers
    "execution control unavailable" instead of arming anything.

Usage:
    python3 scripts/arena_terminal_launch.py --host 0.0.0.0 --port 3057
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

from liquidation_terminal.server import inhouse_liq_server as srv  # noqa: E402


def _install_feed_mirror() -> None:
    """Serve the terminal's exchange fetches from the local live-feed mirror.

    The patch is installed AFTER the engine module is imported on purpose: the
    engine snapshots `urllib.request.urlopen` at import time and treats a patched
    opener as "offline mirror mode" (no transport-failure firewall, no stale
    parquet fallback).  The mirror only ever replays bodies that were pulled
    upstream and recorded with their fetch timestamp; a miss is a hard 404 so the
    feed is reported degraded instead of silently stale.

    The mirror is materialised from the committed capture store
    (`liquidation_terminal/feed_capture/`) first, so a wiped /tmp never loses
    the feed and the served bodies are reproducible from the repo alone.
    """
    try:
        from scripts.arena_feed_mirror import build_from_capture, install_patch
    except Exception:  # pragma: no cover - run as script, not package
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "arena_feed_mirror", Path(__file__).resolve().parent / "arena_feed_mirror.py")
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        build_from_capture()
        mod.install_patch()
        return
    build_from_capture()
    install_patch()


class ArenaReadOnlyTerminal(srv.ReusableThreadingHTTPServer):
    """Server subclass with execution control hard-disabled (propose-only)."""

    execution_control_enabled = False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=3057)
    ap.add_argument("--no-mirror", action="store_true",
                    help="Disable the local feed mirror (terminal will serve stale archive fallback)")
    args = ap.parse_args()
    if not args.no_mirror:
        _install_feed_mirror()
    httpd = ArenaReadOnlyTerminal((args.host, args.port), srv.LiqHandler)
    print(
        f"[ArenaTerminal] serving http://{args.host}:{args.port} "
        f"(read-only, execution_control_enabled=False, P3 worker NOT started)",
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[ArenaTerminal] shutting down", flush=True)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

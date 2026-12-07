#!/usr/bin/env python3
"""
start_live_terminal.py — Single-Command Production Launcher (P3 Engine + Legend Pro UI)

Starts both:
  1. In-House Legend Pro HTTP & UI server (http://127.0.0.1:3057) with persistent SQLite WAL store
  2. Closed-Candle P3 (`4H WT_LIQ_TREND_CONT` + `1H WT_LIQ_1H_CONT`) MT5 Execution / Dry-Run Worker

Safety & Persistence Guarantees:
  - Resets UI execution switch to OFF (DRY RUN · LOG ONLY) on every fresh launcher/PC reboot
  - Persists switch changes across browser refreshes, plus all DRY/LIVE trades, PnL, and logs in
    `engine/data/live_trades.db`
  - Only punches real orders on Blueberry Markets MT5 #5126976 when UI switch is ON AND MT5 Algo
    Trading button is green (`trade_allowed == True`); logs DRY paper trades otherwise
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import webbrowser

os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

PKG_ROOT = Path(__file__).resolve().parent
ROOT = PKG_ROOT.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.engine.liq_fp_live_engine import LiqFpLiveEngine, build_expanded_universe  # noqa: E402
from liquidation_terminal.engine.live_trade_store import DEFAULT_DB_PATH, LiveTradeStore  # noqa: E402
import liquidation_terminal.server.inhouse_liq_server as srv_mod  # noqa: E402

P3_PURE_SETUPS = {"WT_LIQ_TREND_CONT", "WT_LIQ_1H_CONT", "EMA_SHELF_LIQ_BOUNCE"}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Single-file P3 Live Engine + Legend Pro Terminal Launcher")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=3057)
    ap.add_argument("--poll-sec", type=int, default=60)
    ap.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    ap.add_argument("--no-browser", action="store_true", help="Do not auto-open browser tab")
    ap.add_argument("--ui-only", action="store_true", help="Serve analytics without starting or arming the trading worker")
    ap.add_argument("--dry-once", action="store_true", help="Run one engine cycle synchronously and exit")
    return ap


def _compute_ui_src_hash(ui_dir: Path) -> str:
    rel_files = ["index.html", "input.css"]
    src_dir = ui_dir / "src"
    if src_dir.is_dir():
        for p in src_dir.rglob("*"):
            if p.is_file():
                rel_files.append(p.relative_to(ui_dir).as_posix())
    rel_files.sort()
    h = hashlib.sha256()
    for rel in rel_files:
        fp = ui_dir / rel
        if not fp.is_file():
            continue
        body = fp.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        h.update(f"{rel}\0{body}\0".encode("utf-8"))
    return h.hexdigest()


def ensure_ui_built() -> None:
    ui_dir = PKG_ROOT / "ui"
    dist_js = ui_dir / "dist" / "app.js"
    dist_css = ui_dir / "dist" / "app.css"
    hash_file = ui_dir / "dist" / "src_hash.txt"
    has_prebuilt = dist_js.exists() and dist_css.exists() and dist_js.stat().st_size > 0 and dist_css.stat().st_size > 0

    cur_hash = _compute_ui_src_hash(ui_dir)
    if has_prebuilt and hash_file.is_file():
        try:
            if hash_file.read_text(encoding="utf-8").strip() == cur_hash:
                return
        except OSError:
            pass

    watch_paths = list((ui_dir / "src").rglob("*")) + [
        ui_dir / "input.css",
        ui_dir / "index.html",
    ]
    newest_src = max(
        (p.stat().st_mtime for p in watch_paths if p.is_file()),
        default=0.0,
    )
    needs_build = (
        (not has_prebuilt)
        or (not hash_file.is_file() and (dist_js.stat().st_mtime + 2.0 < newest_src or dist_css.stat().st_mtime + 2.0 < newest_src))
        or (hash_file.is_file())
    )
    if not needs_build:
        return
    if shutil.which("node") is None or not (ROOT / "node_modules").is_dir():
        if has_prebuilt:
            print("[Launcher] Using prebuilt Legend UI bundle (Node/node_modules not installed locally).", flush=True)
            return
        raise RuntimeError("Legend UI bundle missing and Node.js/node_modules unavailable to build it.")
    print("[Launcher] Building Legend UI bundle...", flush=True)
    subprocess.run(["node", str(ui_dir / "build.mjs")], cwd=str(ROOT), check=True)


def run_engine_loop(eng: LiqFpLiveEngine, poll_sec: int, stop_ev: threading.Event) -> None:
    interval = max(15, int(poll_sec))
    while not stop_ev.is_set():
        try:
            with srv_mod._DRY_ACTION_LOCK:
                if eng.store is not None:
                    exec_live = eng.store.get_execution_enabled()
                    dry_prof = str(eng.store.get_kv("dry_profile") or "P3_PURE").upper() if hasattr(eng.store, "get_kv") else "P3_PURE"
                    eng.setup_allowlist = set(P3_PURE_SETUPS) if (exec_live or dry_prof != "ALL_V3") else None
                st = eng.step_once(dry=None)
            ready = sum(1 for s in st.get("active_setups", []) if s.get("status") == "READY_SETUP")
            mt5_s = st.get("mt5_status") or {}
            print(
                f"[{st.get('updated_at', '')}] mode={st.get('mode')} mt5={mt5_s.get('login')} "
                f"eq=${float(st.get('equity_usd', 0.0)):.2f} risk=${float(st.get('book_risk_usd', 0.0)):.2f} "
                f"ready={ready} actions={len(st.get('recent_actions', []))}",
                flush=True,
            )
        except Exception as exc:
            print(f"[P3Engine] cycle error: {exc}", flush=True)
            if eng.store is not None:
                eng.store.append_log("ERROR", "DRY", "ERROR", f"Engine cycle error: {exc}")
        stop_ev.wait(timeout=interval)


def _unlink_lock_if_owned(lock_path: Path) -> None:
    try:
        txt = lock_path.read_text(encoding="utf-8").strip()
    except OSError:
        return
    owner_pid = 0
    if txt:
        if txt.isdigit():
            owner_pid = int(txt)
        else:
            try:
                raw = json.loads(txt)
                if isinstance(raw, dict):
                    owner_pid = int(raw.get("pid") or 0)
            except Exception:
                owner_pid = 0
    if owner_pid not in (0, os.getpid()):
        return
    lock_path.unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        try:
            import ctypes
            handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            code = ctypes.c_ulong(0)
            ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(handle)
            return bool(ok and code.value == 259)  # STILL_ACTIVE
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_instance_lock(lock_path: Path) -> Path:
    """Prevent duplicate terminal processes from racing bar cursors & order sizing (F-10)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            finally:
                os.close(fd)
            return lock_path
        except FileExistsError:
            try:
                old_pid = int(lock_path.read_text(encoding="utf-8").strip() or "0")
            except Exception:
                old_pid = 0
            if _pid_alive(old_pid):
                raise RuntimeError(f"Another terminal engine instance is already running (PID={old_pid}, lock={lock_path})")
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass
    raise RuntimeError(f"Unable to acquire terminal lock: {lock_path}")


def main() -> int:
    args = build_parser().parse_args()
    if args.ui_only and args.dry_once:
        raise SystemExit("--ui-only and --dry-once cannot be combined")
    lock_path: Path | None = None
    store = None
    srv = None
    worker = None
    stop_ev = threading.Event()
    try:
        if not args.ui_only:
            # One execution worker per ledger, even when HTTP ports differ.
            lock_path = acquire_instance_lock(args.db_path.with_suffix(".engine.lock"))
        store = LiveTradeStore(args.db_path)
        if not args.ui_only:
            store.reset_execution_on_boot()
        srv_mod.set_live_store(store)

        eng = None
        if not args.ui_only:
            state_path = (
                srv_mod.DEFAULT_STATE_PATH
                if Path(args.db_path).resolve() == Path(DEFAULT_DB_PATH).resolve()
                else Path(args.db_path).with_suffix(".state.json")
            )
            eng = LiqFpLiveEngine(
                state_path=state_path,
                store=store,
                universe=build_expanded_universe(),
                setup_allowlist=P3_PURE_SETUPS,
                runner_mode=True,
            )
        if args.dry_once:
            st = eng.step_once(dry=True)
            print(f"[Launcher] dry-once complete: mode={st['mode']} setups={len(st.get('active_setups', []))}", flush=True)
            return 0

        ensure_ui_built()
        srv = srv_mod.ReusableThreadingHTTPServer((args.host, args.port), srv_mod.LiqHandler)
        srv.execution_control_enabled = not args.ui_only
        if eng is not None:
            worker = threading.Thread(target=run_engine_loop, args=(eng, args.poll_sec, stop_ev), daemon=True)
            worker.start()

        browser_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
        url = f"http://{browser_host}:{args.port}/"
        print(f"[P3 Live Terminal] Serving at http://{args.host}:{args.port}/", flush=True)
        print(f"[P3 Live Terminal] SQLite DB: {args.db_path} | {'UI ONLY · execution controls disabled' if args.ui_only else 'Initial switch: DRY RUN (OFF)'}", flush=True)
        if not args.no_browser:
            threading.Timer(1.2, lambda: webbrowser.open(url)).start()
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\n[P3 Live Terminal] Shutting down...", flush=True)
        return 0
    finally:
        stop_ev.set()
        if srv is not None:
            srv.server_close()
        if worker is not None:
            worker.join(timeout=15)
        # Do not close SQLite underneath an in-progress worker cycle.
        if store is not None and not (worker and worker.is_alive()):
            store.close()
            srv_mod.set_live_store(None)
        if lock_path is not None:
            _unlink_lock_if_owned(lock_path)


if __name__ == "__main__":
    raise SystemExit(main())

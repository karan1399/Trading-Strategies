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
  - Only punches real orders on Blueberry Markets MT5 #5132026 when UI switch is ON AND MT5 Algo
    Trading button is green (`trade_allowed == True`); logs DRY paper trades otherwise
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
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
from liquidation_terminal.engine.liq_z2_tracker import LiqZ2DryTracker, Z2_SETUP_TYPE  # noqa: E402
from liquidation_terminal.engine.live_trade_store import DEFAULT_DB_PATH, LiveTradeStore  # noqa: E402
from liquidation_terminal.engine.macro_narrative import is_narrative_json_mode  # noqa: E402
import liquidation_terminal.server.inhouse_liq_server as srv_mod  # noqa: E402

P3_PURE_SETUPS = {"WT_LIQ_TREND_CONT", "WT_LIQ_1H_CONT", "EMA_SHELF_LIQ_BOUNCE"}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Single-file P3 Live Engine + Legend Pro Terminal Launcher")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=3057)
    ap.add_argument("--poll-sec", type=int, default=20)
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


def _warm_primary_caches_bg() -> None:
    """Pre-warm BTC core terminal caches cleanly in background after HTTP server binds."""
    try:
        from liquidation_terminal.server.inhouse_liq_engine import (
            build_spike_feed_payload,
            fetch_live_deep_trades,
            fetch_live_dom_snapshot,
            fetch_live_gex_levels,
            fetch_live_icebergs,
            fetch_live_liq_tape,
        )
        from liquidation_terminal.engine.macro_narrative import get_asset_narrative
        from liquidation_terminal.server.inhouse_quant_models import build_quant_telemetry
        from liquidation_terminal.server.inhouse_whale_tracker import fetch_live_whale_orders

        now_i = int(time.time())
        bar_30m = now_i // 1800
        bn = get_asset_narrative("BTC")
        btc_narr_key = f"{bn['narrativeOnly']}:{bn['narrative']}:{int(bn.get('enabled', True))}:{int(bn['allowSqz'])}"
        jobs = [
            (("dom", "BTC", 20), 1.0, lambda: fetch_live_dom_snapshot("BTC", levels=20)),
            (("tape", "ALL", 120, 50000), 1.5, lambda: fetch_live_liq_tape("ALL", limit=120, min_usd=50000)),
            (("icebergs", "BTC", 100, 5000), 1.5, lambda: fetch_live_icebergs("BTC", limit=100, min_usd=5000)),
            (("deep-trades", "BTC", 100, 15000), 1.5, lambda: fetch_live_deep_trades("BTC", limit=100, min_usd=15000)),
            (("gex", "BTC"), 25.0, lambda: fetch_live_gex_levels("BTC")),
            (("whales", "BTC", "sym", 120, 25000, False, False, ""), 10.0, lambda: fetch_live_whale_orders("BTC")),
            (("spike-feed-30m", "BTC", bar_30m, btc_narr_key), 180.0, lambda: build_spike_feed_payload("BTC", tf="30m", window="14d")),
        ]
        for key, ttl_s, fn in jobs:
            try:
                srv_mod.CACHE.get_or_build(key, ttl_s=ttl_s, builder=fn)
            except Exception:
                pass
        try:
            srv_mod.CACHE.get_or_build(("quant", "BTC", "30m", "14d", 0.0), ttl_s=12.0, builder=lambda: build_quant_telemetry("BTC", tf="30m", window="14d", equity_usd=0.0))
        except Exception:
            pass
    except Exception:
        pass


def run_logical_sl_watcher(
    tracker: LiqZ2DryTracker,
    stop_ev: threading.Event,
    interval_sec: float = 0.5,
    book_refresh_sec: float = 3.0,
) -> None:
    """Dedicated sub-second continuous Bid-touch SL monitor + 3s live MT5 PnL refresh loop."""
    poll_s = max(0.25, float(interval_sec))
    refresh_s = max(1.0, float(book_refresh_sec))
    last_book_refresh = time.monotonic()
    while not stop_ev.is_set():
        try:
            le = getattr(tracker, "live_executor", None)
            st = getattr(tracker, "store", None)
            if le is not None and st is not None:
                # Always enforce protective Bid-SL closes for open MT5 positions even if new-entry execution is toggled OFF.
                closed_hits = le.monitor_logical_stops()
                now_mono = time.monotonic()
                if closed_hits or (now_mono - last_book_refresh) >= refresh_s:
                    last_book_refresh = now_mono
                    now_i = int(time.time())
                    mt5_st, raw_eq, brk_r, _mf, _ml, pos_o, ord_o, dls = le.probe_and_snapshot_book(now_i)
                    st.update_open_marks(
                        mt5_positions=pos_o,
                        mt5_orders=ord_o,
                        mt5_deals=dls,
                        mt5_verified=bool(mt5_st.get("account_match")),
                        now_ts=now_i,
                    )
                    patch_snap: dict[str, Any] = {
                        "updated_at": datetime.fromtimestamp(now_i, tz=timezone.utc).isoformat(),
                        "mt5_status": mt5_st,
                        "equity_usd": float(raw_eq if mt5_st.get("account_match") else 0.0),
                        "book_risk_usd": float(brk_r),
                        "open_positions": pos_o,
                        "pending_orders": ord_o,
                        "sl_monitor": le.get_sl_monitor_status() if hasattr(le, "get_sl_monitor_status") else {},
                    }
                    if mt5_st.get("account_match") and float(raw_eq or 0.0) > 0.0:
                        patch_snap["sizing_equity_usd"] = float(raw_eq)
                    if hasattr(st, "get_dry_pnl_summary"):
                        patch_snap["pnl_summary"] = st.get_dry_pnl_summary()
                    st.update_kv_dict("latest_snapshot", patch_snap)
                    srv_mod.invalidate_live_engine_cache()
        except Exception as exc_tick:
            print(f"[Z2Tracker] logical-SL watcher error: {exc_tick}", flush=True)
        stop_ev.wait(timeout=poll_s)


def run_engine_loop(
    tracker: LiqZ2DryTracker,
    poll_sec: int,
    stop_ev: threading.Event,
    *,
    dedicated_sl_watcher: bool = False,
) -> None:
    interval = max(20, int(poll_sec))
    first = True
    while not stop_ev.is_set():
        try:
            with srv_mod._DRY_ACTION_LOCK:
                if first:
                    cu = tracker.catch_up_only()
                    print(
                        f"[Z2Tracker Boot Catch-Up] checked={cu['checked']} closed={cu['closed']} "
                        f"sudo={cu['sudo_latched']} running={cu['still_open']}",
                        flush=True,
                    )
                st = tracker.step_once(force_scan=first)
                first = False
            srv_mod.invalidate_live_engine_cache()
            pnl_s = st.get("pnl_summary") or {}
            mt5_s = st.get("mt5_status") or {}
            max_risk_cfg = float(st["max_book_risk_usd"]) if st.get("max_book_risk_usd") is not None else 0.0
            max_pos_cfg = int(st["max_open_positions"]) if st.get("max_open_positions") is not None else 0
            risk_cap_s = f"${max_risk_cfg:.0f}" if max_risk_cfg > 0.0 else "NOCAP"
            pos_cap_s = str(max_pos_cfg) if max_pos_cfg > 0 else "NOCAP"
            print(
                f"[{st.get('updated_at', '')}] {st.get('mode', 'DRY')} Z2_30M_ONLY "
                f"dry_open={pnl_s.get('dry_open', 0)} dry_pnl=${float(pnl_s.get('dry_total_pnl_usd', 0.0)):+.2f} "
                f"mt5={mt5_s.get('reason', 'N/A')} eq=${float(st.get('equity_usd') or 0.0):.2f} "
                f"risk=${float(st.get('book_risk_usd') or 0.0):.2f}/{risk_cap_s} "
                f"live_pos={len(st.get('open_positions') or [])}/{pos_cap_s} ({st.get('scan_ms', 0.0):.0f}ms)",
                flush=True,
            )
        except Exception as exc:
            print(f"[Z2Tracker] cycle error: {exc}", flush=True)
            if tracker.store is not None:
                tracker.store.append_log("ERROR", "DRY", "ERROR", f"Z2 tracker cycle error: {exc}")
        if dedicated_sl_watcher:
            stop_ev.wait(timeout=interval)
            continue
        deadline = time.monotonic() + interval
        while not stop_ev.is_set():
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            if stop_ev.wait(timeout=min(0.5, rem)):
                break
            try:
                if tracker.live_executor is not None and tracker.store is not None and tracker.store.get_execution_enabled():
                    closed_hits = tracker.live_executor.monitor_logical_stops()
                    if closed_hits:
                        with srv_mod._DRY_ACTION_LOCK:
                            _, _, _, _, _, pos_o, ord_o, dls = tracker.live_executor.probe_and_snapshot_book(int(time.time()))
                            tracker.store.update_open_marks(
                                mt5_positions=pos_o, mt5_orders=ord_o, mt5_deals=dls, mt5_verified=True, now_ts=int(time.time())
                            )
                            srv_mod.invalidate_live_engine_cache()
            except Exception as exc_tick:
                print(f"[Z2Tracker] logical-SL tick error: {exc_tick}", flush=True)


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
    sl_watcher = None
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
        if not args.ui_only and args.dry_once:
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
        if args.dry_once and eng is not None:
            st = eng.step_once(dry=True)
            print(f"[Launcher] dry-once complete: mode={st['mode']} setups={len(st.get('active_setups', []))}", flush=True)
            return 0

        ensure_ui_built()
        srv = srv_mod.ReusableThreadingHTTPServer((args.host, args.port), srv_mod.LiqHandler)
        srv.execution_control_enabled = not args.ui_only
        srv.z2_backend_authoritative = not args.ui_only
        threading.Thread(target=_warm_primary_caches_bg, daemon=True, name="cache-warm-bg").start()
        if not args.ui_only:
            tracker = LiqZ2DryTracker(
                store=store,
                # Production launcher pins the Z2_BOS_NARRATIVE gate: a missing or corrupt
                # macro_narrative.json must fail CLOSED (no new signals), never silently
                # fall back to the unrestricted 134-asset both-sides legacy profile.
                narrative_only=True,
                risk_usd=15.0,
                enable_live_execution=True,
                min_trade_risk_usd=25.0,
                per_trade_risk_usd=30.0,
                max_book_risk_usd=0.0,
                max_open_positions=0,
            )
            worker = threading.Thread(
                target=run_engine_loop,
                args=(tracker, args.poll_sec, stop_ev),
                kwargs={"dedicated_sl_watcher": True},
                daemon=True,
                name="z2-engine-loop",
            )
            worker.start()
            sl_watcher = threading.Thread(
                target=run_logical_sl_watcher,
                args=(tracker, stop_ev, 0.5),
                daemon=True,
                name="bid-sl-watcher",
            )
            sl_watcher.start()

        browser_host = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
        url = f"http://{browser_host}:{args.port}/"
        print(f"[Z2 Single-Strategy Terminal] Serving at http://{args.host}:{args.port}/", flush=True)
        print(f"[Z2 Single-Strategy Terminal] SQLite DB: {args.db_path} | {'UI ONLY' if args.ui_only else f'Exclusive Strategy: {Z2_SETUP_TYPE} (Opt-B F3)'}", flush=True)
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
        if sl_watcher is not None:
            sl_watcher.join(timeout=5)
        if worker is not None:
            worker.join(timeout=15)
        # Do not close SQLite underneath an in-progress worker cycle.
        if store is not None and not ((worker and worker.is_alive()) or (sl_watcher and sl_watcher.is_alive())):
            store.close()
            srv_mod.set_live_store(None)
        if lock_path is not None:
            _unlink_lock_if_owned(lock_path)


if __name__ == "__main__":
    raise SystemExit(main())

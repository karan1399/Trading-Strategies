#!/usr/bin/env python3
"""
Continuous, conflict-safe Git pull + MT5 live book push daemon.

1. Polls origin/main every --interval seconds, pulls new commits cleanly, and
   prints newly added lines from desk/ARENA_LIVE_SIGNALS.md to stdout.
2. Exports live MT5 running positions, pending limit/stop orders, spreads, and
   all visible MT5 symbols to desk/MT5_LIVE_BOOK.md, and pushes updates to
   origin/main whenever open positions/orders change or every --push-interval
   seconds (so Arena.ai can audit running trades and suggest improvements).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.mt5_live_book_exporter import write_mt5_snapshot

SIGNAL_FILE = ROOT / "desk" / "ARENA_LIVE_SIGNALS.md"
MT5_BOOK_FILE = ROOT / "desk" / "MT5_LIVE_BOOK.md"
LOCK_FILE = ROOT / "desk" / ".git-sync.lock"


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def run_git(args: list[str], timeout: int = 45) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def get_head() -> str:
    res = run_git(["rev-parse", "HEAD"], timeout=10)
    return res.stdout.strip() if res.returncode == 0 else ""


def count_lines() -> int:
    if not SIGNAL_FILE.exists():
        return 0
    return len(SIGNAL_FILE.read_text(encoding="utf-8", errors="replace").splitlines())


def pull_if_behind(prev_lines: int) -> int:
    f_res = run_git(["fetch", "origin", "main"], timeout=30)
    if f_res.returncode != 0:
        print(f"[{utc_stamp()}] fetch_error: {f_res.stderr.strip() or f_res.stdout.strip()}", flush=True)
        return prev_lines

    c_res = run_git(["rev-list", "--count", "HEAD..origin/main"], timeout=10)
    if c_res.returncode != 0:
        return prev_lines
    behind = int(c_res.stdout.strip() or "0")
    if behind <= 0:
        return prev_lines

    dirty_res = run_git(["status", "--porcelain", "--untracked-files=no"], timeout=10)
    stashed = False
    if dirty_res.returncode == 0 and dirty_res.stdout.strip():
        s_res = run_git(["stash", "push", "-m", "arena-signals-pull-autostash"], timeout=20)
        stashed = s_res.returncode == 0 and "No local changes" not in s_res.stdout

    p_res = run_git(["pull", "--ff-only", "origin", "main"], timeout=30)
    if p_res.returncode != 0:
        # Fallback to rebase if local commits exist ahead of origin/main
        p_res = run_git(["pull", "--rebase", "origin", "main"], timeout=30)

    if stashed:
        pop_res = run_git(["stash", "pop"], timeout=20)
        if pop_res.returncode != 0:
            print(f"[{utc_stamp()}] stash_pop_warning: {pop_res.stderr.strip()}", flush=True)

    if p_res.returncode != 0:
        print(f"[{utc_stamp()}] pull_error: {p_res.stderr.strip() or p_res.stdout.strip()}", flush=True)
        return prev_lines

    new_head = get_head()[:9]
    lines = SIGNAL_FILE.read_text(encoding="utf-8", errors="replace").splitlines() if SIGNAL_FILE.exists() else []
    print(f"[{utc_stamp()}] PULLED {behind} commit(s) -> HEAD={new_head} | signal_lines={len(lines)}", flush=True)
    if len(lines) > prev_lines:
        added = lines[prev_lines:]
        print("--- NEW ARENA_LIVE_SIGNALS CONTENT ---", flush=True)
        for line in added:
            print(line, flush=True)
        print("---------------------------------------", flush=True)
    return len(lines)


def acquire_lock() -> bool:
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    if LOCK_FILE.exists():
        try:
            if (time.time() - LOCK_FILE.stat().st_mtime) < 120:
                return False
            LOCK_FILE.unlink(missing_ok=True)
        except OSError:
            return False
    try:
        fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        os.close(fd)
        return True
    except OSError:
        return False


def release_lock() -> None:
    try:
        LOCK_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def push_mt5_book_if_needed(
    last_sig: tuple[Any, ...] | None,
    last_push_ts: float,
    push_interval: int,
    force_push: bool = False,
) -> tuple[tuple[Any, ...] | None, float]:
    try:
        _, sig = write_mt5_snapshot(MT5_BOOK_FILE)
    except Exception as exc:
        print(f"[{utc_stamp()}] mt5_export_error: {exc}", flush=True)
        return last_sig, last_push_ts

    now = time.time()
    book_changed = last_sig is not None and sig != last_sig
    due_periodic = (now - last_push_ts) >= push_interval
    if not (force_push or book_changed or due_periodic):
        return sig, last_push_ts

    if not acquire_lock():
        print(f"[{utc_stamp()}] mt5_push_skipped: lock busy", flush=True)
        return sig, last_push_ts

    try:
        add_res = run_git(["add", "desk/MT5_LIVE_BOOK.md"], timeout=20)
        if add_res.returncode != 0:
            print(f"[{utc_stamp()}] mt5_add_error: {add_res.stderr.strip() or add_res.stdout.strip()}", flush=True)
            return sig, last_push_ts

        diff_res = run_git(["diff", "--cached", "--quiet", "--", "desk/MT5_LIVE_BOOK.md"], timeout=15)
        if diff_res.returncode != 0:
            msg = f"mt5-book: open={len(sig[0])} pending={len(sig[1])} [{utc_stamp()}]"
            c_res = run_git(["commit", "-m", msg, "--", "desk/MT5_LIVE_BOOK.md"], timeout=25)
            if c_res.returncode != 0:
                print(f"[{utc_stamp()}] mt5_commit_error: {c_res.stderr.strip() or c_res.stdout.strip()}", flush=True)
                return sig, last_push_ts

        for attempt in range(2):
            f_res = run_git(["fetch", "origin", "main"], timeout=30)
            if f_res.returncode != 0:
                print(f"[{utc_stamp()}] mt5_fetch_error: {f_res.stderr.strip() or f_res.stdout.strip()}", flush=True)
                return sig, last_push_ts

            behind_res = run_git(["rev-list", "--count", "HEAD..origin/main"], timeout=10)
            behind = int(behind_res.stdout.strip() or "0") if behind_res.returncode == 0 else 0
            if behind > 0:
                dirty_res = run_git(["status", "--porcelain", "--untracked-files=no"], timeout=10)
                stashed = False
                if dirty_res.returncode == 0 and dirty_res.stdout.strip():
                    s_res = run_git(["stash", "push", "-m", "mt5-push-autostash"], timeout=20)
                    stashed = s_res.returncode == 0 and "No local changes" not in s_res.stdout
                rb_res = run_git(["rebase", "origin/main"], timeout=35)
                if stashed:
                    run_git(["stash", "pop"], timeout=20)
                if rb_res.returncode != 0:
                    run_git(["rebase", "--abort"], timeout=15)
                    print(f"[{utc_stamp()}] mt5_rebase_error: {rb_res.stderr.strip() or rb_res.stdout.strip()}", flush=True)
                    return sig, last_push_ts

            ahead_res = run_git(["rev-list", "--count", "origin/main..HEAD"], timeout=10)
            ahead = int(ahead_res.stdout.strip() or "0") if ahead_res.returncode == 0 else 0
            if ahead <= 0:
                return sig, now

            p_res = run_git(["push", "origin", "main"], timeout=45)
            if p_res.returncode == 0:
                reason = "book_change" if book_changed else "periodic"
                print(
                    f"[{utc_stamp()}] PUSHED desk/MT5_LIVE_BOOK.md ({reason}) | "
                    f"open={len(sig[0])} pending={len(sig[1])} | HEAD={get_head()[:9]}",
                    flush=True,
                )
                return sig, now
            if attempt == 0:
                continue
            print(f"[{utc_stamp()}] mt5_push_error: {p_res.stderr.strip() or p_res.stdout.strip()}", flush=True)
    finally:
        release_lock()

    return sig, last_push_ts


def main() -> int:
    parser = argparse.ArgumentParser(description="Live git pull + MT5 book push daemon")
    parser.add_argument("--interval", type=int, default=15, help="Poll interval in seconds (default: 15)")
    parser.add_argument("--push-interval", type=int, default=60, help="MT5 book push interval in seconds (default: 60)")
    parser.add_argument("--no-push", action="store_true", help="Disable MT5 live book export/push")
    parser.add_argument("--once", action="store_true", help="Run a single check/push and exit")
    args = parser.parse_args()

    cur_lines = count_lines()
    last_sig: tuple[Any, ...] | None = None
    last_push_ts = 0.0
    print(
        f"[{utc_stamp()}] arena_signals_pull_daemon started | HEAD={get_head()[:9]} | "
        f"lines={cur_lines} | pull={args.interval}s | mt5_push={'OFF' if args.no_push else f'{args.push_interval}s'}",
        flush=True,
    )

    if args.once:
        pull_if_behind(cur_lines)
        if not args.no_push:
            push_mt5_book_if_needed(last_sig, last_push_ts, args.push_interval, force_push=True)
        return 0

    while True:
        try:
            cur_lines = pull_if_behind(cur_lines)
            if not args.no_push:
                last_sig, last_push_ts = push_mt5_book_if_needed(last_sig, last_push_ts, args.push_interval)
        except Exception as exc:
            print(f"[{utc_stamp()}] exception: {exc}", flush=True)
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    sys.exit(main())

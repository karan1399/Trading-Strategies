#!/usr/bin/env python3
"""
Continuous, conflict-safe Git pull daemon for desk/ARENA_LIVE_SIGNALS.md.

Polls origin/main every --interval seconds, pulls new commits cleanly
(auto-stashing dirty tracked files like desk/COUNCIL.md if needed and
restoring them afterward), and prints newly added lines from
desk/ARENA_LIVE_SIGNALS.md to stdout.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIGNAL_FILE = ROOT / "desk" / "ARENA_LIVE_SIGNALS.md"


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


def main() -> int:
    parser = argparse.ArgumentParser(description="Live git pull daemon for desk/ARENA_LIVE_SIGNALS.md")
    parser.add_argument("--interval", type=int, default=15, help="Poll interval in seconds (default: 15)")
    parser.add_argument("--once", action="store_true", help="Run a single check and exit")
    args = parser.parse_args()

    cur_lines = count_lines()
    print(f"[{utc_stamp()}] arena_signals_pull_daemon started | HEAD={get_head()[:9]} | lines={cur_lines} | interval={args.interval}s", flush=True)

    if args.once:
        pull_if_behind(cur_lines)
        return 0

    while True:
        try:
            cur_lines = pull_if_behind(cur_lines)
        except Exception as exc:
            print(f"[{utc_stamp()}] exception: {exc}", flush=True)
        time.sleep(max(5, args.interval))


if __name__ == "__main__":
    sys.exit(main())

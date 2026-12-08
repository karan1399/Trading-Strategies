#!/usr/bin/env python3
"""Shuffled-order pytest CI runner (HOTFIX, Q-906-R2/R3).

Runs the pytest suite multiple times with deterministic seed-based test orderings
to flush out order-dependent module-global state pollution (the class of failure
that made `test_fetch_live_agg_trades_deduplicates_and_supports_incremental_after_agg_id`
pass alone but fail in-suite on some orderings/hosts).

Usage:
    python scripts/run_pytest_shuffled.py --seeds 17,2026 [--paths liquidation_terminal/tests]

Exit code 0 iff every seeded run is green. Deterministic: same seed -> same order.
"""

from __future__ import annotations

import argparse
import random
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ID_PREFIX = "liquidation_terminal/tests/"


def collect_ids(paths: list[str]) -> list[str]:
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", *paths],
        cwd=REPO, capture_output=True, text=True,
    )
    if out.returncode != 0:
        sys.exit(f"[shuffled-pytest] collection failed:\n{out.stdout[-1500:]}\n{out.stderr[-1500:]}")
    ids = []
    for line in out.stdout.splitlines():
        line = line.strip()
        if line.startswith(ID_PREFIX) and "::" in line:
            ids.append(line)
    if not ids:
        sys.exit("[shuffled-pytest] no test ids collected — check --paths")
    return ids


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seeds", default="17,2026", help="comma-separated deterministic shuffle seeds")
    ap.add_argument("--paths", nargs="*", default=["liquidation_terminal/tests"])
    args = ap.parse_args()

    seeds = [int(s) for s in args.seeds.split(",") if s.strip()]
    ids = collect_ids(args.paths)
    print(f"[shuffled-pytest] collected {len(ids)} tests; seeds={seeds}")

    failures: list[int] = []
    for seed in seeds:
        order = list(ids)
        random.Random(seed).shuffle(order)
        t0 = time.time()
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", *order],
            cwd=REPO, capture_output=True, text=True,
        )
        dt = time.time() - t0
        tail = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        summary = tail[-1] if tail else "(no output)"
        print(f"[shuffled-pytest] seed {seed}: rc={proc.returncode} in {dt:.1f}s | {summary}")
        if proc.returncode != 0:
            failures.append(seed)
            print("\n".join(proc.stdout.splitlines()[-45:]))
            if proc.stderr.strip():
                print(proc.stderr[-800:])

    if failures:
        print(f"[shuffled-pytest] FAILED seeds: {failures}")
        sys.exit(1)
    print("[shuffled-pytest] ALL SHUFFLED RUNS GREEN")


if __name__ == "__main__":
    main()

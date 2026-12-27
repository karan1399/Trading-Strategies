"""4-Shard Parallel S3 Liquidation Backfill + Zero-Gap Merge + Full 407 Post-Dump Pipeline.

Runs 4 disjoint time-sharded CryptoHFTData S3 readers in parallel (--num-shards 4, --s3-workers 32)
preserving 100% of existing `_manifest_s3_liq.json` and `chunk_*.parquet` files:
  1. Launches shards 0..3 writing isolated `s{k}_chunk_*.parquet` and `_manifest_s3_liq_s{k}.json`.
  2. Merges shard manifests atomically into `_manifest_s3_liq.json`, checks every (exchange, hour)
     in 2025-06-28..end_utc, and runs a final single-worker sweep if any single gap hour remains.
  3. Materializes 5M -> 15M/30M/1H/4H across all 407 assets (`*chunk_*.parquet`).
  4. Syncs live 24h tail & verifies 5-TF CoinGlass parity.
  5. Runs full 407-asset optimization (`exhaustive_all5_407_opt.py`) & `autopsy_losing_days_360.py`.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.dump_cryptohft_multi_tf import DEFAULT_EXCHANGES, MANIFEST_LIQ, OUT_ROOT, _load_json, _save_json

START_ISO = "2025-06-28T00:00:00Z"
NUM_SHARDS = 4
S3_WORKERS_PER_SHARD = 32
FLUSH_HOURS = 12


def compute_expected_hours(start_iso: str, end_dt: datetime) -> list[str]:
    start_dt = datetime.fromisoformat(start_iso.replace("Z", "+00:00")).astimezone(timezone.utc)
    cur = start_dt.replace(minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    end_c = end_dt.replace(minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    hours: list[str] = []
    while cur < end_c:
        hours.append(cur.strftime("%Y-%m-%d/%H"))
        cur += timedelta(hours=1)
    return hours


def merge_manifests_and_count_gaps(expected_hours: list[str]) -> int:
    master = _load_json(MANIFEST_LIQ, {"done_hours": {}, "part_idx": 0})
    done_hours: dict[str, list[str]] = master.setdefault("done_hours", {})
    merged: dict[str, set[str]] = {ex: set(done_hours.get(ex) or []) for ex in DEFAULT_EXCHANGES}
    for k in range(NUM_SHARDS):
        sp = OUT_ROOT / f"_manifest_s3_liq_s{k}.json"
        if sp.exists():
            sm = _load_json(sp, {"done_hours": {}})
            for ex in DEFAULT_EXCHANGES:
                merged[ex].update((sm.get("done_hours") or {}).get(ex) or [])
    for ex in DEFAULT_EXCHANGES:
        done_hours[ex] = sorted(merged[ex])
    master["updated_utc"] = datetime.now(timezone.utc).isoformat()
    _save_json(MANIFEST_LIQ, master)

    exp_set = set(expected_hours)
    missing_tot = 0
    per_ex = {}
    for ex in DEFAULT_EXCHANGES:
        miss = len(exp_set - merged[ex])
        per_ex[ex] = miss
        missing_tot += miss
    print(f"[MERGE_MANIFEST] expected_hrs={len(exp_set)}/ex | missing_by_ex={per_ex} | total_missing={missing_tot}", flush=True)
    return missing_tot


def main() -> None:
    import os
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    os.environ["PYTHONIOENCODING"] = "utf-8"
    end_dt = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    end_iso = end_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    expected_hours = compute_expected_hours(START_ISO, end_dt)
    print(f"=== PARALLEL {NUM_SHARDS}-SHARD S3 PIPELINE START ({START_ISO}..{end_iso}, {len(expected_hours)} hrs x {len(DEFAULT_EXCHANGES)} ex = {len(expected_hours)*len(DEFAULT_EXCHANGES)} ex-hrs) ===", flush=True)

    # First reconcile any pre-existing shard files cleanly if resuming
    merge_manifests_and_count_gaps(expected_hours)

    procs: list[tuple[int, subprocess.Popen[bytes], object]] = []
    for k in range(NUM_SHARDS):
        log_p = OUT_ROOT / f"_shard_{k}.log"
        lf = open(log_p, "ab")
        cmd = [
            sys.executable, "-u", "scripts/dump_cryptohft_multi_tf.py",
            "--start", START_ISO, "--end", end_iso,
            "--stages", "liq",
            "--s3-workers", str(S3_WORKERS_PER_SHARD),
            "--flush-hours", str(FLUSH_HOURS),
            "--shard-idx", str(k), "--num-shards", str(NUM_SHARDS),
        ]
        p = subprocess.Popen(cmd, cwd=str(REPO), stdout=lf, stderr=subprocess.STDOUT)
        procs.append((k, p, lf))
        print(f"  Spawned shard {k} PID={p.pid} -> {log_p.name}", flush=True)

    t0 = time.monotonic()
    while True:
        alive = sum(1 for _, p, _ in procs if p.poll() is None)
        if alive == 0:
            break
        time.sleep(30)
        elapsed = time.monotonic() - t0
        tails = []
        for k in range(NUM_SHARDS):
            lp = OUT_ROOT / f"_shard_{k}.log"
            try:
                lines = lp.read_text(encoding="utf-8", errors="ignore").splitlines()
                last_l = next((x.strip() for x in reversed(lines) if "[S3:" in x), "starting")
            except Exception:
                last_l = "?"
            tails.append(f"s{k}: {last_l}")
        print(f"[PARALLEL elapsed={elapsed:.0f}s alive={alive}/{NUM_SHARDS}] " + " | ".join(tails), flush=True)

    rc_bad = [k for k, p, _ in procs if p.returncode != 0]
    for _, _, lf in procs:
        try:
            lf.close()
        except Exception:
            pass
    if rc_bad:
        print(f"[WARN] Non-zero shard return codes: {rc_bad}", flush=True)

    missing = merge_manifests_and_count_gaps(expected_hours)
    if missing > 0 or rc_bad:
        print(f"[GAP_FILL] Running single-worker verification sweep for {missing} missing ex-hrs...", flush=True)
        r_gf = subprocess.run(
            [sys.executable, "-u", "scripts/dump_cryptohft_multi_tf.py", "--start", START_ISO, "--end", end_iso, "--stages", "liq", "--s3-workers", "48", "--flush-hours", "12"],
            cwd=str(REPO),
        )
        if r_gf.returncode != 0:
            print(f"[ERR] Gap fill exit={r_gf.returncode}", flush=True)
            sys.exit(r_gf.returncode)
        missing_after = merge_manifests_and_count_gaps(expected_hours)
        print(f"[GAP_FILL_AFTER] remaining_missing={missing_after}", flush=True)

    steps = [
        ("2_MATERIALIZE_ALL_407", [sys.executable, "-u", "scripts/dump_cryptohft_multi_tf.py", "--stages", "materialize"]),
        ("3_SYNC_LIVE_TAIL_24H", [sys.executable, "-u", "scripts/sync_cryptohft_live_bridge.py", "--sync-binance-tail", "--hours", "24", "--workers", "16"]),
        ("4_VERIFY_5TF_PARITY", [sys.executable, "-u", "scripts/verify_cg_5tf_parity.py", "BTC", "ETH", "SOL", "XRP", "XAU"]),
        ("5_EXHAUSTIVE_ALL5_407", [sys.executable, "-u", "research/exhaustive_all5_407_opt.py"]),
        ("6_AUTOPSY_LOSING_DAYS", [sys.executable, "-u", "research/autopsy_losing_days_360.py"]),
    ]
    for name, cmd in steps:
        now_s = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
        print(f"\n=== [{now_s}] START {name} ===", flush=True)
        res = subprocess.run(cmd, cwd=str(REPO))
        if res.returncode != 0:
            print(f"=== FAILED {name} exit={res.returncode} ===", flush=True)
            sys.exit(res.returncode)
        print(f"=== DONE {name} ===", flush=True)

    print("\n=== PARALLEL_PIPELINE_ALL_DONE ===", flush=True)


if __name__ == "__main__":
    main()

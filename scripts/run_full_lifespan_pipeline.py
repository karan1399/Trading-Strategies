"""Resumable End-to-End Full-Lifespan (2025-06-28..Now) Pipeline Runner.

Executes sequentially to avoid S3 worker contention:
  1. Full CryptoHFTData S3 5M liquidation backfill (2025-06-28..now, resumable via _manifest_s3_liq.json)
  2. Deterministic 5M -> 15M/30M/1H/4H materialization across all 407 assets
  3. Live Binance tail sync (24h) + parity check vs CoinGlass across 5M..4H
  4. Re-run 407-asset multi-class 4-strategy audit + 3-month $5K prop-firm alpha basket
"""
from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
STEPS = [
    ("1_S3_LIQ_FULL_2025_06_28", [sys.executable, "-u", "scripts/dump_cryptohft_multi_tf.py", "--start", "2025-06-28T00:00:00Z", "--stages", "liq", "--s3-workers", "48", "--flush-hours", "24"]),
    ("2_MATERIALIZE_ALL_407", [sys.executable, "-u", "scripts/dump_cryptohft_multi_tf.py", "--stages", "materialize"]),
    ("3_SYNC_LIVE_TAIL_24H", [sys.executable, "-u", "scripts/sync_cryptohft_live_bridge.py", "--sync-binance-tail", "--hours", "24", "--workers", "16"]),
    ("4_VERIFY_5TF_PARITY", [sys.executable, "-u", "scripts/verify_cg_5tf_parity.py", "BTC", "ETH", "SOL", "XRP", "XAU"]),
    ("5_ALL4_MULTICLASS_546D", [sys.executable, "-u", "research/goal_opt_all4_multiclass.py"]),
    ("6_PROP_3M_ALPHA_546D", [sys.executable, "-u", "research/sim_prop_3m_alpha_basket.py"]),
]


def main() -> None:
    for name, cmd in STEPS:
        t0 = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
        print(f"\n=== [{t0}] START {name} ===", flush=True)
        res = subprocess.run(cmd, cwd=str(REPO))
        if res.returncode != 0:
            print(f"=== FAILED {name} exit={res.returncode} ===", flush=True)
            sys.exit(res.returncode)
        t1 = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
        print(f"=== [{t1}] DONE {name} ===", flush=True)


if __name__ == "__main__":
    main()

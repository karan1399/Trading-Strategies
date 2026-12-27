#!/usr/bin/env python3
"""R6 — payout-policy + staggered-start analysis on the PUBLISHED 9-lane 'safe' curve.

Independent, self-contained daily-granularity payout machine (does not import the R3 simulator)
so that the numbers can be checked by hand against `cft_payout_summary`.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
EQ = REPO / "coinglass_live_3058" / "data" / "runtime" / "equity_curve_5k.json"
OUT = REPO / "research" / "r3_out"

START, P1, P2, SPLIT, FEE, FLOOR = 5000.0, 0.08, 0.05, 0.80, 50.0, 4500.0


def load_daily() -> tuple[list[str], np.ndarray]:
    d = json.loads(EQ.read_text(encoding="utf-8"))
    ts = [p["t"] for p in d["points"]]
    eq = np.array([p["safe"] for p in d["points"]], dtype=float)
    days = [datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d") for t in ts]
    return days, eq


def run_policy(days: list[str], eq: np.ndarray, policy: str, *, thr: float = 250.0,
               leave: float = 0.0, offset: int = 0) -> dict:
    """Daily-granularity CFT account emulation.

    equity is the intrinsic (payout-free) path; the account path is reconstructed here.
    Payouts fire on the first trading day of a new month (monthly), every 14 calendar days
    (biweekly), whenever account equity >= START+thr (threshold), or the same condition
    withdrawing only the excess above START*(1+leave) (partial).
    """
    days, eq = days[offset:], eq[offset:]
    base = float(eq[0])
    acct = START
    peak = START
    cash = 0.0
    payouts, resets = 0, 0
    phase = "P1"
    p1d = p2d = None
    paid: dict[str, float] = {}
    last_pay_i = -99
    min_acct = START
    log = []
    prev_month = days[0][:7]
    for i, (d, e) in enumerate(zip(days, eq)):
        # mark-to-market the account with the intrinsic daily return
        r = 0.0 if i == 0 else (e / eq[i - 1] - 1.0)
        acct *= (1.0 + r)
        acct = max(acct, 1.0)
        peak = max(peak, acct)
        min_acct = min(min_acct, acct)
        if phase == "P1" and acct >= START * (1 + P1):
            phase, p1d = "P2", d
        elif phase == "P2" and acct >= START * (1 + P2):
            phase, p2d = "FUNDED", d
        month = d[:7]
        fire = False
        if policy == "monthly":
            fire = month != prev_month
        elif policy == "biweekly":
            fire = month != prev_month or d[8:10] in ("01", "16")
        elif policy in ("threshold", "partial"):
            fire = acct >= START + thr
        if fire and acct > START:
            if policy == "partial":
                target = START * (1 + leave)
                if acct <= target:
                    fire = False
            if fire:
                gross = (acct - (START * (1 + leave) if policy == "partial" else START)) if policy == "partial" \
                    else (acct - START)
                net = max(0.0, gross * SPLIT - FEE)
                if net > 0:
                    cash += net
                    payouts += 1
                    paid[month] = paid.get(month, 0.0) + net
                    acct = acct - gross          # full withdrawal -> back to 5,000 (+buffer if partial)
                    peak = acct
                    last_pay_i = i
                    log.append((d, round(net, 2), round(acct, 2)))
        prev_month = month
        if acct < FLOOR:
            resets += 0  # floor breach is reported separately (account would be terminated)
    months = sorted({d[:7] for d in days})
    zeros, cur, streak = 0, 0, 0
    for m in months:
        if paid.get(m, 0.0) == 0.0:
            zeros += 1
            cur += 1
            streak = max(streak, cur)
        else:
            cur = 0
    return {"policy": policy, "offset": offset, "p1": p1d, "p2": p2d, "phase_end": phase,
            "payouts": payouts, "cash": round(cash, 2), "net_cash": round(cash + (acct - START) * 0.8, 2),
            "final_acct": round(acct, 2), "min_acct": round(min_acct, 2),
            "floor_buf": round(min_acct - FLOOR, 2), "fail": bool(min_acct < FLOOR),
            "zero_months": zeros, "zero_streak": streak, "months_paid": len(paid),
            "paid": {k: round(v, 2) for k, v in sorted(paid.items())}, "log": log[-6:],
            "pay_days": [x[0] for x in log]}


def main() -> None:
    days, eq = load_daily()
    print(f"[eq] {len(days)} days {days[0]} .. {days[-1]}  end={eq[-1]:.2f}")
    pub = json.loads(EQ.read_text(encoding="utf-8"))
    print("[published cft safe]", json.dumps(pub["cft_payout_summary"]["safe"]))
    print("[published metrics ]", json.dumps(pub["metrics"]["safe"]))

    rows = [run_policy(days, eq, p, **kw) for p, kw in
            [("monthly", {}), ("biweekly", {}), ("threshold", dict(thr=250)), ("threshold", dict(thr=400)),
             ("partial", dict(thr=250, leave=0.02)), ("threshold", dict(thr=150))]]
    df = pd.DataFrame(rows)
    print("\n=== PUBLISHED-CURVE PAYOUT POLICIES ===")
    print(df[["policy", "p1", "p2", "payouts", "net_cash", "months_paid", "zero_months", "zero_streak",
              "min_acct", "floor_buf", "fail"]].to_string(index=False))
    for r in rows:
        print(" ", r["policy"], r["paid"])

    # ── staggered starts: 3 accounts, mandate offsets 0/15/30 trading days ──
    print("\n=== STAGGERED ACCOUNTS (monthly payouts, offsets 0/15/30 days) ===")
    stag = [run_policy(days, eq, "monthly", offset=o) for o in (0, 15, 30, 45)]
    for r in stag:
        print(f"  offset={r['offset']:3d} p1={r['p1']} p2={r['p2']} payouts={r['payouts']:2d} "
              f"net={r['net_cash']:8.2f} min={r['min_acct']:8.2f} fail={r['fail']}")
    # portfolio-level: fraction of calendar days on which at least one account paid
    day_set = {}
    for o in (0, 15, 30):
        r = run_policy(days, eq, "biweekly", offset=o)
        for dd in r["pay_days"]:
            day_set[dd] = day_set.get(dd, 0.0) + 1.0
    paydays = len(day_set)
    print(f"  biweekly 3-account union: {paydays} distinct payout days / {len(days)} days "
          f"= {100*paydays/len(days):.0f}% of days with a payout")
    print(f"  total staggered net cash = {sum(r['net_cash'] for r in stag[:3]):.2f}")

    (OUT / "r6_public_policy.json").write_text(
        json.dumps({"policies": rows, "staggered": stag}, default=str), encoding="utf-8")
    print("\nSAVED", OUT / "r6_public_policy.json")


if __name__ == "__main__":
    main()

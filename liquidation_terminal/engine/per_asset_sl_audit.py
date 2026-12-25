"""Per-asset Stop-Loss forensic analyzer and Empirical Bayes guardrail engine.

Reads closed trades from SQLite (strictly causal: never peaks beyond existing
closed rows) to derive individual per-symbol SL failure modes and shrinkage-
regularized guards:
  - QUARANTINE: persistent negative-EV bleeders (e.g. XAU, AMZN, PAXG, NEAR, ZEC)
  - CD12H:      12h cooldown after an SL for whipsaw-prone assets (not trending FX)
  - MAXZ_3.5:   climax liquidation Z >= 3.5 exhaustions (e.g. ETH, BTC, HK50)
  - NO_LONG / NO_SHORT: directional side vetoes when one side consistently fails
  - RISK_0.5x:  soft sizing throttle for lukewarm / negative-expectancy assets
"""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any

Z2_SQZ_SETUP = "30M_DUAL_Z2_SQZ"


def _canon_sym(sym: str) -> str:
    clean = str(sym or "").upper().strip()
    if clean.endswith("USDT") and len(clean) > 4:
        return clean[:-4]
    return clean


def _compute_cohort_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    rs = [float(r["realized_r"]) for r in rows if r.get("realized_r") is not None]
    n = len(rs)
    if n == 0:
        return {
            "n": 0, "wins": 0, "losses": 0, "wr_pct": 0.0, "pf": 0.0,
            "sum_r": 0.0, "mean_r": 0.0, "shrunk_mean_r": 0.0,
        }
    wins = sum(1 for x in rs if x > 0.0)
    losses = sum(1 for x in rs if x < 0.0)
    gp = sum(x for x in rs if x > 0.0)
    gl = abs(sum(x for x in rs if x < 0.0))
    pf = gp / gl if gl > 1e-12 else (99.0 if gp > 0.0 else 0.0)
    sum_r = sum(rs)
    return {
        "n": n,
        "wins": wins,
        "losses": losses,
        "wr_pct": round(100.0 * wins / n, 1),
        "pf": round(min(99.0, pf), 2),
        "sum_r": round(sum_r, 2),
        "mean_r": round(sum_r / n, 3),
        "shrunk_mean_r": round(sum_r / (n + 10.0), 3),
    }


def _reentry_12h_stats(rows: list[dict[str, Any]]) -> tuple[int, int, float]:
    """Evaluate trades opened < 12h after the preceding same-symbol SL close."""
    ordered = sorted(rows, key=lambda x: int(x.get("opened_ts") or 0))
    re12: list[float] = []
    last_sl_close: int | None = None
    for r in ordered:
        ots = int(r.get("opened_ts") or 0)
        if last_sl_close is not None and ots > 0 and (ots - last_sl_close) < 12 * 3600:
            if r.get("realized_r") is not None:
                re12.append(float(r["realized_r"]))
        rr = r.get("realized_r")
        cts = int(r.get("closed_ts") or 0)
        if rr is not None and float(rr) < 0.0 and cts > 0:
            last_sl_close = cts
    w = sum(1 for x in re12 if x > 0.0)
    return len(re12), w, round(sum(re12), 2)


def _classify_dominant_leak(
    *,
    quarantine: bool,
    losses: int,
    mfe_rev: int,
    re12_n: int,
    re12_sum: float,
    z35_n: int,
    z35_sum: float,
    blocked_sides: list[str],
    neg_fr_n: int,
    neg_fr_sum: float,
    live_n: int,
    live_pnl: float,
    risk_scale: float,
) -> str:
    if quarantine:
        return "PERSISTENT_BLEEDER"
    if re12_n >= 2 and re12_sum <= -2.0:
        return "12H_SL_WHIPSAW"
    if z35_n >= 2 and z35_sum <= -2.0:
        return "CLIMAX_Z_SPIKE"
    if losses > 0 and mfe_rev >= max(2, int(losses * 0.35)):
        return "MFE_REVERSAL_GIVEBACK"
    if blocked_sides:
        return "DIRECTIONAL_SKEW"
    if neg_fr_n >= 3 and neg_fr_sum <= -2.5:
        return "COUNTER_FUNDING"
    if live_n > 0 and live_pnl <= -20.0:
        return "LIVE_SLIPPAGE"
    if risk_scale < 1.0:
        return "BORDERLINE_EV"
    return "HEALTHY"


def compute_asset_sl_profile(
    sym: str,
    rows: list[dict[str, Any]],
    *,
    asset_class: str = "",
) -> dict[str, Any]:
    """Compute shrunk per-asset SL forensic metrics and actionable guardrails."""
    clean = _canon_sym(sym)
    closed = [
        r for r in rows
        if r.get("closed_ts") is not None
        and str(r.get("exit_reason") or "") != "CLUSTER_CAPPED"
        and str(r.get("status") or "") != "DRY_OPEN"
        and r.get("realized_r") is not None
    ]
    sqz_rows = [r for r in closed if str(r.get("setup_type") or "") == Z2_SQZ_SETUP]
    active_rows = [r for r in closed if str(r.get("status") or "") in ("DRY_CLOSED", "CLOSED")]
    live_rows = [r for r in closed if str(r.get("mode") or "") == "LIVE"]

    # Derive guardrails from SQZ + recent active closes (fallback to all closed if sparse)
    eval_rows = sqz_rows if len(sqz_rows) >= 5 else closed
    full_m = _compute_cohort_metrics(closed)
    sqz_m = _compute_cohort_metrics(sqz_rows)
    active_m = _compute_cohort_metrics(active_rows)

    re12_n, re12_w, re12_sum = _reentry_12h_stats(eval_rows)
    re12_shrunk = re12_sum / (re12_n + 4.0) if re12_n > 0 else 0.0

    z35 = [float(r["realized_r"]) for r in eval_rows if r.get("z_score") is not None and float(r["z_score"]) >= 3.5]
    z_lo = [float(r["realized_r"]) for r in eval_rows if r.get("z_score") is None or float(r["z_score"]) < 3.5]
    z35_w = sum(1 for x in z35 if x > 0.0)
    z35_sum = round(sum(z35), 2)
    z35_shrunk = z35_sum / (len(z35) + 3.0) if z35 else 0.0
    z_lo_mean = (sum(z_lo) / len(z_lo)) if z_lo else 0.0

    # Also catch active-regime Z >= 3.5 failure (e.g. ETH 0/5 -5.0R in DRY_CLOSED)
    act_z35 = [float(r["realized_r"]) for r in active_rows if r.get("z_score") is not None and float(r["z_score"]) >= 3.5]
    act_z35_bad = len(act_z35) >= 3 and sum(1 for x in act_z35 if x > 0.0) == 0 and sum(act_z35) <= -3.0

    mfe_rev = sum(
        1 for r in eval_rows
        if float(r["realized_r"]) < 0.0 and float(r.get("max_r") or 0.0) >= 1.25
    )

    long_rs = [float(r["realized_r"]) for r in eval_rows if str(r.get("side") or "").lower() == "long"]
    short_rs = [float(r["realized_r"]) for r in eval_rows if str(r.get("side") or "").lower() == "short"]

    neg_fr = [
        float(r["realized_r"]) for r in eval_rows
        if r.get("fr_bps") is not None and float(r["fr_bps"]) < 0.0
    ]

    live_pnl = round(sum(float(r.get("realized_pnl_usd") or 0.0) for r in live_rows), 2)
    live_sum_r = round(sum(float(r["realized_r"]) for r in live_rows), 2)

    # Evidence-gated guardrails (shrinkage prevents firing on small samples n=1..4)
    eval_m = _compute_cohort_metrics(eval_rows)
    quarantine_hist = (
        eval_m["n"] >= 10
        and eval_m["shrunk_mean_r"] <= -0.22
        and eval_m["wr_pct"] < 22.0
    )
    quarantine_active = (
        active_m["n"] >= 8
        and active_m["wr_pct"] == 0.0
        and active_m["sum_r"] <= -8.0
    )
    quarantine_full = (
        full_m["n"] >= 20
        and full_m["shrunk_mean_r"] <= -0.35
        and full_m["wr_pct"] < 15.0
        and (eval_m["n"] == 0 or eval_m["sum_r"] < 0.0)
    )
    quarantine = bool(quarantine_hist or quarantine_active or quarantine_full)

    cooldown_hours = 12 if (not quarantine and re12_n >= 2 and re12_shrunk <= -0.18) else 0
    max_z = 3.5 if (
        not quarantine
        and ((len(z35) >= 2 and z35_shrunk <= -0.25 and z_lo_mean > -0.10) or act_z35_bad)
    ) else None

    blocked_sides: list[str] = []
    if not quarantine:
        for side_lbl, srs in (("long", long_rs), ("short", short_rs)):
            if len(srs) >= 4 and sum(srs) <= -3.0:
                s_wr = sum(1 for x in srs if x > 0.0) / len(srs)
                if s_wr <= 0.15:
                    blocked_sides.append(side_lbl)

    risk_scale = 1.0
    if quarantine:
        risk_scale = 0.0
    elif (eval_m["n"] >= 6 and eval_m["shrunk_mean_r"] < -0.05) or (
        active_m["n"] >= 6 and active_m["sum_r"] <= -3.0
    ):
        risk_scale = 0.5

    rules: list[str] = []
    if quarantine:
        rules.append("QUARANTINE")
    else:
        if cooldown_hours > 0:
            rules.append(f"CD{cooldown_hours}H")
        if max_z is not None:
            rules.append(f"MAXZ_{max_z:.1f}")
        for bside in blocked_sides:
            rules.append(f"NO_{bside.upper()}")
        if risk_scale < 1.0:
            rules.append(f"RISK_{risk_scale:.1f}X")
    if not rules:
        rules.append("PASS")

    dominant_leak = _classify_dominant_leak(
        quarantine=quarantine,
        losses=eval_m["losses"],
        mfe_rev=mfe_rev,
        re12_n=re12_n,
        re12_sum=re12_sum,
        z35_n=len(z35),
        z35_sum=z35_sum,
        blocked_sides=blocked_sides,
        neg_fr_n=len(neg_fr),
        neg_fr_sum=round(sum(neg_fr), 2),
        live_n=len(live_rows),
        live_pnl=live_pnl,
        risk_scale=risk_scale,
    )

    return {
        "sym": clean,
        "asset_class": asset_class,
        "n": full_m["n"],
        "wins": full_m["wins"],
        "losses": full_m["losses"],
        "wr_pct": full_m["wr_pct"],
        "pf": full_m["pf"],
        "sum_r": full_m["sum_r"],
        "mean_r": full_m["mean_r"],
        "shrunk_mean_r": full_m["shrunk_mean_r"],
        "sqz_n": sqz_m["n"],
        "sqz_sum_r": sqz_m["sum_r"],
        "active_n": active_m["n"],
        "active_wins": active_m["wins"],
        "active_losses": active_m["losses"],
        "active_wr_pct": active_m["wr_pct"],
        "active_sum_r": active_m["sum_r"],
        "re12_n": re12_n,
        "re12_wins": re12_w,
        "re12_sum_r": re12_sum,
        "z35_n": len(z35),
        "z35_wins": z35_w,
        "z35_sum_r": z35_sum,
        "mfe_125_rev_n": mfe_rev,
        "long_n": len(long_rs),
        "long_sum_r": round(sum(long_rs), 2),
        "short_n": len(short_rs),
        "short_sum_r": round(sum(short_rs), 2),
        "neg_fr_n": len(neg_fr),
        "neg_fr_sum_r": round(sum(neg_fr), 2),
        "live_n": len(live_rows),
        "live_sum_r": live_sum_r,
        "live_pnl_usd": live_pnl,
        "quarantine": quarantine,
        "cooldown_hours": cooldown_hours,
        "max_z": max_z,
        "blocked_sides": blocked_sides,
        "risk_scale": risk_scale,
        "rules": rules,
        "dominant_leak": dominant_leak,
        "status": "QUARANTINED" if quarantine else ("THROTTLED" if risk_scale < 1.0 or cooldown_hours > 0 or max_z is not None or blocked_sides else "HEALTHY"),
    }


def audit_all_assets(
    conn: sqlite3.Connection,
    *,
    class_resolver: Any = None,
) -> dict[str, Any]:
    """Compute per-asset SL audit across every closed symbol in `trades`."""
    cur = conn.cursor()
    cur.execute(
        """
        SELECT sym, mode, status, setup_type, side, opened_ts, closed_ts, exit_reason,
               realized_r, realized_pnl_usd, max_r, mae_r, z_score, fr_bps
        FROM trades
        WHERE closed_ts IS NOT NULL
          AND exit_reason != 'CLUSTER_CAPPED'
          AND status != 'DRY_OPEN'
          AND realized_r IS NOT NULL
        ORDER BY opened_ts ASC
        """
    )
    cols = [d[0] for d in cur.description]
    by_sym: dict[str, list[dict[str, Any]]] = {}
    for row in cur.fetchall():
        item = dict(zip(cols, row))
        s_clean = _canon_sym(item.get("sym") or "")
        if not s_clean:
            continue
        item["sym"] = s_clean
        by_sym.setdefault(s_clean, []).append(item)

    profiles: dict[str, dict[str, Any]] = {}
    for s_clean, grp in by_sym.items():
        cls_name = class_resolver(s_clean) if callable(class_resolver) else ""
        profiles[s_clean] = compute_asset_sl_profile(s_clean, grp, asset_class=cls_name)

    ordered = sorted(profiles.values(), key=lambda p: (p["active_sum_r"], p["sum_r"], p["sym"]))
    quarantined = [p["sym"] for p in ordered if p["quarantine"]]
    cd12 = [p["sym"] for p in ordered if p["cooldown_hours"] > 0]
    maxz = [p["sym"] for p in ordered if p["max_z"] is not None]
    side_blk = [p["sym"] for p in ordered if p["blocked_sides"]]
    throttled = [p["sym"] for p in ordered if 0.0 < float(p["risk_scale"]) < 1.0]

    return {
        "ok": True,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "total_assets": len(ordered),
            "quarantined_count": len(quarantined),
            "cooldown_12h_count": len(cd12),
            "max_z_capped_count": len(maxz),
            "side_blocked_count": len(side_blk),
            "throttled_count": len(throttled),
            "quarantined_syms": quarantined,
            "cooldown_12h_syms": cd12,
            "max_z_capped_syms": maxz,
            "side_blocked_syms": side_blk,
        },
        "profiles": profiles,
        "assets": ordered,
    }


class PerAssetSlGuard:
    """Cached, thread-safe per-asset SL guardrail evaluator backed by LiveTradeStore."""

    def __init__(
        self,
        store: Any,
        *,
        ttl_sec: float = 300.0,
        class_resolver: Any = None,
    ) -> None:
        self.store = store
        self.ttl_sec = max(5.0, float(ttl_sec))
        self.class_resolver = class_resolver
        self._lock = threading.Lock()
        self._last_mono = -1.0
        self._cached: dict[str, Any] = {
            "ok": True,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "summary": {
                "total_assets": 0, "quarantined_count": 0, "cooldown_12h_count": 0,
                "max_z_capped_count": 0, "side_blocked_count": 0, "throttled_count": 0,
                "quarantined_syms": [], "cooldown_12h_syms": [], "max_z_capped_syms": [], "side_blocked_syms": [],
            },
            "profiles": {},
            "assets": [],
        }

    def refresh(self, force: bool = False) -> dict[str, Any]:
        now_m = time.monotonic()
        with self._lock:
            if not force and self._last_mono >= 0.0 and (now_m - self._last_mono) < self.ttl_sec:
                return self._cached
        conn = getattr(self.store, "_conn", None)
        s_lock = getattr(self.store, "_lock", None)
        if conn is None:
            return self._cached
        if s_lock is not None:
            with s_lock:
                res = audit_all_assets(conn, class_resolver=self.class_resolver)
        else:
            res = audit_all_assets(conn, class_resolver=self.class_resolver)
        with self._lock:
            self._cached = res
            self._last_mono = time.monotonic()
        return res

    def profile_for(self, sym: str) -> dict[str, Any] | None:
        data = self.refresh(force=False)
        return (data.get("profiles") or {}).get(_canon_sym(sym))

    def evaluate_signal(
        self,
        sym: str,
        side: str,
        z_score: float | None,
        now_ts: int,
        recent_sl_ts: int | None = None,
    ) -> tuple[bool, str, float, dict[str, Any] | None]:
        """Validate a signal against its asset-specific SL failure rules."""
        prof = self.profile_for(sym)
        if not prof:
            return True, "PASS_NEW_ASSET", 1.0, None
        sd = str(side or "").lower().strip()
        if prof.get("quarantine"):
            return (
                False,
                f"ASSET_QUARANTINE(wr={prof['wr_pct']}%,sumR={prof['sum_r']:+.1f}R)",
                0.0,
                prof,
            )
        if sd in (prof.get("blocked_sides") or []):
            return (
                False,
                f"ASSET_SIDE_BLOCK({sd})",
                0.0,
                prof,
            )
        max_z = prof.get("max_z")
        if max_z is not None and z_score is not None:
            try:
                zv = float(z_score)
                if zv >= float(max_z):
                    return (
                        False,
                        f"ASSET_CLIMAX_Z(z={zv:.2f}>={float(max_z):.1f})",
                        0.0,
                        prof,
                    )
            except (TypeError, ValueError):
                pass
        cd_h = int(prof.get("cooldown_hours") or 0)
        if cd_h > 0 and recent_sl_ts is not None and int(recent_sl_ts) > 0:
            elapsed = int(now_ts) - int(recent_sl_ts)
            if 0 <= elapsed < cd_h * 3600:
                rem_m = max(1, (cd_h * 3600 - elapsed + 59) // 60)
                return (
                    False,
                    f"ASSET_SL_COOLDOWN({cd_h}h,{rem_m}m_left)",
                    0.0,
                    prof,
                )
        return True, "OK", float(prof.get("risk_scale") or 1.0), prof

    def get_report(self) -> dict[str, Any]:
        data = self.refresh(force=False)
        return {
            "ok": True,
            "updated_at": data.get("updated_at"),
            "summary": data.get("summary") or {},
            "assets": data.get("assets") or [],
        }

#!/usr/bin/env python3
"""Pure, deterministic 3-Horizon Hybrid Narrative Engine v2 (`s_slow`, `s_event`, `s_fast`).

Zero I/O inside scoring functions so historical replay and live inference stay identical:
  - Layer 1 (Slow Macro & Flows, half-life 72h, TTL 8h): rolling-Z ETF/CB/inflow/rates/metals.
  - Layer 2 (Event & Breaking Shock, half-life 6h, TTL 2h): FF actual-vs-forecast surprises +
    verified X-wire shock score + Tier-1 release `±20m` `event_blackout` guard.
  - Layer 3 (Fast Real-Time Flow, half-life 2h, TTL 15m): perp/spot CVD divergence + OI quadrant +
    funding Z-score + normalized fast trend slope (`30M EMA89 - EMA233 / ATR`).

All price/flow inputs use rolling z-scores or bounded tanh transforms — zero hardcoded dollar levels.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from liquidation_terminal.file_lock import exclusive_file_lock

NARRATIVE_V2_VERSION = "v2"
VALID_POLICIES = frozenset(("shadow", "tilt", "veto"))
DEFAULT_POLICY = "shadow"

HALF_LIFE_SEC = {"slow": 72.0 * 3600.0, "event": 6.0 * 3600.0, "fast": 2.0 * 3600.0}
LAYER_TTL_SEC = {"slow": 8.0 * 3600.0, "event": 2.0 * 3600.0, "fast": 15.0 * 60.0}
BASE_WEIGHTS = {"slow": 0.35, "event": 0.25, "fast": 0.40}
EVENT_BLACKOUT_WINDOW_SEC = 20 * 60
TIER1_EVENT_KEYWORDS = ("fomc", "federal funds", "cpi", "nfp", "non-farm", "boj", "ecb", "snb", "boe", "pce")

REPO_ROOT = Path(__file__).resolve().parents[2]
NARRATIVE_HISTORY_PATH = REPO_ROOT / "data" / "narrative_history.jsonl"


def _finite(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def rolling_zscore_last(values: Sequence[float], *, min_samples: int = 12, clip_z: float = 3.5) -> float | None:
    """Strictly causal z-score of the last observation against prior history only."""
    clean = [float(v) for v in values if (f := _finite(v)) is not None and math.isfinite(f)]
    if len(clean) < min_samples + 1:
        return None
    hist = np.asarray(clean[:-1], dtype=np.float64)
    cur = clean[-1]
    sd = float(np.std(hist))
    if sd <= 1e-12:
        return 0.0
    z = (cur - float(np.mean(hist))) / sd
    return float(np.clip(z, -clip_z, clip_z))


def _norm_score(val: float | None, scale: float = 1.5) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return float(math.tanh(val / max(scale, 1e-6)))


def decay_weight(age_sec: float | None, half_life_sec: float) -> float:
    if age_sec is None or not math.isfinite(age_sec) or age_sec < -300.0:
        return 0.0
    eff_age = max(0.0, float(age_sec))
    return float(math.pow(0.5, eff_age / max(half_life_sec, 1.0)))


def _layer_fuse(components: Sequence[tuple[float, float | None]]) -> tuple[float | None, float, float]:
    """Fuse `(weight, bounded_score[-1,1])` pairs -> `(score, bull_mass, bear_mass)`."""
    w_sum = 0.0
    val_sum = 0.0
    bull = 0.0
    bear = 0.0
    for w, s in components:
        if s is None or not math.isfinite(s) or w <= 0.0:
            continue
        sc = max(-1.0, min(1.0, float(s)))
        w_sum += w
        val_sum += w * sc
        if sc >= 0.0:
            bull += w * sc
        else:
            bear += w * abs(sc)
    if w_sum <= 1e-12:
        return None, 0.0, 0.0
    return float(max(-1.0, min(1.0, val_sum / w_sum))), bull, bear


def check_event_blackout(
    upcoming_events: Sequence[Mapping[str, Any]] | None,
    now_ts: float,
    *,
    asset_ccys: frozenset[str] | None = None,
    window_sec: int = EVENT_BLACKOUT_WINDOW_SEC,
) -> tuple[bool, str]:
    """True if any Tier-1/high-impact release falls within `±window_sec` of `now_ts`."""
    if not upcoming_events:
        return False, ""
    for ev in upcoming_events:
        ts = _finite(ev.get("dateline") or ev.get("ts"))
        if ts is None or ts <= 0.0:
            continue
        if abs(ts - now_ts) > float(window_sec):
            continue
        impact = str(ev.get("impact") or "").lower()
        name = str(ev.get("name") or "")
        ccy = str(ev.get("ccy") or ev.get("currency") or "").upper()
        is_tier1 = impact == "high" or any(k in name.lower() for k in TIER1_EVENT_KEYWORDS)
        if not is_tier1:
            continue
        if asset_ccys is not None and ccy and ccy not in asset_ccys and ccy != "USD":
            continue
        mins = int(round((ts - now_ts) / 60.0))
        return True, f"{ccy} {name} ({mins:+d}m)"
    return False, ""


def compute_asset_narrative_v2(
    sym: str,
    *,
    asset_class: str = "CRYPTO",
    now_ts: float | None = None,
    slow_inputs: Mapping[str, Any] | None = None,
    slow_age_sec: float | None = None,
    event_inputs: Mapping[str, Any] | None = None,
    event_age_sec: float | None = None,
    fast_inputs: Mapping[str, Any] | None = None,
    fast_age_sec: float | None = None,
    ema233_dir: str | None = None,
    upcoming_events: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute scale-free 3-horizon narrative score (`[-1, +1]`), conflict, confidence & flags."""
    now = datetime.now(timezone.utc).timestamp() if now_ts is None else float(now_ts)
    ac = str(asset_class or "CRYPTO").upper()
    si = slow_inputs or {}
    ei = event_inputs or {}
    fi = fast_inputs or {}

    # --- Layer 1: Slow Macro & Flows (rolling-Z inputs only, zero hardcoded price levels) ---
    if ac in ("METALS", "COMMODITY"):
        slow_comps = [
            (0.35, _norm_score(-(_finite(si.get("dxy_z")) or 0.0) if si.get("dxy_z") is not None else None)),
            (0.30, _norm_score(-(_finite(si.get("us10y_z")) or 0.0) if si.get("us10y_z") is not None else None)),
            (0.20, _norm_score(_finite(si.get("etf_flow_z")))),
            (0.15, _norm_score(_finite(si.get("vix_z")))),
        ]
    elif ac == "FX":
        slow_comps = [
            (0.55, _norm_score(_finite(si.get("rate_diff_z")))),
            (0.25, _norm_score(_finite(si.get("macro_impulse_z")))),
            (0.20, _norm_score(_finite(si.get("positioning_z")))),
        ]
    else:  # CRYPTO
        slow_comps = [
            (0.40, _norm_score(_finite(si.get("etf_5d_aum_z")))),
            (0.25, _norm_score(_finite(si.get("cb_prem_3d_z")))),
            (0.20, _norm_score(_finite(si.get("inflow_net_z")))),
            (0.15, _norm_score(_finite(si.get("macro_liquidity_z")))),
        ]
    s_slow_raw, b_slow, br_slow = _layer_fuse(slow_comps)
    slow_fresh = s_slow_raw is not None and (slow_age_sec is None or slow_age_sec <= LAYER_TTL_SEC["slow"])
    slow_dec = decay_weight(0.0 if slow_age_sec is None else slow_age_sec, HALF_LIFE_SEC["slow"]) if s_slow_raw is not None else 0.0
    s_slow = (s_slow_raw * slow_dec) if (s_slow_raw is not None and slow_fresh) else None

    # --- Layer 2: Event / Breaking Shock ---
    ev_comps = [
        (0.55, _norm_score(_finite(ei.get("ff_surprise_z")))),
        (0.45, _norm_score(_finite(ei.get("x_wire_score")), scale=1.0)),
    ]
    s_event_raw, b_ev, br_ev = _layer_fuse(ev_comps)
    ev_fresh = s_event_raw is not None and (event_age_sec is None or event_age_sec <= LAYER_TTL_SEC["event"])
    ev_dec = decay_weight(0.0 if event_age_sec is None else event_age_sec, HALF_LIFE_SEC["event"]) if s_event_raw is not None else 0.0
    s_event = (s_event_raw * ev_dec) if (s_event_raw is not None and ev_fresh) else None

    # --- Layer 3: Fast Real-Time Derivatives & Structure ---
    fast_comps = [
        (0.35, _norm_score(_finite(fi.get("cvd_div_z")))),
        (0.30, _norm_score(_finite(fi.get("oi_quadrant")), scale=1.0)),
        (0.20, _norm_score(_finite(fi.get("funding_z")))),
        (0.15, _norm_score(_finite(fi.get("fast_slope_atr")), scale=2.0)),
    ]
    s_fast_raw, b_fast, br_fast = _layer_fuse(fast_comps)
    fast_fresh = s_fast_raw is not None and (fast_age_sec is None or fast_age_sec <= LAYER_TTL_SEC["fast"])
    fast_dec = decay_weight(0.0 if fast_age_sec is None else fast_age_sec, HALF_LIFE_SEC["fast"]) if s_fast_raw is not None else 0.0
    s_fast = (s_fast_raw * fast_dec) if (s_fast_raw is not None and fast_fresh) else None

    layer_health = {
        "slow": "OK" if s_slow is not None else ("STALE" if s_slow_raw is not None else "N/A"),
        "event": "OK" if s_event is not None else ("STALE" if s_event_raw is not None else "N/A"),
        "fast": "OK" if s_fast is not None else ("STALE" if s_fast_raw is not None else "N/A"),
    }

    active_layers = [(k, v, b, br) for k, v, b, br in (
        ("slow", s_slow, b_slow * slow_dec, br_slow * slow_dec),
        ("event", s_event, b_ev * ev_dec, br_ev * ev_dec),
        ("fast", s_fast, b_fast * fast_dec, br_fast * fast_dec),
    ) if v is not None]

    w_avail = sum(BASE_WEIGHTS[k] for k, _, _, _ in active_layers)
    if w_avail <= 1e-12:
        score = 0.0
        conflict = 1.0
        confidence = 0.0
    else:
        score = float(sum(BASE_WEIGHTS[k] * v for k, v, _, _ in active_layers) / w_avail)
        bull_mass = sum(BASE_WEIGHTS[k] * b for k, _, b, _ in active_layers)
        bear_mass = sum(BASE_WEIGHTS[k] * br for k, _, _, br in active_layers)
        hi_m = max(bull_mass, bear_mass)
        conflict = float(min(bull_mass, bear_mass) / hi_m) if hi_m > 1e-12 else 0.0
        # Confidence reflects active layer weight coverage * (1 - conflict)
        confidence = float(max(0.0, min(1.0, w_avail * (1.0 - 0.5 * conflict))))

    if score >= 0.30 and conflict < 0.55:
        narrative = "LONG"
    elif score <= -0.30 and conflict < 0.55:
        narrative = "SHORT"
    else:
        narrative = "MIXED"

    # FLASH_REVERSAL: fast+event shock opposes lagging 4H EMA233 strongly
    shock_vals = [v for v in (s_fast, s_event) if v is not None]
    shock_sum = float(sum(shock_vals))
    e_dir = str(ema233_dir or "").upper().strip()
    flash_rev = bool(
        (e_dir == "LONG" and shock_sum <= -0.70)
        or (e_dir == "SHORT" and shock_sum >= 0.70)
    )

    ev_blackout, ev_reason = check_event_blackout(upcoming_events, now)
    return {
        "sym": str(sym).upper().strip(),
        "narrative_version": NARRATIVE_V2_VERSION,
        "evaluated_utc": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        "evaluated_ts": round(now, 3),
        "narrative": narrative,
        "score": round(score, 4),
        "confidence": round(confidence, 4),
        "conflict": round(conflict, 4),
        "s_slow": round(s_slow, 4) if s_slow is not None else None,
        "s_event": round(s_event, 4) if s_event is not None else None,
        "s_fast": round(s_fast, 4) if s_fast is not None else None,
        "layer_health": layer_health,
        "flash_reversal": flash_rev,
        "event_blackout": ev_blackout,
        "event_blackout_reason": ev_reason,
    }


def apply_narrative_policy(
    base_sides: tuple[str, ...],
    entry_v2: Mapping[str, Any],
    *,
    policy: str = DEFAULT_POLICY,
) -> tuple[tuple[str, ...], float, str]:
    """Apply `shadow | tilt | veto` cleanly without silently erasing narrative state."""
    pol = str(policy or DEFAULT_POLICY).lower().strip()
    if pol not in VALID_POLICIES:
        pol = DEFAULT_POLICY
    if entry_v2.get("event_blackout"):
        return (), 0.0, f"EVENT_BLACKOUT:{entry_v2.get('event_blackout_reason', '')}"
    if pol == "shadow":
        return base_sides, 1.0, "SHADOW"
    sc = _finite(entry_v2.get("score"))
    nav = str(entry_v2.get("narrative") or "MIXED").upper()
    if pol == "tilt":
        if sc is None:
            return base_sides, 1.0, "TILT_NO_SCORE"
        # Mild bounded sizing tilt aligned with SHORT/LONG bias
        mult = 1.0
        if "short" in base_sides and "long" not in base_sides:
            mult = 1.25 if sc <= -0.40 else (0.60 if sc >= 0.40 else 1.0)
        elif "long" in base_sides and "short" not in base_sides:
            mult = 1.25 if sc >= 0.40 else (0.60 if sc <= -0.40 else 1.0)
        return base_sides, mult, f"TILT({mult:.2f}x)"
    # veto
    if sc is not None and sc >= 0.55:
        allowed = tuple(s for s in base_sides if s != "short")
        return allowed, 1.0, "VETO_SHORT_STRONG_LONG"
    if sc is not None and sc <= -0.55:
        allowed = tuple(s for s in base_sides if s != "long")
        return allowed, 1.0, "VETO_LONG_STRONG_SHORT"
    if nav == "MIXED":
        return (), 0.0, "VETO_MIXED"
    return base_sides, 1.0, "VETO_PASS"


def append_narrative_history(
    records: Sequence[Mapping[str, Any]],
    path: Path = NARRATIVE_HISTORY_PATH,
) -> int:
    """Append timestamped PIT narrative evaluations to JSONL under exclusive lock."""
    if not records:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(dict(r), separators=(",", ":"), ensure_ascii=False) + "\n" for r in records]
    with exclusive_file_lock(path.with_name(f".{path.name}.lock")):
        with path.open("a", encoding="utf-8") as fh:
            fh.writelines(lines)
    return len(lines)

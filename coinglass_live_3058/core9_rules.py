"""Pure, zero-IO, zero-clock prop-firm admission & risk rules shared by live :3058 and canonical MTM simulator.

Single source of truth so live execution (`store.py`) and event-driven replay (`research/canonical_mtm_simulator.py`)
cannot drift in breach latches, baseline math, headroom clamping, BE slot recycling, or concurrency limits.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# Canonical Core-9 lane priority order (lower index = admitted first on same timestamp)
CORE9_PROP_VENUES: tuple[str, ...] = (
    "COMM7_DRY",
    "SP_EMA1597_DRY",
    "NEST4H1H_DRY",
    "VWAP6H_DRY",
    "TL4H_DRY",
    "FIB_GP_DRY",
    "PB_SHORT_DRY",
    "BTC_LAG_DRY",
    "VOLEXP_DRY",
)

CORE9_PROP_MULTS: dict[str, float] = {
    "COMM7_DRY": 1.15,
    "SP_EMA1597_DRY": 1.15,
    "NEST4H1H_DRY": 1.10,
    "VWAP6H_DRY": 1.00,
    "TL4H_DRY": 1.00,
    "FIB_GP_DRY": 0.65,
    "PB_SHORT_DRY": 1.15,
    "BTC_LAG_DRY": 0.55,
    "VOLEXP_DRY": 0.50,
}

# Feasible CFT $5K DRY envelope (Opus P0-1: 3.5% heat < 5.0% daily wall; 1.43x gap buffer)
DEFAULT_BASE_UNIT_PCT = 0.0045
DEFAULT_MAX_HEAT_PCT = 0.035
DEFAULT_DAILY_LIM_PCT = 0.05
DEFAULT_STATIC_DD_PCT = 0.10
DEFAULT_MAX_PER_BAR = 2
DEFAULT_MAX_DIR = 4
DEFAULT_MAX_CRYPTO_DIR = 3  # Opus #1 zero-trial crypto-beta cap (IS+OOS verified: Sh 2.14->2.65, MDD -10.7%->-8.4%)
DEFAULT_MAX_OPEN = 12
DEFAULT_DD_SHIELD_PCT = -0.025
DEFAULT_MARK_STALE_SEC = 180


@dataclass(frozen=True)
class RulesConfig:
    start_usd: float = 5000.0
    base_unit_pct: float = DEFAULT_BASE_UNIT_PCT
    max_heat_pct: float = DEFAULT_MAX_HEAT_PCT
    daily_lim_pct: float = DEFAULT_DAILY_LIM_PCT
    static_dd_pct: float = DEFAULT_STATIC_DD_PCT
    daily_ref_mode: str = "BALANCE"  # "BALANCE" (CFT 00:05 UTC) or "MAX_BAL_EQ" (BrightFunded)
    max_per_bar: int = DEFAULT_MAX_PER_BAR
    max_dir: int = DEFAULT_MAX_DIR
    max_open: int = DEFAULT_MAX_OPEN
    max_crypto_dir: int | None = DEFAULT_MAX_CRYPTO_DIR  # zero-trial crypto-beta cap across non-commodity lanes
    dd_shield_pct: float = DEFAULT_DD_SHIELD_PCT
    mark_stale_sec: int = DEFAULT_MARK_STALE_SEC
    use_booster: bool = True
    lane_mults: dict[str, float] = field(default_factory=lambda: dict(CORE9_PROP_MULTS))
    allowed_venues: tuple[str, ...] = CORE9_PROP_VENUES


@dataclass
class PaperState:
    balance_usd: float
    equity_usd: float
    peak_equity_usd: float
    day_key: str
    day_open_ref_usd: float
    daily_breached: bool
    static_breached: bool
    breach_reason: str
    open_cnt: int
    active_risk_cnt: int
    active_heat_usd: float
    short_risk_cnt: int
    long_risk_cnt: int
    crypto_short_cnt: int
    crypto_long_cnt: int
    bar_entries_4h: int
    open_syms: dict[str, str]  # UPPER(sym) -> venue
    baseline_unknown: bool = False
    unresolved_mark_syms: tuple[str, ...] = ()


@dataclass(frozen=True)
class AdmitIntent:
    venue: str
    sym: str
    side: str
    is_crypto: bool = True


def cft_day_key_and_boundary(now_ts: int, offset_sec: int = 300) -> tuple[str, int]:
    """Return UTC day key and exact rollover boundary timestamp (default 00:05:00 UTC)."""
    dk = datetime.fromtimestamp(max(0, int(now_ts) - offset_sec), tz=timezone.utc).strftime("%Y-%m-%d")
    b_ts = int(datetime.strptime(dk, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()) + offset_sec
    return dk, b_ts


def is_stop_risk_free(side: str, entry_px: float, sl_cur: float) -> bool:
    """True ONLY when actual sl_cur is at/past entry_px (never trusts phase strings)."""
    try:
        ent = float(entry_px)
        slc = float(sl_cur)
        if ent <= 0.0 or slc <= 0.0:
            return False
        is_s = str(side or "").lower() in ("short", "sell", "0", "-1")
        if is_s:
            return slc <= ent + 1e-12
        return slc >= ent - 1e-12
    except Exception:
        return False


def booster_for_open_count(open_cnt: int, enabled: bool = True) -> float:
    if not enabled:
        return 1.0
    if open_cnt <= 1:
        return 1.50
    if open_cnt <= 3:
        return 1.20
    if open_cnt <= 6:
        return 1.00
    return 0.80


def evaluate_breaches(
    state_eq: float,
    day_open_ref: float,
    day_key: str,
    prev_static_breached: bool,
    prev_daily_breached_day: str,
    prev_reason: str,
    cfg: RulesConfig,
    *,
    baseline_unknown: bool = False,
) -> tuple[bool, bool, str, float, float, float, float]:
    """Evaluate CFT/BF daily & static breach latches + remaining headroom."""
    static_floor = round(cfg.start_usd * (1.0 - cfg.static_dd_pct), 2)
    daily_floor = round(day_open_ref * (1.0 - cfg.daily_lim_pct), 2)
    daily_headroom = max(0.0, state_eq - daily_floor)
    static_headroom = max(0.0, state_eq - static_floor)

    static_breached = bool(prev_static_breached)
    reason = str(prev_reason or "")
    if state_eq <= static_floor + 1e-9:
        static_breached = True
        if not reason or not reason.startswith("STATIC"):
            reason = f"STATIC breach: eq ${state_eq:.2f} <= floor ${static_floor:.2f}"

    daily_breached = (prev_daily_breached_day == day_key)
    if not baseline_unknown and state_eq <= daily_floor + 1e-9:
        daily_breached = True
        d_rsn = f"DAILY breach ({day_key}): eq ${state_eq:.2f} <= floor ${daily_floor:.2f} (ref ${day_open_ref:.2f})"
        if not reason:
            reason = d_rsn
    elif not static_breached and not daily_breached:
        reason = ""

    return daily_breached, static_breached, reason, daily_floor, static_floor, daily_headroom, static_headroom


def admit(
    state: PaperState,
    intent: AdmitIntent,
    cfg: RulesConfig,
) -> tuple[float, float, str | None]:
    """Pure deterministic admission gate: returns (alloc_usd, total_mult, veto_reason)."""
    venue = intent.venue
    sym_u = str(intent.sym).upper()
    s_low = str(intent.side).lower()
    if venue not in cfg.allowed_venues:
        return 0.0, 0.0, f"Venue disabled ({venue})"
    if state.baseline_unknown:
        return 0.0, 0.0, "BASELINE_UNKNOWN (closed trade missing closed_ts)"
    if state.unresolved_mark_syms:
        syms_s = ",".join(state.unresolved_mark_syms[:5])
        return 0.0, 0.0, f"UNRESOLVED_MARK ({syms_s})"
    if state.static_breached:
        return 0.0, 0.0, f"Core-9 STATIC BREACHED ({state.breach_reason or 'below floor'})"
    if state.daily_breached:
        return 0.0, 0.0, f"Core-9 DAILY BREACHED ({state.breach_reason or 'daily limit'})"
    if state.open_cnt >= cfg.max_open:
        return 0.0, 0.0, f"Core-9 max open cap ({state.open_cnt}/{cfg.max_open})"
    if state.bar_entries_4h >= cfg.max_per_bar:
        return 0.0, 0.0, f"4H bar cap ({state.bar_entries_4h}/{cfg.max_per_bar})"
    dir_cnt = state.short_risk_cnt if s_low in ("short", "sell", "-1") else state.long_risk_cnt
    if dir_cnt >= cfg.max_dir:
        return 0.0, 0.0, f"Core-9 active {s_low.upper()} cap ({dir_cnt}/{cfg.max_dir})"
    if cfg.max_crypto_dir is not None and intent.is_crypto:
        c_cnt = state.crypto_short_cnt if s_low in ("short", "sell", "-1") else state.crypto_long_cnt
        if c_cnt >= cfg.max_crypto_dir:
            return 0.0, 0.0, f"Crypto-beta {s_low.upper()} cap ({c_cnt}/{cfg.max_crypto_dir})"
    existing_v = state.open_syms.get(sym_u)
    if existing_v and existing_v != venue:
        return 0.0, 0.0, f"Core-9 dedup ({sym_u} already OPEN on {existing_v})"

    eq = max(500.0, float(state.equity_usd))
    dd_pct = ((eq / max(1.0, state.peak_equity_usd)) - 1.0)
    dd_shield = dd_pct <= cfg.dd_shield_pct
    booster = booster_for_open_count(state.open_cnt, enabled=cfg.use_booster)
    lane_m = float(cfg.lane_mults.get(venue, 1.0))
    dd_m = 0.50 if dd_shield else 1.0
    tot_mult = round(lane_m * booster * dd_m, 3)

    target_usd = eq * cfg.base_unit_pct * tot_mult
    daily_floor = round(state.day_open_ref_usd * (1.0 - cfg.daily_lim_pct), 2)
    static_floor = round(cfg.start_usd * (1.0 - cfg.static_dd_pct), 2)
    rem_heat_usd = max(0.0, eq * cfg.max_heat_pct - state.active_heat_usd)
    rem_daily_usd = max(0.0, eq - daily_floor - state.active_heat_usd)
    rem_static_usd = max(0.0, eq - static_floor - state.active_heat_usd)
    rem_usd = min(rem_heat_usd, rem_daily_usd, rem_static_usd)
    min_usd = max(10.0, 0.35 * eq * cfg.base_unit_pct)
    if rem_usd < min_usd:
        if rem_daily_usd <= min_usd:
            return 0.0, 0.0, f"Core-9 daily headroom cap (${rem_daily_usd:.2f} left)"
        if rem_static_usd <= min_usd:
            return 0.0, 0.0, f"Core-9 static headroom cap (${rem_static_usd:.2f} left)"
        heat_pct = (state.active_heat_usd / eq) * 100.0
        return 0.0, 0.0, f"Core-9 heat cap ({heat_pct:.2f}%/{cfg.max_heat_pct * 100.0:.1f}%)"
    return round(min(target_usd, rem_usd), 2), tot_mult, None

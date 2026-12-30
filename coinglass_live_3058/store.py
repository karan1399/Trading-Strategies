"""Thread-safe SQLite store and cross-terminal order-intent guard for :3058."""
from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from quantdesk import risk as _qrisk, sizing as _qsize
except Exception:
    _qrisk = _qsize = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = Path(__file__).resolve().parent / "data" / "cg3058.db"
TERMINAL_3057_DB = REPO_ROOT / "engine" / "data" / "live_trades.db"
DELTA_3057_STATE = REPO_ROOT / "coinglass_live_3058" / "data" / "runtime" / "delta_z2_state.json"


STEP4R_RUNGS: tuple[tuple[float, float], ...] = ((3.5, 2.50), (2.5, 1.50), (2.0, 0.35))
FIXED_EXIT_LANE_PREFIXES: tuple[str, ...] = (
    "BRK4H:",
    "VWAP4H:",
    "VWAP6H:",
    "TL4H:",
    "NEST4H1H:",
    "COMM7:",
    "PB_SHORT:",
    "BTC_LAG:",
    "VOLEXP:",
    "OI_TRAP:",
)


def is_fixed_exit_signal_key(signal_key: str | None) -> bool:
    """Return True when signal_key belongs to a pure fixed-SL/TP lane that must not trail."""
    sk = str(signal_key or "")
    return any(p in sk for p in FIXED_EXIT_LANE_PREFIXES)
CHAND_ATR_MULT = 3.25
CHAND_START_R = 2.0
CHAND_MIN_STEP_R = 0.15
CHAND_FLOOR_R = 0.35
# E2_FUND_TIGHT1ATR (BF32 verified across L1/L5/V10): tighten Chandelier from 3.25x to 1.0x ATR when 24h funding crowds against side
CHAND_FUND_SHORT_MAX_BP = -1.0
CHAND_FUND_LONG_MIN_BP = 1.8
CHAND_FUND_START_R = 1.25
CHAND_FUND_MULT = 1.0
CHAND_FUND_FLOOR_R = 0.50
FUND_STALE_MAX_SEC = 86400  # F5: ignore stale (>24h) cached funding readings on E2 & NEG_FUND_VETO
# Pre-Chandelier SL giveback guards (100d 48-asset proof: +784.3R->+789.8R, MDD 44.3->38.7R, PF 2.43->2.53)
CHAND_PRE_RUNGS: tuple[tuple[float, float], ...] = ((1.75, 0.05), (1.50, -0.50))
H4_SHORT_PRE_RUNGS: tuple[tuple[float, float], ...] = ((1.50, 0.05),)
H4_BIDIR_MAX_HOLD_SEC = 180 * 14400
SP_EMA1597_MAX_HOLD_SEC = 7 * 86400  # 5m exact plateau 6d-8d: WR 44.4->53.3%, S_PF 1.60->1.78, IS +2.6->+8.7R, OOS +28.1->+29.7R
SP_EMA1597_MAX_CONC = 8
SP_EMA1597_FLOOR_R = 0.35  # aligned with L1_live_4h_mkt030 backtest floor_r=0.35
BRK4H_MAX_HOLD_SEC = 120 * 14400
BRK4H_MAX_CONC = 8
VWAP4H_MAX_HOLD_SEC = 120 * 14400
VWAP4H_MAX_CONC = 8
VWAP6H_MAX_HOLD_SEC = 80 * 21600
VWAP6H_MAX_CONC = 8
TL4H_MAX_HOLD_SEC = 120 * 14400
TL4H_MAX_CONC = 8
NEST4H1H_MAX_HOLD_SEC = 240 * 3600
NEST4H1H_MAX_CONC = 8
NEST4H1H_EARLY_CUT_SEC = 24 * 3600
NEST4H1H_EARLY_CUT_MFE_R = 0.25
FIB_GP_MAX_HOLD_SEC = 42 * 14400   # 7d on 4H bars
FIB_GP_MAX_CONC = 8
FIB_GP_TRAIL_ATR = 2.0
FIB_GP_TRAIL_AT = 2.5
FIB_GP_FLOOR_R = 0.0
COMM7_MAX_HOLD_SEC = 60 * 14400    # 10d on 4H bars
COMM7_MAX_CONC = 6
PB_SHORT_MAX_HOLD_SEC = 48 * 14400  # 8d on 4H bars (9 · 4H Downtrend Pullback Short)
PB_SHORT_MAX_CONC = 8
BTC_LAG_MAX_HOLD_SEC = 36 * 14400   # 6d on 4H bars (10 · 4H Bitcoin-Led Catch-Up)
BTC_LAG_MAX_CONC = 8
VOLEXP_MAX_HOLD_SEC = 48 * 14400    # 8d on 4H bars (11 · 4H High-Volume Red Breakdown)
VOLEXP_MAX_CONC = 8
RAY1D_MAX_HOLD_SEC = 96 * 3600      # 96h / 4d matching F6_SYNC2 backtest (REJ_15M_BOS + REC_30M_BRK, 2.5ATR Chan)
RAY1D_MAX_CONC = 8
ORB1230_MAX_HOLD_SEC = 96 * 3600    # 96h max hold for 12:30-type Liq-Ray ORB 1:2 RR + trailing SL (SHADOW_DRY_ONLY)
ORB1230_MAX_CONC = 8
CORE_SHADOW_VENUES: tuple[str, ...] = (
    "SP_EMA1597_DRY", "BRK4H_DRY", "VWAP4H_DRY", "VWAP6H_DRY", "TL4H_DRY", "NEST4H1H_DRY",
    "FIB_GP_DRY", "COMM7_DRY", "PB_SHORT_DRY", "BTC_LAG_DRY", "VOLEXP_DRY",
)
# Core 6 priority order (S8 -> S1 -> S6 -> S4 -> S5 -> S7); S2 (BRK4H_DRY) & S3 (VWAP4H_DRY) demoted out of Core 6 heat budget
CORE6_VENUES: tuple[str, ...] = (
    "COMM7_DRY", "SP_EMA1597_DRY", "NEST4H1H_DRY", "VWAP6H_DRY", "TL4H_DRY", "FIB_GP_DRY",
)
from . import core9_rules as _c9r

# Single source of truth imported from core9_rules.py (zero drift between live :3058 and canonical MTM simulator)
CORE9_PROP_VENUES: tuple[str, ...] = _c9r.CORE9_PROP_VENUES
DEMOTED_SHADOW_VENUES: tuple[str, ...] = ("BRK4H_DRY", "VWAP4H_DRY")
CORE6_LANE_MULTS: dict[str, float] = {
    "COMM7_DRY": 1.15,
    "SP_EMA1597_DRY": 1.15,
    "NEST4H1H_DRY": 1.10,
    "VWAP6H_DRY": 1.00,
    "TL4H_DRY": 1.00,
    "FIB_GP_DRY": 0.65,
}
CORE9_PROP_MULTS: dict[str, float] = dict(_c9r.CORE9_PROP_MULTS)
PAPER_5K_START_USD = 5000.0
PAPER_5K_BASE_UNIT_PCT = _c9r.DEFAULT_BASE_UNIT_PCT  # Opus P0-1 feasible bound (0.45% unit, 3.5% heat < 5.0% CFT daily wall)
PAPER_5K_MAX_HEAT_PCT = _c9r.DEFAULT_MAX_HEAT_PCT
PAPER_5K_DAILY_LIM_PCT = _c9r.DEFAULT_DAILY_LIM_PCT
PAPER_5K_STATIC_DD_PCT = _c9r.DEFAULT_STATIC_DD_PCT
PAPER_5K_PHASE1_TGT_PCT = 0.08   # CFT P1 +8% ($5,400)
PAPER_5K_PHASE2_TGT_PCT = 0.05   # CFT P2 +5% ($5,250)
PAPER_5K_BATCH_ID = "CORE9_CAP3_045_5K"
PAPER_5K_PROP_FIRM = "CFT $5K 2-Phase MT5"
PAPER_5K_MAX_PER_BAR = _c9r.DEFAULT_MAX_PER_BAR
PAPER_5K_MAX_DIR = _c9r.DEFAULT_MAX_DIR
PAPER_5K_MAX_CRYPTO_DIR = _c9r.DEFAULT_MAX_CRYPTO_DIR
PAPER_5K_MAX_OPEN = _c9r.DEFAULT_MAX_OPEN
PAPER_5K_DD_SHIELD_PCT = _c9r.DEFAULT_DD_SHIELD_PCT
PAPER_5K_MARK_STALE_SEC = _c9r.DEFAULT_MARK_STALE_SEC
PORTFOLIO_MAX_DIR = 10
CORE_LANE_MIN_QVOL24_USD = 15_000_000.0
CT_LONG_RUNGS: tuple[tuple[float, float], ...] = ((1.0, 0.05),)
CT_LONG_MAX_HOLD_SEC = 12 * 3600
SHADOW_VENUES: tuple[str, ...] = (
    "CT_LONG_DRY", "FUND_Z_DRY", "H4_BIDIR_DRY", "PERPDISC_DRY", "OU_POC_DRY", "OI_TRAP_DRY",
    "SP_EMA1597_DRY", "BRK4H_DRY", "VWAP4H_DRY", "VWAP6H_DRY", "TL4H_DRY", "NEST4H1H_DRY",
    "FIB_GP_DRY", "COMM7_DRY", "PB_SHORT_DRY", "BTC_LAG_DRY", "VOLEXP_DRY", "RAY1D_DRY", "ORB1230_DRY",
)
FUND_Z_MAX_CONC = 6
H4_BIDIR_MAX_CONC = 6
PERPDISC_MAX_CONC = 6
OU_POC_MAX_CONC = 8
OU_POC_MAX_HOLD_SEC = 60 * 14400  # 10d on 4H bars
OI_TRAP_MAX_CONC = 8
OI_TRAP_MAX_HOLD_SEC = 48 * 14400  # 8d on 4H bars

_LIVE_TRADE_FIELDS = frozenset({
    "entry_px", "sl_orig", "tp_px", "risk_usd",
    "sl_cur", "max_r", "realized_r", "realized_usd",
    "venue_pos_id", "sl_order_id", "tp_order_id", "trail_phase", "last_sync_ts",
    "server_sl", "entry_spread", "entry_sp_bps", "sl_armed_tick_msc",
})


def compute_step4r_trail(
    *,
    side: str,
    entry_px: float,
    sl_orig: float,
    sl_cur: float,
    fav_px: float,
    max_r_seen: float = 0.0,
    cur_px: float | None = None,
) -> tuple[float, float, str, bool]:
    """Champion C STEP_4R monotonic SL ratchet (+2.0R->+0.35R, +2.5R->+1.50R, +3.5R->+2.50R).

    Returns (new_sl, max_r, phase, improved). Never widens SL and never crosses cur_px.
    """
    risk = abs(float(entry_px) - float(sl_orig))
    if risk <= 1e-12:
        return float(sl_cur), float(max_r_seen), "INITIAL", False
    is_s = str(side).lower() in ("short", "sell", "0")
    sgn = -1.0 if is_s else 1.0
    fav_r = ((float(entry_px) - float(fav_px)) if is_s else (float(fav_px) - float(entry_px))) / risk
    max_r = max(float(max_r_seen), fav_r)
    new_sl = float(sl_cur)
    phase = "INITIAL"
    improved = False
    for trig, lck in STEP4R_RUNGS:
        if max_r < trig:
            continue
        cand = float(entry_px) + sgn * lck * risk
        tighter = (cand < float(sl_cur) - 1e-12) if is_s else (cand > float(sl_cur) + 1e-12)
        if not tighter:
            phase = f"LOCK_{lck:.2f}R"
            break
        safe_side = True
        if cur_px is not None and float(cur_px) > 0.0:
            safe_side = (cand > float(cur_px)) if is_s else (cand < float(cur_px))
        if safe_side:
            new_sl = cand
            phase = f"LOCK_{lck:.2f}R"
            improved = True
            break
    return new_sl, max_r, phase, improved


def compute_chand_trail(
    *,
    side: str,
    entry_px: float,
    sl_orig: float,
    sl_cur: float,
    fav_px: float,
    atr: float | None,
    max_r_seen: float = 0.0,
    cur_px: float | None = None,
    mult: float = CHAND_ATR_MULT,
    start_r: float = CHAND_START_R,
    min_step_r: float = CHAND_MIN_STEP_R,
    floor_r: float = CHAND_FLOOR_R,
    pre_rungs: tuple[tuple[float, float], ...] = CHAND_PRE_RUNGS,
    fund_bp_24h: float | None = None,
    fund_age_s: float | None = None,
) -> tuple[float, float, str, bool]:
    """Statistical Chandelier trail: best_fav -/+ 3.25*ATR14 from +2.0R, floor +0.35R, minStep 0.15R.

    When fund_bp_24h crowds against the trade (Short <-1.0bp or Long >+1.8bp), switches dynamically at +1.25R
    to E2_FUND_TIGHT1ATR (1.0*ATR, floor +0.50R) without ever loosening SL. Ignores funding older than FUND_STALE_MAX_SEC.
    Keeps 'LOCK_<x.xx>R' phase prefix for SQL live_trailed_count parity. Falls back to STEP_4R if atr<=0.
    Never widens SL and never crosses cur_px.
    """
    risk = abs(float(entry_px) - float(sl_orig))
    if risk <= 1e-12:
        return float(sl_cur), float(max_r_seen), "INITIAL", False
    if atr is None or float(atr) <= 0.0:
        return compute_step4r_trail(
            side=side, entry_px=entry_px, sl_orig=sl_orig, sl_cur=sl_cur,
            fav_px=fav_px, max_r_seen=max_r_seen, cur_px=cur_px,
        )
    is_s = str(side).lower() in ("short", "sell", "0")
    sgn = -1.0 if is_s else 1.0
    fav_r = ((float(entry_px) - float(fav_px)) if is_s else (float(fav_px) - float(entry_px))) / risk
    max_r = max(float(max_r_seen), fav_r)
    cur_lock_r = ((float(sl_cur) - float(entry_px)) * sgn) / risk
    fund_fresh = fund_age_s is None or (math.isfinite(float(fund_age_s)) and float(fund_age_s) <= FUND_STALE_MAX_SEC)
    fund_crowd = (
        fund_fresh
        and fund_bp_24h is not None
        and math.isfinite(float(fund_bp_24h))
        and ((is_s and float(fund_bp_24h) < CHAND_FUND_SHORT_MAX_BP) or ((not is_s) and float(fund_bp_24h) > CHAND_FUND_LONG_MIN_BP))
    )
    eff_start_r = min(float(start_r), CHAND_FUND_START_R) if fund_crowd else float(start_r)
    eff_mult = min(float(mult), CHAND_FUND_MULT) if fund_crowd else float(mult)
    eff_floor_r = max(float(floor_r), CHAND_FUND_FLOOR_R) if fund_crowd else float(floor_r)
    if max_r < eff_start_r:
        for trig_r, lck_r in pre_rungs:
            if max_r >= trig_r:
                cand = float(entry_px) + sgn * lck_r * risk
                tighter = (cand < float(sl_cur) - 1e-12) if is_s else (cand > float(sl_cur) + 1e-12)
                safe_side = True
                if cur_px is not None and float(cur_px) > 0.0:
                    safe_side = (cand > float(cur_px)) if is_s else (cand < float(cur_px))
                ph_new = f"LOCK_{lck_r:.2f}R" if lck_r >= 0.05 else f"CUT_{lck_r:+.2f}R"
                if tighter and safe_side:
                    return cand, max_r, ph_new, True
                ph_keep = f"LOCK_{cur_lock_r:.2f}R" if cur_lock_r >= 0.05 else (f"CUT_{cur_lock_r:+.2f}R" if cur_lock_r > -0.95 else ph_new)
                return float(sl_cur), max_r, ph_keep, False
        ph = f"LOCK_{cur_lock_r:.2f}R" if cur_lock_r >= 0.05 else (f"CUT_{cur_lock_r:+.2f}R" if cur_lock_r > -0.95 else "INITIAL")
        return float(sl_cur), max_r, ph, False
    best_fav = float(entry_px) + sgn * max_r * risk
    floor_sl = float(entry_px) + sgn * eff_floor_r * risk
    ch_sl = best_fav - sgn * eff_mult * float(atr)
    cand = min(ch_sl, floor_sl) if is_s else max(ch_sl, floor_sl)
    cand_lock_r = ((cand - float(entry_px)) * sgn) / risk
    tighter = (cand < float(sl_cur) - 1e-12) if is_s else (cand > float(sl_cur) + 1e-12)
    step_ok = (cur_lock_r < eff_floor_r - 1e-6) or (((float(sl_cur) - cand) * (-sgn) / risk) >= min_step_r - 1e-9)
    safe_side = True
    if cur_px is not None and float(cur_px) > 0.0:
        safe_side = (cand > float(cur_px)) if is_s else (cand < float(cur_px))
    if tighter and step_ok and safe_side:
        return cand, max_r, f"LOCK_{cand_lock_r:.2f}R", True
    ph = f"LOCK_{cur_lock_r:.2f}R" if cur_lock_r >= 0.05 else (f"CUT_{cur_lock_r:+.2f}R" if cur_lock_r > -0.95 else "INITIAL")
    return float(sl_cur), max_r, ph, False


def compute_user_trail(
    *,
    side: str,
    entry_px: float,
    sl_orig: float,
    sl_cur: float,
    fav_px: float,
    max_r_seen: float = 0.0,
    cur_px: float | None = None,
) -> tuple[float, float, str, bool]:
    """USER_TRAIL monotonic ratchet for SP_EMA1597_DRY (+1.5R->+0.50R, >=2.0R->max(0.50, max_r-0.50)).

    Never widens SL and never crosses cur_px.
    """
    risk = abs(float(entry_px) - float(sl_orig))
    if risk <= 1e-12:
        return float(sl_cur), float(max_r_seen), "INITIAL", False
    is_s = str(side).lower() in ("short", "sell", "0")
    sgn = -1.0 if is_s else 1.0
    fav_r = ((float(entry_px) - float(fav_px)) if is_s else (float(fav_px) - float(entry_px))) / risk
    max_r = max(float(max_r_seen), fav_r)
    lock_r: float | None = None
    if max_r >= 2.0:
        lock_r = max(0.50, max_r - 0.50)
    elif max_r >= 1.5:
        lock_r = 0.50
    phase = f"LOCK_{lock_r:.2f}R" if lock_r is not None else "INITIAL"
    new_sl = float(sl_cur)
    improved = False
    if lock_r is not None:
        cand = float(entry_px) + sgn * lock_r * risk
        tighter = (cand < float(sl_cur) - 1e-12) if is_s else (cand > float(sl_cur) + 1e-12)
        safe_side = True
        if cur_px is not None and float(cur_px) > 0.0:
            safe_side = (cand > float(cur_px)) if is_s else (cand < float(cur_px))
        if tighter and safe_side:
            new_sl = cand
            improved = True
    return new_sl, max_r, phase, improved


def compute_ct_long_trail(
    *,
    entry_px: float,
    sl_orig: float,
    sl_cur: float,
    fav_px: float,
    max_r_seen: float = 0.0,
    cur_px: float | None = None,
) -> tuple[float, float, str, bool]:
    """Counter-trend bounce monotonic BE lock (+1.0R -> +0.05R) for CT_LONG_DRY (TP=2.0R, 12h time-stop)."""
    risk = abs(float(entry_px) - float(sl_orig))
    if risk <= 1e-12:
        return float(sl_cur), float(max_r_seen), "INITIAL", False
    fav_r = (float(fav_px) - float(entry_px)) / risk
    max_r = max(float(max_r_seen), fav_r)
    lock_r: float | None = None
    for trig, lck in CT_LONG_RUNGS:
        if max_r >= trig:
            lock_r = lck
            break
    phase = f"LOCK_{lock_r:.2f}R" if lock_r is not None else "INITIAL"
    new_sl = float(sl_cur)
    improved = False
    if lock_r is not None:
        cand = float(entry_px) + lock_r * risk
        tighter = cand > float(sl_cur) + 1e-12
        safe_side = True if (cur_px is None or float(cur_px) <= 0.0) else (cand < float(cur_px))
        if tighter and safe_side:
            new_sl = cand
            improved = True
    return new_sl, max_r, phase, improved


class CG3058Store:
    def __init__(self, db_path: Path = DEFAULT_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kv (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_ts INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS signals (
                    signal_key TEXT PRIMARY KEY,
                    sym TEXT NOT NULL,
                    side TEXT NOT NULL,
                    confirm_bar_ts INTEGER NOT NULL,
                    spike_bar_ts INTEGER NOT NULL,
                    entry_px REAL NOT NULL,
                    sl_px REAL NOT NULL,
                    tp_px REAL NOT NULL,
                    short_z REAL,
                    short_modz REAL,
                    short_liq_usd REAL,
                    cusum_up REAL,
                    venue_plan TEXT,
                    status TEXT NOT NULL,
                    created_ts INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    signal_key TEXT UNIQUE NOT NULL,
                    sym TEXT NOT NULL,
                    side TEXT NOT NULL,
                    venue TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    entry_px REAL NOT NULL,
                    sl_orig REAL NOT NULL,
                    sl_cur REAL NOT NULL,
                    tp_px REAL NOT NULL,
                    risk_usd REAL NOT NULL,
                    max_r REAL NOT NULL DEFAULT 0.0,
                    status TEXT NOT NULL,
                    exit_px REAL,
                    exit_reason TEXT,
                    realized_r REAL NOT NULL DEFAULT 0.0,
                    realized_usd REAL NOT NULL DEFAULT 0.0,
                    opened_ts INTEGER NOT NULL,
                    closed_ts INTEGER,
                    venue_pos_id TEXT,
                    sl_order_id TEXT,
                    tp_order_id TEXT,
                    trail_phase TEXT NOT NULL DEFAULT 'INITIAL',
                    last_sync_ts INTEGER,
                    server_sl REAL,
                    entry_spread REAL NOT NULL DEFAULT 0.0,
                    entry_sp_bps REAL NOT NULL DEFAULT 0.0,
                    sl_armed_tick_msc INTEGER NOT NULL DEFAULT 0,
                    bos_tf TEXT,
                    bos_bars REAL,
                    risk_pct REAL,
                    cost_r REAL,
                    btc_r24h REAL,
                    btc_de233 REAL,
                    size_mult REAL NOT NULL DEFAULT 1.0,
                    filter_tags TEXT,
                    mkt_imb_24h REAL,
                    arrival_px REAL,
                    initial_sl REAL,
                    opened_bar_ts INTEGER NOT NULL DEFAULT 0,
                    last_eval_bar_ts INTEGER NOT NULL DEFAULT 0,
                    last_eval_obs TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    ts_iso TEXT NOT NULL,
                    level TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    sym TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_trades_status_venue ON trades(status, venue);
                CREATE INDEX IF NOT EXISTS idx_trades_sym_status ON trades(sym, status);
                CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
                """
            )
            # Idempotent migration for pre-existing DBs created before live trailing SL columns
            existing_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(trades)").fetchall()}
            for col_name, col_def in (
                ("venue_pos_id", "TEXT"),
                ("sl_order_id", "TEXT"),
                ("tp_order_id", "TEXT"),
                ("trail_phase", "TEXT NOT NULL DEFAULT 'INITIAL'"),
                ("last_sync_ts", "INTEGER"),
                ("server_sl", "REAL"),
                ("entry_spread", "REAL NOT NULL DEFAULT 0.0"),
                ("entry_sp_bps", "REAL NOT NULL DEFAULT 0.0"),
                ("sl_armed_tick_msc", "INTEGER NOT NULL DEFAULT 0"),
                ("bos_tf", "TEXT"),
                ("bos_bars", "REAL"),
                ("risk_pct", "REAL"),
                ("cost_r", "REAL"),
                ("btc_r24h", "REAL"),
                ("btc_de233", "REAL"),
                ("size_mult", "REAL NOT NULL DEFAULT 1.0"),
                ("filter_tags", "TEXT"),
                ("mkt_imb_24h", "REAL"),
                ("arrival_px", "REAL"),
                ("initial_sl", "REAL"),
                ("opened_bar_ts", "INTEGER NOT NULL DEFAULT 0"),
                ("last_eval_bar_ts", "INTEGER NOT NULL DEFAULT 0"),
                ("last_eval_obs", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in existing_cols:
                    self._conn.execute(f"ALTER TABLE trades ADD COLUMN {col_name} {col_def}")
            # Idempotent migration for signals funding-Z shadow columns
            sig_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(signals)").fetchall()}
            for col_name, col_def in (
                ("fund_z_6d", "REAL"),
                ("fund_z_14d", "REAL"),
                ("fund_bp", "REAL"),
            ):
                if col_name not in sig_cols:
                    self._conn.execute(f"ALTER TABLE signals ADD COLUMN {col_name} {col_def}")
            # Fail-closed defaults: NEVER auto-arm live execution on a brand-new server
            if self.get_kv("delta_exec_enabled", None) is None:
                self.set_kv("delta_exec_enabled", False)
            if self.get_kv("mt5_exec_enabled", None) is None:
                self.set_kv("mt5_exec_enabled", False)
            if self.get_kv("ct_long_exec_enabled", None) is None:
                self.set_kv("ct_long_exec_enabled", False)
            if self.get_kv("fund_z_exec_enabled", None) is None:
                self.set_kv("fund_z_exec_enabled", False)
            if self.get_kv("h4_bidir_exec_enabled", None) is None:
                self.set_kv("h4_bidir_exec_enabled", False)
            if self.get_kv("perpdisc_exec_enabled", None) is None:
                self.set_kv("perpdisc_exec_enabled", False)
            if self.get_kv("sp_ema1597_exec_enabled", None) is None:
                self.set_kv("sp_ema1597_exec_enabled", False)
            if self.get_kv("sp_ema1597_only_mode", None) is None:
                self.set_kv("sp_ema1597_only_mode", False)
            if self.get_kv("brk4h_exec_enabled", None) is None:
                self.set_kv("brk4h_exec_enabled", False)
            if self.get_kv("vwap4h_exec_enabled", None) is None:
                self.set_kv("vwap4h_exec_enabled", False)
            if self.get_kv("vwap6h_exec_enabled", None) is None:
                self.set_kv("vwap6h_exec_enabled", False)
            if self.get_kv("tl4h_exec_enabled", None) is None:
                self.set_kv("tl4h_exec_enabled", False)
            if self.get_kv("nest4h1h_exec_enabled", None) is None:
                self.set_kv("nest4h1h_exec_enabled", False)
            if self.get_kv("fib_gp_exec_enabled", None) is None:
                self.set_kv("fib_gp_exec_enabled", False)
            if self.get_kv("comm7_exec_enabled", None) is None:
                self.set_kv("comm7_exec_enabled", False)
            if self.get_kv("paper_5k_start_usd", None) is None:
                self.set_kv("paper_5k_start_usd", PAPER_5K_START_USD)
            if self.get_kv("paper_5k_peak_usd", None) is None:
                self.set_kv("paper_5k_peak_usd", PAPER_5K_START_USD)
            self._conn.commit()

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM kv WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value_json"])
            except Exception:
                return default

    def set_kv(self, key: str, value: Any) -> None:
        now_i = int(time.time())
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv(key, value_json, updated_ts) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_ts=excluded.updated_ts",
                (key, json.dumps(value), now_i),
            )
            self._conn.commit()

    def log(self, event_type: str, message: str, *, level: str = "INFO", sym: str = "") -> None:
        now_i = int(time.time())
        ts_iso = datetime.fromtimestamp(now_i, tz=timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                "INSERT INTO events(ts, ts_iso, level, event_type, sym, message) VALUES(?, ?, ?, ?, ?, ?)",
                (now_i, ts_iso, level, event_type, sym, message[:600]),
            )
            self._conn.commit()

    def record_signal_if_new(self, sig: dict[str, Any]) -> bool:
        """Atomically record a confirmed signal. Returns True only on first sighting."""
        sig_key = str(sig.get("signal_key") or f"{sig['sym']}:{sig['side']}:{int(sig['confirm_bar_ts'])}")
        now_i = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO signals("
                "signal_key, sym, side, confirm_bar_ts, spike_bar_ts, entry_px, sl_px, tp_px, "
                "short_z, short_modz, short_liq_usd, cusum_up, venue_plan, status, created_ts, "
                "fund_z_6d, fund_z_14d, fund_bp"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sig_key, sig["sym"], sig["side"], int(sig["confirm_bar_ts"]),
                    int(sig.get("spike_bar_ts") or sig["confirm_bar_ts"]),
                    float(sig["entry_px"]), float(sig["sl_px"]), float(sig["tp_px"]),
                    float(sig.get("short_z") or 0.0), float(sig.get("short_modz") or 0.0),
                    float(sig.get("short_liq_usd") or 0.0), float(sig.get("cusum_up") or 0.0),
                    str(sig.get("venue_plan") or "DRY"), str(sig.get("status") or "CONFIRMED"), now_i,
                    float(sig["fund_z_6d"]) if sig.get("fund_z_6d") is not None else None,
                    float(sig["fund_z_14d"]) if sig.get("fund_z_14d") is not None else None,
                    float(sig["fund_bp"]) if sig.get("fund_bp") is not None else None,
                ),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def confirmed_spike_keys(self, limit: int = 2000, *, status: str = "CONFIRMED") -> set[tuple[str, str, int]]:
        """Return recent (SYM, side, spike_bar_ts) tuples already confirmed for a given lane status."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT sym, side, spike_bar_ts FROM signals WHERE status=? ORDER BY created_ts DESC LIMIT ?",
                (str(status), int(max(1, limit))),
            ).fetchall()
            return {(str(r[0]).upper(), str(r[1]).lower(), int(r[2])) for r in rows if r[2] is not None}

    def check_3057_already_fired(
        self,
        sym: str,
        delta_sym: str | None,
        confirm_bar_ts: int,
        *,
        db_3057: Path = TERMINAL_3057_DB,
        delta_state_3057: Path = DELTA_3057_STATE,
    ) -> str | None:
        """Prevent double-firing the exact same 30m signal across :3057 and :3058."""
        if delta_sym and delta_state_3057.exists():
            try:
                st = json.loads(delta_state_3057.read_text(encoding="utf-8"))
                last_ts = int((st.get("last_signals") or {}).get(delta_sym) or 0)
                if abs(last_ts - int(confirm_bar_ts)) <= 1800:
                    return f"3057_DELTA_ALREADY_FIRED({delta_sym}@{last_ts})"
            except Exception:
                pass
        if db_3057.exists():
            try:
                con = sqlite3.connect(f"file:{db_3057}?mode=ro", uri=True, timeout=1.0)
                try:
                    row = con.execute(
                        "SELECT id, mode, status FROM trades "
                        "WHERE sym = ? AND status IN ('LIVE_OPEN', 'OPEN') "
                        "AND ABS(COALESCE(confirm_bar_at, 0) - ?) <= 3600 LIMIT 1",
                        (sym.upper(), int(confirm_bar_ts)),
                    ).fetchone()
                    if row:
                        return f"3057_MT5_ALREADY_OPEN(id={row[0]})"
                finally:
                    con.close()
            except Exception:
                pass
        return None

    def open_trade(
        self,
        *,
        signal_key: str,
        sym: str,
        side: str,
        venue: str,
        mode: str,
        entry_px: float,
        sl_px: float,
        tp_px: float,
        risk_usd: float,
        opened_ts: int | None = None,
        venue_pos_id: str | None = None,
        sl_order_id: str | None = None,
        tp_order_id: str | None = None,
        trail_phase: str = "INITIAL",
        server_sl: float | None = None,
        entry_spread: float = 0.0,
        entry_sp_bps: float = 0.0,
        sl_armed_tick_msc: int = 0,
        bos_tf: str | None = None,
        bos_bars: float | None = None,
        risk_pct: float | None = None,
        cost_r: float | None = None,
        btc_r24h: float | None = None,
        btc_de233: float | None = None,
        size_mult: float = 1.0,
        filter_tags: str | None = None,
        mkt_imb_24h: float | None = None,
        opened_bar_ts: int = 0,
        arrival_px: float | None = None,
        initial_sl: float | None = None,
    ) -> bool:
        now_i = int(time.time() if opened_ts is None else opened_ts)
        arr_v = float(entry_px if arrival_px is None else arrival_px)
        isl_v = float(sl_px if initial_sl is None else initial_sl)
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO trades("
                "signal_key, sym, side, venue, mode, entry_px, sl_orig, sl_cur, tp_px, risk_usd, max_r, status, opened_ts, "
                "venue_pos_id, sl_order_id, tp_order_id, trail_phase, last_sync_ts, "
                "server_sl, entry_spread, entry_sp_bps, sl_armed_tick_msc, "
                "bos_tf, bos_bars, risk_pct, cost_r, btc_r24h, btc_de233, size_mult, filter_tags, mkt_imb_24h, "
                "arrival_px, initial_sl, opened_bar_ts"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 'OPEN', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    signal_key, sym, side, venue, mode, entry_px, sl_px, sl_px, tp_px, risk_usd, now_i,
                    venue_pos_id, sl_order_id, tp_order_id, trail_phase, now_i,
                    server_sl, float(entry_spread), float(entry_sp_bps), int(sl_armed_tick_msc),
                    bos_tf, bos_bars, risk_pct, cost_r, btc_r24h, btc_de233, float(size_mult), filter_tags, mkt_imb_24h,
                    arr_v, isl_v, int(opened_bar_ts),
                ),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def get_open_live_trades(self, venue: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if venue:
                rows = self._conn.execute(
                    "SELECT * FROM trades WHERE status = 'OPEN' AND mode = 'LIVE' AND venue = ? ORDER BY id",
                    (venue,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM trades WHERE status = 'OPEN' AND mode = 'LIVE' ORDER BY id"
                ).fetchall()
            return [dict(r) for r in rows]

    def get_orphan_open_trades(self, active_syms: set[str] | frozenset[str]) -> list[dict[str, Any]]:
        """Return any OPEN trade whose symbol is outside the active terminal universe."""
        allowed = {str(s).upper() for s in active_syms}
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, venue, mode, sym, side, risk_usd FROM trades WHERE status = 'OPEN' ORDER BY id"
            ).fetchall()
            return [dict(r) for r in rows if str(r["sym"]).upper() not in allowed]

    def update_live_trade_state(self, trade_id: int, **fields: Any) -> None:
        clean = {k: v for k, v in fields.items() if k in _LIVE_TRADE_FIELDS}
        if not clean:
            return
        cols = ", ".join(f"{k}=?" for k in clean)
        vals = list(clean.values()) + [int(trade_id)]
        with self._lock:
            self._conn.execute(f"UPDATE trades SET {cols} WHERE id=?", vals)
            self._conn.commit()

    def close_trade(
        self,
        trade_id: int,
        *,
        exit_px: float | None,
        exit_reason: str,
        realized_r: float,
        realized_usd: float,
        trail_phase: str | None = None,
        closed_ts: int | None = None,
    ) -> None:
        now_i = int(time.time() if closed_ts is None else closed_ts)
        usd_val = float(realized_usd)
        usd_rnd = round(usd_val, 4 if abs(usd_val) < 1.0 else 2)
        with self._lock:
            if trail_phase is not None:
                self._conn.execute(
                    "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason=?, realized_r=?, realized_usd=?, "
                    "trail_phase=?, closed_ts=?, last_sync_ts=? WHERE id=?",
                    (exit_px, exit_reason, round(float(realized_r), 4), usd_rnd, trail_phase, now_i, now_i, int(trade_id)),
                )
            else:
                self._conn.execute(
                    "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason=?, realized_r=?, realized_usd=?, "
                    "closed_ts=?, last_sync_ts=? WHERE id=?",
                    (exit_px, exit_reason, round(float(realized_r), 4), usd_rnd, now_i, now_i, int(trade_id)),
                )
            self._conn.commit()

    def update_open_trades_step3(self, prices: dict[str, dict[str, float]], *, now_ts: int | None = None) -> int:
        """Advance CHAND_3.25ATR trailing (STEP_4R fallback if atr<=0; CT-Long BE@+1R + 12h time-stop) on open DRY trades using live OHLC."""
        updated = 0
        now_i = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            rows = self._conn.execute("SELECT * FROM trades WHERE status = 'OPEN' AND mode = 'DRY'").fetchall()
            for r in rows:
                px_info = prices.get(r["sym"])
                if not px_info:
                    continue
                is_ct = str(r["venue"] or "") == "CT_LONG_DRY"
                is_h4 = str(r["venue"] or "") == "H4_BIDIR_DRY"
                is_sp = str(r["venue"] or "") == "SP_EMA1597_DRY"
                is_brk4h = str(r["venue"] or "") == "BRK4H_DRY"
                is_vwap4h = str(r["venue"] or "") == "VWAP4H_DRY"
                is_vwap6h = str(r["venue"] or "") == "VWAP6H_DRY"
                is_tl4h = str(r["venue"] or "") == "TL4H_DRY"
                is_nest = str(r["venue"] or "") == "NEST4H1H_DRY"
                is_fib_gp = str(r["venue"] or "") == "FIB_GP_DRY"
                is_comm7 = str(r["venue"] or "") == "COMM7_DRY"
                is_pb_short = str(r["venue"] or "") == "PB_SHORT_DRY"
                is_btc_lag = str(r["venue"] or "") == "BTC_LAG_DRY"
                is_volexp = str(r["venue"] or "") == "VOLEXP_DRY"
                is_ray1d = str(r["venue"] or "") == "RAY1D_DRY"
                is_orb1230 = str(r["venue"] or "") == "ORB1230_DRY"
                is_ou_poc = str(r["venue"] or "") == "OU_POC_DRY"
                is_oi_trap = str(r["venue"] or "") == "OI_TRAP_DRY"
                bh, bl, last_c = float(px_info["high"]), float(px_info["low"]), float(px_info["close"])
                bar_ts = int(px_info.get("bar_ts") or 0)
                obs_ts = int(px_info.get("obs_ts") or 0)
                opened_b = int(r["opened_bar_ts"] or 0)
                last_eval_b = int(r["last_eval_bar_ts"] or 0)
                last_obs_sig = str(r["last_eval_obs"] or "")
                atr_val_obs = float(px_info.get("atr") or 0.0)
                obs_sig = f"{bh:.10g}|{bl:.10g}|{last_c:.10g}|{atr_val_obs:.8g}|{bar_ts}"
                ent = float(r["entry_px"])
                sl_orig = float(r["sl_orig"])
                sl_cur = float(r["sl_cur"])
                tp_px = float(r["tp_px"])
                risk = abs(ent - sl_orig)
                risk_usd = float(r["risk_usd"])
                if risk <= 1e-12:
                    continue
                is_s = r["side"] == "short"
                sgn = -1.0 if is_s else 1.0
                same_cum_obs = (bar_ts == 0 and obs_sig == last_obs_sig)
                pre_entry_bar = (
                    (bar_ts > 0 and opened_b > 0 and bar_ts <= opened_b)
                    or (obs_ts > 0 and obs_ts < int(r["opened_ts"] or 0))
                )
                repeat_bar = (bar_ts > 0 and bar_ts <= last_eval_b)
                if same_cum_obs:
                    # Identical cached OHLC snapshot repeated without price/bar movement -> timeouts only, never re-trigger SL/TP/trail
                    hit_sl = False
                    hit_tp = False
                    eval_hi = last_c
                    eval_lo = last_c
                    bar_fav_r = float(r["max_r"])
                elif pre_entry_bar or repeat_bar:
                    # Pre-entry candle or already-consumed bar interval: check live close/mark ONLY, never historical bar extremes
                    eval_hi = last_c
                    eval_lo = last_c
                    bar_fav_r = max(float(r["max_r"]), ((ent - last_c) if is_s else (last_c - ent)) / risk)
                    hit_sl = (last_c >= sl_cur) if is_s else (last_c <= sl_cur)
                    hit_tp = (last_c <= tp_px) if is_s else (last_c >= tp_px)
                else:
                    eval_hi = bh
                    eval_lo = bl
                    bar_fav_r = max(float(r["max_r"]), ((ent - bl) if is_s else (bh - ent)) / risk)
                    # Check SL first (conservative) against stop active at interval open
                    hit_sl = (bh >= sl_cur) if is_s else (bl <= sl_cur)
                    hit_tp = (bl <= tp_px) if is_s else (bh >= tp_px)
                if hit_sl:
                    # Fresh completed-bar gap through stop fills at open (parity with canonical_mtm_simulator);
                    # pre-entry/repeat bars and legacy callers without `open` keep sl_cur so pre-entry candle opens never leak.
                    raw_open = px_info.get("open")
                    if raw_open is not None and not same_cum_obs and not pre_entry_bar and not repeat_bar:
                        bar_open = float(raw_open)
                        exit_sl = max(sl_cur, bar_open) if is_s else min(sl_cur, bar_open)
                    else:
                        exit_sl = sl_cur
                    rr = ((exit_sl - ent) * sgn) / risk
                    rsn = "SL_HIT" if (is_s and sl_cur >= sl_orig) or ((not is_s) and sl_cur <= sl_orig) else "TRAIL_LOCK"
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason=?, max_r=?, realized_r=?, realized_usd=?, closed_ts=?, last_sync_ts=? WHERE id=?",
                        (exit_sl, rsn, round(max(bar_fav_r, rr), 4), round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if hit_tp:
                    rr = ((tp_px - ent) * sgn) / risk
                    tp_rsn = "CT_TP_2R_HIT" if is_ct else f"TP_{max(1, int(round(rr)))}R_HIT"
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason=?, max_r=?, realized_r=?, realized_usd=?, closed_ts=?, last_sync_ts=? WHERE id=?",
                        (tp_px, tp_rsn, round(max(bar_fav_r, rr), 4), round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_ct and (now_i - int(r["opened_ts"] or now_i)) >= CT_LONG_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='CT_TIME_12H', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_h4 and (now_i - int(r["opened_ts"] or now_i)) >= H4_BIDIR_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='H4_TIME_30D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_sp and (now_i - int(r["opened_ts"] or now_i)) >= SP_EMA1597_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='SP_TIME_5D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_brk4h and (now_i - int(r["opened_ts"] or now_i)) >= BRK4H_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='BRK4H_TIME_20D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_vwap4h and (now_i - int(r["opened_ts"] or now_i)) >= VWAP4H_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='VWAP4H_TIME_20D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_vwap6h and (now_i - int(r["opened_ts"] or now_i)) >= VWAP6H_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='VWAP6H_TIME_20D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_tl4h and (now_i - int(r["opened_ts"] or now_i)) >= TL4H_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='TL4H_TIME_20D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_nest and (now_i - int(r["opened_ts"] or now_i)) >= NEST4H1H_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='NEST4H1H_TIME_10D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_fib_gp and (now_i - int(r["opened_ts"] or now_i)) >= FIB_GP_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='FIB_GP_TIME_7D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_comm7 and (now_i - int(r["opened_ts"] or now_i)) >= COMM7_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='COMM7_TIME_10D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_pb_short and (now_i - int(r["opened_ts"] or now_i)) >= PB_SHORT_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='PB_SHORT_TIME_8D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_btc_lag and (now_i - int(r["opened_ts"] or now_i)) >= BTC_LAG_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='BTC_LAG_TIME_6D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_volexp and (now_i - int(r["opened_ts"] or now_i)) >= VOLEXP_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='VOLEXP_TIME_8D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_ray1d and (now_i - int(r["opened_ts"] or now_i)) >= RAY1D_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='RAY1D_TIME_96H', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_orb1230 and (now_i - int(r["opened_ts"] or now_i)) >= ORB1230_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='ORB1230_TIME_96H', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_ou_poc and (now_i - int(r["opened_ts"] or now_i)) >= OU_POC_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='OU_POC_TIME_10D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if is_oi_trap and (now_i - int(r["opened_ts"] or now_i)) >= OI_TRAP_MAX_HOLD_SEC:
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='OI_TRAP_TIME_8D', realized_r=?, realized_usd=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                fav_px = eval_lo if is_s else eval_hi
                fav_r = ((ent - fav_px) if is_s else (fav_px - ent)) / risk
                cur_max_r = max(float(r["max_r"]), fav_r)
                if (
                    is_nest
                    and (now_i - int(r["opened_ts"] or now_i)) >= NEST4H1H_EARLY_CUT_SEC
                    and cur_max_r < NEST4H1H_EARLY_CUT_MFE_R
                ):
                    rr = ((last_c - ent) * sgn) / risk
                    self._conn.execute(
                        "UPDATE trades SET status='CLOSED', exit_px=?, exit_reason='NEST4H1H_EARLY_CUT_24H', realized_r=?, realized_usd=?, max_r=?, trail_phase='CLOSED', closed_ts=?, last_sync_ts=? WHERE id=?",
                        (last_c, round(rr, 4), round(rr * risk_usd, 2), round(cur_max_r, 4), now_i, now_i, r["id"]),
                    )
                    updated += 1
                    continue
                if same_cum_obs or pre_entry_bar or repeat_bar:
                    new_sl, max_r, phase = sl_cur, cur_max_r, str(r["trail_phase"] or "INITIAL")
                elif is_brk4h or is_vwap4h or is_vwap6h or is_tl4h or is_nest or is_comm7 or is_pb_short or is_btc_lag or is_volexp or is_ou_poc or is_oi_trap:
                    new_sl = sl_cur
                    max_r = cur_max_r
                    phase = (
                        "FIXED_4R" if is_ou_poc
                        else ("FIXED_35R" if is_nest
                              else ("FIXED_25R" if (is_tl4h or is_pb_short)
                                    else ("FIXED_3R" if (is_vwap4h or is_comm7 or is_btc_lag or is_volexp or is_oi_trap) else "FIXED_2R")))
                    )
                elif is_ray1d:
                    new_sl, max_r, phase, _ = compute_chand_trail(
                        side=r["side"],
                        entry_px=ent,
                        sl_orig=sl_orig,
                        sl_cur=sl_cur,
                        fav_px=fav_px,
                        atr=px_info.get("atr"),
                        max_r_seen=float(r["max_r"]),
                        cur_px=last_c,
                        mult=2.5,
                        start_r=2.0,
                        floor_r=0.50,
                        pre_rungs=(),
                    )
                elif is_orb1230:
                    new_sl, max_r, phase, _ = compute_chand_trail(
                        side=r["side"],
                        entry_px=ent,
                        sl_orig=sl_orig,
                        sl_cur=sl_cur,
                        fav_px=fav_px,
                        atr=float(px_info.get("atr") or risk),
                        max_r_seen=float(r["max_r"]),
                        cur_px=last_c,
                        mult=2.5,
                        start_r=2.0,
                        floor_r=0.50,
                        pre_rungs=(),
                    )
                elif is_fib_gp:
                    new_sl, max_r, phase, _ = compute_chand_trail(
                        side=r["side"],
                        entry_px=ent,
                        sl_orig=sl_orig,
                        sl_cur=sl_cur,
                        fav_px=fav_px,
                        atr=px_info.get("atr_h4") or px_info.get("atr"),
                        max_r_seen=float(r["max_r"]),
                        cur_px=last_c,
                        mult=FIB_GP_TRAIL_ATR,
                        start_r=FIB_GP_TRAIL_AT,
                        floor_r=FIB_GP_FLOOR_R,
                        pre_rungs=(),
                        fund_bp_24h=px_info.get("fund_bp_24h"),
                        fund_age_s=px_info.get("fund_age_s"),
                    )
                elif is_ct:
                    new_sl, max_r, phase, _ = compute_ct_long_trail(
                        entry_px=ent,
                        sl_orig=sl_orig,
                        sl_cur=sl_cur,
                        fav_px=fav_px,
                        max_r_seen=float(r["max_r"]),
                        cur_px=last_c,
                    )
                elif is_sp:
                    new_sl, max_r, phase, _ = compute_chand_trail(
                        side=r["side"],
                        entry_px=ent,
                        sl_orig=sl_orig,
                        sl_cur=sl_cur,
                        fav_px=fav_px,
                        atr=px_info.get("atr"),
                        max_r_seen=float(r["max_r"]),
                        cur_px=last_c,
                        floor_r=SP_EMA1597_FLOOR_R,
                        pre_rungs=(),
                        fund_bp_24h=px_info.get("fund_bp_24h"),
                        fund_age_s=px_info.get("fund_age_s"),
                    )
                else:
                    live_atr = (px_info.get("atr_h4") or px_info.get("atr")) if is_h4 else px_info.get("atr")
                    if live_atr is not None and float(live_atr) > 0.0:
                        new_sl, max_r, phase, _ = compute_chand_trail(
                            side=r["side"],
                            entry_px=ent,
                            sl_orig=sl_orig,
                            sl_cur=sl_cur,
                            fav_px=fav_px,
                            atr=float(live_atr),
                            max_r_seen=float(r["max_r"]),
                            cur_px=last_c,
                            floor_r=0.25 if is_h4 else CHAND_FLOOR_R,
                            pre_rungs=(() if r["side"] == "long" else H4_SHORT_PRE_RUNGS) if is_h4 else CHAND_PRE_RUNGS,
                            fund_bp_24h=px_info.get("fund_bp_24h"),
                            fund_age_s=px_info.get("fund_age_s"),
                        )
                    else:
                        new_sl, max_r, phase, _ = compute_step4r_trail(
                            side=r["side"],
                            entry_px=ent,
                            sl_orig=sl_orig,
                            sl_cur=sl_cur,
                            fav_px=fav_px,
                            max_r_seen=float(r["max_r"]),
                            cur_px=None,
                        )
                cur_r = ((last_c - ent) * sgn) / risk
                cur_usd = cur_r * risk_usd
                old_phase = str(r["trail_phase"] or "INITIAL")
                new_bar_eval = max(last_eval_b, bar_ts) if bar_ts > 0 else last_eval_b
                if (
                    new_sl != sl_cur
                    or phase != old_phase
                    or abs(max_r - float(r["max_r"])) > 1e-6
                    or abs(cur_r - float(r["realized_r"])) > 1e-6
                    or obs_sig != last_obs_sig
                    or new_bar_eval != last_eval_b
                ):
                    self._conn.execute(
                        "UPDATE trades SET sl_cur=?, max_r=?, realized_r=?, realized_usd=?, trail_phase=?, last_sync_ts=?, last_eval_bar_ts=?, last_eval_obs=? WHERE id=?",
                        (new_sl, round(max_r, 4), round(cur_r, 4), round(cur_usd, 2), phase, now_i, new_bar_eval, obs_sig, r["id"]),
                    )
                    updated += 1
                else:
                    # R4: refresh last_sync_ts even when price/R is unchanged so live marks are never misflagged stale
                    self._conn.execute("UPDATE trades SET last_sync_ts=? WHERE id=?", (now_i, r["id"]))
                    updated += 1
            if updated:
                self._conn.commit()
        return updated

    def prune_old_events(self, keep: int = 5000) -> int:
        """Bound events table size to prevent unbounded DB/memory growth."""
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT ?)",
                (int(max(100, keep)),),
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    def has_open_trade_for_sym(self, sym: str, *, venue: str | None = None) -> bool:
        with self._lock:
            if venue:
                row = self._conn.execute(
                    "SELECT 1 FROM trades WHERE sym = ? AND venue = ? AND status = 'OPEN' LIMIT 1",
                    (sym.upper(), venue),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT 1 FROM trades WHERE sym = ? AND status = 'OPEN' LIMIT 1",
                    (sym.upper(),),
                ).fetchone()
            return row is not None

    def has_open_core_sym(self, sym: str, *, exclude_venue: str | None = None, venues_override: tuple[str, ...] | None = None) -> str | None:
        """Return venue name if sym already has an OPEN trade across core lanes or LIVE Delta/MT5."""
        base_venues = CORE9_PROP_VENUES if (venues_override is None and exclude_venue in CORE9_PROP_VENUES) else (venues_override or CORE_SHADOW_VENUES)
        all_venues = (*base_venues, "DELTA", "MT5_GUI")
        venues = tuple(v for v in all_venues if v != exclude_venue)
        if not venues:
            return None
        ph = ",".join("?" for _ in venues)
        with self._lock:
            row = self._conn.execute(
                f"SELECT venue FROM trades WHERE UPPER(sym) = ? AND status = 'OPEN' AND venue IN ({ph}) LIMIT 1",
                (sym.upper(), *venues),
            ).fetchone()
            return str(row[0]) if row else None

    def count_open_core_side(
        self,
        side: str,
        *,
        for_venue: str | None = None,
        venues_override: tuple[str, ...] | None = None,
    ) -> int:
        """Count distinct OPEN symbols across active core lanes and LIVE DELTA/MT5_GUI in the given direction."""
        base_venues = (
            CORE9_PROP_VENUES
            if (venues_override is None and for_venue in CORE9_PROP_VENUES)
            else (venues_override or CORE_SHADOW_VENUES)
        )
        all_venues = (*base_venues, "DELTA", "MT5_GUI")
        ph = ",".join("?" for _ in all_venues)
        with self._lock:
            row = self._conn.execute(
                f"SELECT COUNT(DISTINCT UPPER(sym)) FROM trades WHERE status = 'OPEN' AND LOWER(side) = ? AND venue IN ({ph})",
                (str(side).lower(), *all_venues),
            ).fetchone()
            return int(row[0] or 0)

    @staticmethod
    def is_trade_risk_free(row: Any) -> bool:
        """Delegate to pure core9_rules.is_stop_risk_free (single source of truth; ignores stale phase strings)."""
        try:
            return _c9r.is_stop_risk_free(row["side"], float(row["entry_px"]), float(row["sl_cur"]))
        except Exception:
            return False

    def _compute_paper_5k_snapshot_unlocked(
        self,
        *,
        now_ts: int | None = None,
        persist: bool = True,
        check_stale_marks: bool = False,
        in_tx: bool = False,
    ) -> dict[str, Any]:
        """Internal lock-held snapshot with R2 atomic rollover KV, R3 00:05 UTC balance reconstruction & R4 stale mark check."""
        now_i = int(time.time() if now_ts is None else now_ts)
        bar_4h_t0 = (now_i // 14400) * 14400

        def _kv_get(k: str, default: Any = None) -> Any:
            row = self._conn.execute("SELECT value_json FROM kv WHERE key = ?", (k,)).fetchone()
            if row is None:
                return default
            try:
                return json.loads(row[0])
            except Exception:
                return default

        kv_writes: dict[str, Any] = {}
        start_usd = float(_kv_get("paper_5k_start_usd", PAPER_5K_START_USD) or PAPER_5K_START_USD)
        since_ts = int(_kv_get("paper_5k_since_ts", 0) or 0)
        ph = ",".join("?" for _ in CORE9_PROP_VENUES)
        rows = self._conn.execute(
            f"SELECT sym, side, venue, entry_px, sl_orig, sl_cur, risk_usd, status, exit_reason, realized_usd, trail_phase, opened_ts, closed_ts, last_sync_ts "
            f"FROM trades WHERE venue IN ({ph}) AND opened_ts >= ?",
            (*CORE9_PROP_VENUES, since_ts),
        ).fetchall()

        day_key = datetime.fromtimestamp(max(0, now_i - 300), tz=timezone.utc).strftime("%Y-%m-%d")
        day_boundary_ts = int(datetime.strptime(day_key, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()) + 300

        closed_usd = 0.0
        pre_day_closed_usd = 0.0
        baseline_unknown = False
        open_usd = 0.0
        open_rows = []
        unresolved_mark_syms: list[str] = []
        bar_entries = 0
        for r in rows:
            er = str(r["exit_reason"] or "").upper()
            if er.startswith("CANCELLED") or er == "LIMIT_EXPIRED":
                continue
            if int(r["opened_ts"] or 0) >= bar_4h_t0:
                bar_entries += 1
            if r["status"] == "CLOSED":
                ru = float(r["realized_usd"] or 0.0)
                closed_usd += ru
                cts = int(r["closed_ts"] or 0)
                if cts <= 0:
                    baseline_unknown = True
                elif cts < day_boundary_ts:
                    pre_day_closed_usd += ru
            elif r["status"] == "OPEN":
                open_usd += float(r["realized_usd"] or 0.0)
                open_rows.append(r)
                if check_stale_marks:
                    mk_ts = max(int(r["opened_ts"] or 0), int(r["last_sync_ts"] or 0))
                    if (now_i - mk_ts) > PAPER_5K_MARK_STALE_SEC:
                        unresolved_mark_syms.append(str(r["sym"] or ""))

        bal = start_usd + closed_usd
        eq = bal + open_usd
        prev_peak = float(_kv_get("paper_5k_peak_usd", start_usd) or start_usd)
        peak = max(start_usd, prev_peak, eq)
        if persist and peak > prev_peak + 0.01:
            kv_writes["paper_5k_peak_usd"] = round(peak, 2)
        dd_pct = ((eq / peak) - 1.0) * 100.0 if peak > 0 else 0.0
        dd_shield = (dd_pct / 100.0) <= PAPER_5K_DD_SHIELD_PCT

        # R3: Reconstruct exact 00:05 UTC balance baseline from closed trade history (never post-loss restart bal!)
        reconstructed_bal = start_usd + pre_day_closed_usd
        day_open_bal = reconstructed_bal
        stored_day = str(_kv_get("paper_5k_day_key", "") or "")
        stored_d_bal = float(_kv_get("paper_5k_day_open_bal", 0.0) or 0.0)
        if persist and not baseline_unknown and (stored_day != day_key or abs(stored_d_bal - reconstructed_bal) > 0.01):
            kv_writes["paper_5k_day_key"] = day_key
            kv_writes["paper_5k_day_open_bal"] = round(reconstructed_bal, 2)
            kv_writes["paper_5k_day_open_eq"] = round(reconstructed_bal, 2)

        static_floor_usd = round(start_usd * (1.0 - PAPER_5K_STATIC_DD_PCT), 2)
        daily_floor_usd = round(day_open_bal * (1.0 - PAPER_5K_DAILY_LIM_PCT), 2)
        daily_dd_pct = ((eq / max(1.0, day_open_bal)) - 1.0) * 100.0
        total_dd_static_pct = ((eq / max(1.0, start_usd)) - 1.0) * 100.0
        daily_limit_usd = round(day_open_bal * PAPER_5K_DAILY_LIM_PCT, 2)
        total_limit_usd = round(start_usd * PAPER_5K_STATIC_DD_PCT, 2)
        daily_headroom_usd = max(0.0, eq - daily_floor_usd)
        static_headroom_usd = max(0.0, eq - static_floor_usd)

        # Persistent breach latch: static breach NEVER resets on daily rollover; daily breach latches for current UTC day
        static_breached = bool(_kv_get("paper_5k_static_breached", False))
        daily_breached_day = str(_kv_get("paper_5k_daily_breached_day", "") or "")
        breach_reason = str(_kv_get("paper_5k_breach_reason", "") or "")
        if eq <= static_floor_usd + 1e-9:
            static_breached = True
            if not breach_reason or not breach_reason.startswith("STATIC"):
                breach_reason = f"STATIC breach: eq ${eq:.2f} <= floor ${static_floor_usd:.2f}"
            if persist:
                kv_writes["paper_5k_static_breached"] = True
                kv_writes["paper_5k_breach_reason"] = breach_reason
        daily_breached = (daily_breached_day == day_key)
        if not baseline_unknown and eq <= daily_floor_usd + 1e-9:
            daily_breached = True
            d_rsn = f"DAILY breach ({day_key}): eq ${eq:.2f} <= floor ${daily_floor_usd:.2f} (bal0 ${day_open_bal:.2f})"
            if not breach_reason:
                breach_reason = d_rsn
            if persist:
                kv_writes["paper_5k_daily_breached_day"] = day_key
                if not static_breached:
                    kv_writes["paper_5k_breach_reason"] = d_rsn
        elif not static_breached and not daily_breached:
            breach_reason = ""

        # R2: Flush ALL KV mutations atomically in ONE transaction (never half-written day_key / baseline / latch!)
        if persist and kv_writes:
            if not in_tx:
                self._conn.execute("BEGIN IMMEDIATE")
            try:
                for k_w, v_w in kv_writes.items():
                    self._conn.execute(
                        "INSERT INTO kv(key, value_json, updated_ts) VALUES(?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_ts=excluded.updated_ts",
                        (k_w, json.dumps(v_w), now_i),
                    )
                if not in_tx:
                    self._conn.commit()
            except Exception:
                if not in_tx:
                    self._conn.rollback()
                raise

        p1_target_usd = round(start_usd * (1.0 + PAPER_5K_PHASE1_TGT_PCT), 2)
        p2_target_usd = round(start_usd * (1.0 + PAPER_5K_PHASE2_TGT_PCT), 2)

        recycled_cnt = 0
        active_cnt = 0
        active_heat_usd = 0.0
        short_risk_cnt = 0
        long_risk_cnt = 0
        for r in open_rows:
            if self.is_trade_risk_free(r):
                recycled_cnt += 1
            else:
                active_cnt += 1
                active_heat_usd += float(r["risk_usd"] or 0.0)
                if str(r["side"] or "").lower() == "short":
                    short_risk_cnt += 1
                else:
                    long_risk_cnt += 1

        open_cnt = len(open_rows)
        if open_cnt <= 1:
            booster = 1.50
        elif open_cnt <= 3:
            booster = 1.20
        elif open_cnt <= 6:
            booster = 1.00
        else:
            booster = 0.80

        max_heat_usd = max(0.0, eq) * PAPER_5K_MAX_HEAT_PCT
        active_heat_pct = (active_heat_usd / max(1.0, eq)) * 100.0
        next_risk_usd = min(
            max(1.0, eq) * PAPER_5K_BASE_UNIT_PCT * booster * (0.50 if dd_shield else 1.0),
            max(0.0, max_heat_usd - active_heat_usd),
            max(0.0, daily_headroom_usd - active_heat_usd),
            max(0.0, static_headroom_usd - active_heat_usd),
        )
        return {
            "start_usd": round(start_usd, 2),
            "balance_usd": round(bal, 2),
            "equity_usd": round(eq, 2),
            "peak_equity_usd": round(peak, 2),
            "return_pct": round(((eq / max(1.0, start_usd)) - 1.0) * 100.0, 2),
            "dd_pct": round(dd_pct, 2),
            "dd_shield_active": dd_shield,
            "open_cnt": len(open_rows),
            "recycled_be_cnt": recycled_cnt,
            "active_risk_cnt": active_cnt,
            "active_heat_usd": round(active_heat_usd, 2),
            "active_heat_pct": round(active_heat_pct, 2),
            "max_heat_pct": round(PAPER_5K_MAX_HEAT_PCT * 100.0, 1),
            "max_heat_usd": round(max_heat_usd, 2),
            "booster_mult": booster,
            "next_risk_usd": round(next_risk_usd, 2),
            "bar_entries_4h": bar_entries,
            "max_per_bar": PAPER_5K_MAX_PER_BAR,
            "max_dir": PAPER_5K_MAX_DIR,
            "max_crypto_dir": PAPER_5K_MAX_CRYPTO_DIR,
            "max_open": PAPER_5K_MAX_OPEN,
            "short_risk_cnt": short_risk_cnt,
            "long_risk_cnt": long_risk_cnt,
            "daily_limit_usd": daily_limit_usd,
            "total_limit_usd": total_limit_usd,
            "daily_open_eq_usd": round(day_open_bal, 2),
            "daily_open_bal_usd": round(day_open_bal, 2),
            "daily_floor_usd": daily_floor_usd,
            "daily_headroom_usd": round(daily_headroom_usd, 2),
            "static_headroom_usd": round(static_headroom_usd, 2),
            "daily_breached": daily_breached,
            "static_breached": static_breached,
            "baseline_unknown": baseline_unknown,
            "unresolved_mark_syms": sorted(set(unresolved_mark_syms)),
            "breach_reason": breach_reason,
            "daily_dd_pct": round(daily_dd_pct, 2),
            "daily_lim_pct": round(PAPER_5K_DAILY_LIM_PCT * 100.0, 1),
            "static_floor_usd": static_floor_usd,
            "static_dd_lim_pct": round(PAPER_5K_STATIC_DD_PCT * 100.0, 1),
            "total_dd_static_pct": round(total_dd_static_pct, 2),
            "phase1_target_usd": p1_target_usd,
            "phase2_target_usd": p2_target_usd,
            "base_unit_pct": round(PAPER_5K_BASE_UNIT_PCT * 100.0, 2),
            "batch_id": PAPER_5K_BATCH_ID,
            "prop_firm": PAPER_5K_PROP_FIRM,
            "asset_risk_mode": "STATIC_1.00X",
            "execution_mode": "CORE9_PROP_DRY_RUN",
            "core6_venues": list(CORE6_VENUES),
            "prop_venues": list(CORE9_PROP_VENUES),
            "prop_mults": dict(CORE9_PROP_MULTS),
            "allocation_model": "RISK_MULT_ONLY (signal-freq weighted; not target-budget enforced)",
            "demoted_venues": list(DEMOTED_SHADOW_VENUES),
        }

    def paper_5k_snapshot(
        self,
        *,
        now_ts: int | None = None,
        persist: bool = True,
        check_stale_marks: bool = False,
    ) -> dict[str, Any]:
        """Compute live $5,000 Core-9 prop-firm paper state with persistent CFT balance-baseline & breach tracking."""
        with self._lock:
            return self._compute_paper_5k_snapshot_unlocked(
                now_ts=now_ts, persist=persist, check_stale_marks=check_stale_marks, in_tx=False
            )

    def _eval_paper_admission(
        self,
        snap: dict[str, Any],
        venue: str,
        sym: str,
        side: str,
    ) -> tuple[float, float, str | None]:
        """Delegate admission directly to pure core9_rules.admit() (zero drift vs canonical simulator)."""
        all_v = (*CORE9_PROP_VENUES, "DELTA", "MT5_GUI")
        ph = ",".join("?" for _ in all_v)
        open_rows = self._conn.execute(
            f"SELECT UPPER(sym), venue, side, entry_px, sl_cur FROM trades WHERE status = 'OPEN' AND venue IN ({ph})",
            (*all_v,),
        ).fetchall()
        open_syms = {str(r[0]): str(r[1]) for r in open_rows}
        c_short = sum(1 for r in open_rows if r[1] != "COMM7_DRY" and str(r[2]).lower() in ("short", "sell") and not _c9r.is_stop_risk_free(r[2], float(r[3]), float(r[4])))
        c_long = sum(1 for r in open_rows if r[1] != "COMM7_DRY" and str(r[2]).lower() not in ("short", "sell") and not _c9r.is_stop_risk_free(r[2], float(r[3]), float(r[4])))
        cfg = _c9r.RulesConfig(
            start_usd=float(snap["start_usd"]),
            base_unit_pct=PAPER_5K_BASE_UNIT_PCT,
            max_heat_pct=PAPER_5K_MAX_HEAT_PCT,
            daily_lim_pct=PAPER_5K_DAILY_LIM_PCT,
            static_dd_pct=PAPER_5K_STATIC_DD_PCT,
            max_per_bar=PAPER_5K_MAX_PER_BAR,
            max_dir=PAPER_5K_MAX_DIR,
            max_crypto_dir=PAPER_5K_MAX_CRYPTO_DIR,
            max_open=PAPER_5K_MAX_OPEN,
            dd_shield_pct=PAPER_5K_DD_SHIELD_PCT,
            mark_stale_sec=PAPER_5K_MARK_STALE_SEC,
            lane_mults=dict(CORE9_PROP_MULTS),
            allowed_venues=CORE9_PROP_VENUES,
        )
        pstate = _c9r.PaperState(
            balance_usd=float(snap["balance_usd"]),
            equity_usd=float(snap["equity_usd"]),
            peak_equity_usd=float(snap["peak_equity_usd"]),
            day_key=str(self.get_kv("paper_5k_day_key", "") or ""),
            day_open_ref_usd=float(snap["daily_open_bal_usd"]),
            daily_breached=bool(snap["daily_breached"]),
            static_breached=bool(snap["static_breached"]),
            breach_reason=str(snap["breach_reason"]),
            open_cnt=int(snap["open_cnt"]),
            active_risk_cnt=int(snap["active_risk_cnt"]),
            active_heat_usd=float(snap["active_heat_usd"]),
            short_risk_cnt=int(snap["short_risk_cnt"]),
            long_risk_cnt=int(snap["long_risk_cnt"]),
            crypto_short_cnt=c_short,
            crypto_long_cnt=c_long,
            bar_entries_4h=int(snap["bar_entries_4h"]),
            open_syms=open_syms,
            baseline_unknown=bool(snap.get("baseline_unknown")),
            unresolved_mark_syms=tuple(snap.get("unresolved_mark_syms") or ()),
        )
        return _c9r.admit(pstate, _c9r.AdmitIntent(venue=venue, sym=sym, side=side, is_crypto=(venue != "COMM7_DRY")), cfg)

    def allocate_core6_paper_risk(
        self,
        venue: str,
        sym: str,
        side: str,
        *,
        now_ts: int | None = None,
        check_stale_marks: bool = False,
    ) -> tuple[float, float, str | None]:
        """Compute dynamic $5K Core-9 prop-firm risk_usd (read/preview helper; prefer admit_and_open_paper_trade for atomic writes)."""
        if venue not in CORE9_PROP_VENUES:
            return 15.0, 1.0, None
        with self._lock:
            snap = self._compute_paper_5k_snapshot_unlocked(
                now_ts=now_ts, persist=True, check_stale_marks=check_stale_marks, in_tx=False
            )
            return self._eval_paper_admission(snap, venue, sym, side)

    def admit_and_open_paper_trade(
        self,
        *,
        signal_key: str,
        venue: str,
        sym: str,
        side: str,
        entry_px: float,
        sl_px: float,
        tp_px: float,
        bos_tf: str = "4h",
        now_ts: int | None = None,
        check_stale_marks: bool = True,
        opened_bar_ts: int = 0,
    ) -> tuple[bool, float, float, str | None]:
        """R1: Atomically check caps/breaches/dedup AND insert the DRY trade inside ONE BEGIN IMMEDIATE transaction."""
        now_i = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                snap = self._compute_paper_5k_snapshot_unlocked(
                    now_ts=now_i, persist=True, check_stale_marks=check_stale_marks, in_tx=True
                )
                alloc_usd, tot_mult, veto = self._eval_paper_admission(snap, venue, sym, side)
                if veto:
                    self._conn.commit()
                    return False, 0.0, 0.0, veto
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO trades("
                    "signal_key, sym, side, venue, mode, entry_px, sl_orig, sl_cur, tp_px, risk_usd, max_r, status, opened_ts, "
                    "trail_phase, last_sync_ts, bos_tf, size_mult, arrival_px, initial_sl, opened_bar_ts"
                    ") VALUES(?, ?, ?, ?, 'DRY', ?, ?, ?, ?, ?, 0.0, 'OPEN', ?, 'INITIAL', ?, ?, ?, ?, ?, ?)",
                    (signal_key, sym.upper(), side.lower(), venue, entry_px, sl_px, sl_px, tp_px, alloc_usd, now_i, now_i, bos_tf, tot_mult, float(entry_px), float(sl_px), int(opened_bar_ts)),
                )
                inserted = (cur.rowcount or 0) > 0
                self._conn.commit()
                if not inserted:
                    return False, 0.0, 0.0, f"Duplicate signal_key ({signal_key})"
                return True, alloc_usd, tot_mult, None
            except Exception:
                self._conn.rollback()
                raise

    def _count_open_venue(self, venue: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM trades WHERE status = 'OPEN' AND venue = ?",
                (venue,),
            ).fetchone()
            return int(row[0] or 0)

    def count_open_ct_long(self) -> int:
        return self._count_open_venue("CT_LONG_DRY")

    def count_open_fund_z(self) -> int:
        return self._count_open_venue("FUND_Z_DRY")

    def count_open_h4_bidir(self) -> int:
        return self._count_open_venue("H4_BIDIR_DRY")

    def count_open_perpdisc(self) -> int:
        return self._count_open_venue("PERPDISC_DRY")

    def count_open_sp_ema1597(self) -> int:
        return self._count_open_venue("SP_EMA1597_DRY")

    def count_open_brk4h(self) -> int:
        return self._count_open_venue("BRK4H_DRY")

    def count_open_vwap4h(self) -> int:
        return self._count_open_venue("VWAP4H_DRY")

    def count_open_vwap6h(self) -> int:
        return self._count_open_venue("VWAP6H_DRY")

    def count_open_tl4h(self) -> int:
        return self._count_open_venue("TL4H_DRY")

    def count_open_nest4h1h(self) -> int:
        return self._count_open_venue("NEST4H1H_DRY")

    def count_open_fib_gp(self) -> int:
        return self._count_open_venue("FIB_GP_DRY")

    def count_open_comm7(self) -> int:
        return self._count_open_venue("COMM7_DRY")

    def count_open_pb_short(self) -> int:
        return self._count_open_venue("PB_SHORT_DRY")

    def count_open_btc_lag(self) -> int:
        return self._count_open_venue("BTC_LAG_DRY")

    def count_open_volexp(self) -> int:
        return self._count_open_venue("VOLEXP_DRY")

    def count_open_ray1d(self) -> int:
        return self._count_open_venue("RAY1D_DRY")

    def count_open_orb1230(self) -> int:
        return self._count_open_venue("ORB1230_DRY")

    def count_open_ou_poc(self) -> int:
        return self._count_open_venue("OU_POC_DRY")

    def count_open_oi_trap(self) -> int:
        return self._count_open_venue("OI_TRAP_DRY")

    def recent_ray1d_signal_syms(self, since_known_ts: int, until_known_ts: int) -> set[str]:
        """Return distinct confirmed `RAY1D_DRY` signal symbols whose known-close timestamp falls in `[since_known_ts, until_known_ts]`."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT UPPER(sym) FROM signals
                WHERE venue_plan='RAY1D_DRY'
                  AND (confirm_bar_ts + CASE WHEN signal_key LIKE 'RAY1D:REJ_15M_BOS:%' THEN 900 ELSE 1800 END) >= ?
                  AND (confirm_bar_ts + CASE WHEN signal_key LIKE 'RAY1D:REJ_15M_BOS:%' THEN 900 ELSE 1800 END) <= ?
                """,
                (int(since_known_ts), int(until_known_ts)),
            ).fetchall()
        return {str(r[0]) for r in rows if r and r[0]}

    def last_closed_loss_ts(self, sym: str, venue: str) -> int | None:
        """Return most recent closed realized_r <= 0 timestamp for (sym, venue), or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(closed_ts) FROM trades WHERE sym=? AND venue=? AND status='CLOSED' AND realized_r <= 0.0 AND COALESCE(exit_reason,'') NOT LIKE 'CANCELLED%' AND COALESCE(exit_reason,'') != 'LIMIT_EXPIRED'",
                (str(sym).upper(), str(venue)),
            ).fetchone()
        return int(row[0]) if (row and row[0] is not None) else None

    def snapshot_summary(self) -> dict[str, Any]:
        """Lightweight SQL-only summary for /api/status (avoids loading signals/trades/events rows)."""
        shdw_list = ",".join(f"'{v}'" for v in SHADOW_VENUES)
        with self._lock:
            sig_total = int(self._conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0])
            agg = self._conn.execute(
                f"""
                SELECT
                    SUM(CASE WHEN status='OPEN' AND venue NOT IN ({shdw_list}) THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue NOT IN ({shdw_list}) THEN risk_usd ELSE 0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue NOT IN ({shdw_list}) THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue NOT IN ({shdw_list}) THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='OPEN' AND mode='LIVE' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND mode='LIVE' THEN risk_usd ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND mode='LIVE' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND mode='LIVE' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='OPEN' AND mode='LIVE' AND trail_phase LIKE 'LOCK_%' THEN 1 ELSE 0 END),
                    SUM(CASE WHEN status='OPEN' AND mode='DRY' AND venue NOT IN ({shdw_list}) THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND mode='DRY' AND venue NOT IN ({shdw_list}) THEN risk_usd ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND mode='DRY' AND venue NOT IN ({shdw_list}) THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND mode='DRY' AND venue NOT IN ({shdw_list}) THEN realized_usd ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue NOT IN ({shdw_list}) THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue NOT IN ({shdw_list}) THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='OPEN' AND venue='CT_LONG_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='CT_LONG_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='CT_LONG_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='CLOSED' AND venue='CT_LONG_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='CT_LONG_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='CT_LONG_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    COUNT(DISTINCT CASE WHEN status='OPEN' AND mode='DRY' AND venue NOT IN ({shdw_list}) THEN sym END),
                    SUM(CASE WHEN status='OPEN' AND venue='FUND_Z_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='FUND_Z_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='FUND_Z_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='CLOSED' AND venue='FUND_Z_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='FUND_Z_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='FUND_Z_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='OPEN' AND venue='H4_BIDIR_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='H4_BIDIR_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='H4_BIDIR_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='CLOSED' AND venue='H4_BIDIR_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='H4_BIDIR_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='H4_BIDIR_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='OPEN' AND venue='PERPDISC_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='PERPDISC_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='PERPDISC_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='CLOSED' AND venue='PERPDISC_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='PERPDISC_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='PERPDISC_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='OPEN' AND venue='SP_EMA1597_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='SP_EMA1597_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='SP_EMA1597_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='CLOSED' AND venue='SP_EMA1597_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='SP_EMA1597_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='SP_EMA1597_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='OPEN' AND venue='BRK4H_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='BRK4H_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='BRK4H_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='CLOSED' AND venue='BRK4H_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='BRK4H_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='BRK4H_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='OPEN' AND venue='VWAP4H_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='VWAP4H_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='VWAP4H_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='CLOSED' AND venue='VWAP4H_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='VWAP4H_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='VWAP4H_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='OPEN' AND venue='VWAP6H_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='VWAP6H_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='VWAP6H_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='CLOSED' AND venue='VWAP6H_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='VWAP6H_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='VWAP6H_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='OPEN' AND venue='TL4H_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='TL4H_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='TL4H_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='CLOSED' AND venue='TL4H_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='TL4H_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='TL4H_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='OPEN' AND venue='NEST4H1H_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='NEST4H1H_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='NEST4H1H_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='CLOSED' AND venue='NEST4H1H_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='NEST4H1H_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='NEST4H1H_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='OPEN' AND venue='FIB_GP_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='FIB_GP_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='FIB_GP_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='CLOSED' AND venue='FIB_GP_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='FIB_GP_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='FIB_GP_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='OPEN' AND venue='COMM7_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='COMM7_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='OPEN' AND venue='COMM7_DRY' THEN realized_usd ELSE 0.0 END), 0.0),
                    SUM(CASE WHEN status='CLOSED' AND venue='COMM7_DRY' THEN 1 ELSE 0 END),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='COMM7_DRY' THEN realized_r ELSE 0.0 END), 0.0),
                    COALESCE(SUM(CASE WHEN status='CLOSED' AND venue='COMM7_DRY' THEN realized_usd ELSE 0.0 END), 0.0)
                FROM trades
                """
            ).fetchone()
            live_rows = self._conn.execute(
                "SELECT side, entry_px, sl_orig, sl_cur, risk_usd FROM trades WHERE status='OPEN' AND mode='LIVE'"
            ).fetchall()
        rem_risk = 0.0
        for lr in live_rows:
            ent, sl0, slc, ru = float(lr[1]), float(lr[2]), float(lr[3]), float(lr[4])
            r0 = abs(ent - sl0)
            if r0 <= 1e-12:
                rem_risk += ru
            else:
                sgn = -1.0 if str(lr[0]).lower() in ("short", "sell", "0") else 1.0
                # Positive when sl_cur is still on the loss side of entry; 0.0 once locked at/past BE
                rem_r = max(0.0, ((ent - slc) * sgn) / r0)
                rem_risk += rem_r * ru
        open_r = round(float(agg[2] or 0.0), 2)
        open_usd = round(float(agg[3] or 0.0), 2)
        closed_r = round(float(agg[13] or 0.0), 2)
        closed_usd = round(float(agg[14] or 0.0), 2)
        return {
            "open_count": int(agg[0] or 0),
            "open_risk_usd": round(float(agg[1] or 0.0), 2),
            "open_r": open_r,
            "open_usd": open_usd,
            "live_open_count": int(agg[4] or 0),
            "live_open_risk_usd": round(float(agg[5] or 0.0), 2),
            "live_remaining_risk_usd": round(rem_risk, 2),
            "live_open_r": round(float(agg[6] or 0.0), 2),
            "live_open_usd": round(float(agg[7] or 0.0), 2),
            "live_trailed_count": int(agg[8] or 0),
            "dry_open_count": int(agg[9] or 0),
            "dry_open_unique_syms": int(agg[21] or 0),
            "dry_open_risk_usd": round(float(agg[10] or 0.0), 2),
            "dry_open_r": round(float(agg[11] or 0.0), 2),
            "dry_open_usd": round(float(agg[12] or 0.0), 2),
            "closed_r": closed_r,
            "closed_usd": closed_usd,
            "total_r": round(open_r + closed_r, 2),
            "total_usd": round(open_usd + closed_usd, 2),
            "ct_long_open_count": int(agg[15] or 0),
            "ct_long_open_r": round(float(agg[16] or 0.0), 2),
            "ct_long_open_usd": round(float(agg[17] or 0.0), 2),
            "ct_long_closed_count": int(agg[18] or 0),
            "ct_long_closed_r": round(float(agg[19] or 0.0), 2),
            "ct_long_closed_usd": round(float(agg[20] or 0.0), 2),
            "fund_z_open_count": int(agg[22] or 0),
            "fund_z_open_r": round(float(agg[23] or 0.0), 2),
            "fund_z_open_usd": round(float(agg[24] or 0.0), 2),
            "fund_z_closed_count": int(agg[25] or 0),
            "fund_z_closed_r": round(float(agg[26] or 0.0), 2),
            "fund_z_closed_usd": round(float(agg[27] or 0.0), 2),
            "h4_bidir_open_count": int(agg[28] or 0),
            "h4_bidir_open_r": round(float(agg[29] or 0.0), 2),
            "h4_bidir_open_usd": round(float(agg[30] or 0.0), 2),
            "h4_bidir_closed_count": int(agg[31] or 0),
            "h4_bidir_closed_r": round(float(agg[32] or 0.0), 2),
            "h4_bidir_closed_usd": round(float(agg[33] or 0.0), 2),
            "perpdisc_open_count": int(agg[34] or 0),
            "perpdisc_open_r": round(float(agg[35] or 0.0), 2),
            "perpdisc_open_usd": round(float(agg[36] or 0.0), 2),
            "perpdisc_closed_count": int(agg[37] or 0),
            "perpdisc_closed_r": round(float(agg[38] or 0.0), 2),
            "perpdisc_closed_usd": round(float(agg[39] or 0.0), 2),
            "sp_ema1597_open_count": int(agg[40] or 0),
            "sp_ema1597_open_r": round(float(agg[41] or 0.0), 2),
            "sp_ema1597_open_usd": round(float(agg[42] or 0.0), 2),
            "sp_ema1597_closed_count": int(agg[43] or 0),
            "sp_ema1597_closed_r": round(float(agg[44] or 0.0), 2),
            "sp_ema1597_closed_usd": round(float(agg[45] or 0.0), 2),
            "brk4h_open_count": int(agg[46] or 0),
            "brk4h_open_r": round(float(agg[47] or 0.0), 2),
            "brk4h_open_usd": round(float(agg[48] or 0.0), 2),
            "brk4h_closed_count": int(agg[49] or 0),
            "brk4h_closed_r": round(float(agg[50] or 0.0), 2),
            "brk4h_closed_usd": round(float(agg[51] or 0.0), 2),
            "vwap4h_open_count": int(agg[52] or 0),
            "vwap4h_open_r": round(float(agg[53] or 0.0), 2),
            "vwap4h_open_usd": round(float(agg[54] or 0.0), 2),
            "vwap4h_closed_count": int(agg[55] or 0),
            "vwap4h_closed_r": round(float(agg[56] or 0.0), 2),
            "vwap4h_closed_usd": round(float(agg[57] or 0.0), 2),
            "vwap6h_open_count": int(agg[58] or 0),
            "vwap6h_open_r": round(float(agg[59] or 0.0), 2),
            "vwap6h_open_usd": round(float(agg[60] or 0.0), 2),
            "vwap6h_closed_count": int(agg[61] or 0),
            "vwap6h_closed_r": round(float(agg[62] or 0.0), 2),
            "vwap6h_closed_usd": round(float(agg[63] or 0.0), 2),
            "tl4h_open_count": int(agg[64] or 0),
            "tl4h_open_r": round(float(agg[65] or 0.0), 2),
            "tl4h_open_usd": round(float(agg[66] or 0.0), 2),
            "tl4h_closed_count": int(agg[67] or 0),
            "tl4h_closed_r": round(float(agg[68] or 0.0), 2),
            "tl4h_closed_usd": round(float(agg[69] or 0.0), 2),
            "nest4h1h_open_count": int(agg[70] or 0),
            "nest4h1h_open_r": round(float(agg[71] or 0.0), 2),
            "nest4h1h_open_usd": round(float(agg[72] or 0.0), 2),
            "nest4h1h_closed_count": int(agg[73] or 0),
            "nest4h1h_closed_r": round(float(agg[74] or 0.0), 2),
            "nest4h1h_closed_usd": round(float(agg[75] or 0.0), 2),
            "fib_gp_open_count": int(agg[76] or 0),
            "fib_gp_open_r": round(float(agg[77] or 0.0), 2),
            "fib_gp_open_usd": round(float(agg[78] or 0.0), 2),
            "fib_gp_closed_count": int(agg[79] or 0),
            "fib_gp_closed_r": round(float(agg[80] or 0.0), 2),
            "fib_gp_closed_usd": round(float(agg[81] or 0.0), 2),
            "comm7_open_count": int(agg[82] or 0),
            "comm7_open_r": round(float(agg[83] or 0.0), 2),
            "comm7_open_usd": round(float(agg[84] or 0.0), 2),
            "comm7_closed_count": int(agg[85] or 0),
            "comm7_closed_r": round(float(agg[86] or 0.0), 2),
            "comm7_closed_usd": round(float(agg[87] or 0.0), 2),
            "signals_total": sig_total,
        }

    def snapshot_live_ledger(self) -> dict[str, Any]:
        """Return reconciled flat R vs risk-weighted R across non-cancelled LIVE closed trades."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT risk_usd, realized_r, realized_usd, exit_px, exit_reason FROM trades WHERE mode='LIVE' AND status='CLOSED'"
            ).fetchall()
        funded = [
            r for r in rows
            if not (str(r["exit_reason"] or "").upper().startswith("CANCELLED") or str(r["exit_reason"] or "").upper() == "LIMIT_EXPIRED")
        ]
        tot_risk = sum(float(r["risk_usd"] or 0.0) for r in funded)
        tot_usd = sum(float(r["realized_usd"] or 0.0) for r in funded)
        tot_flat_r = sum(float(r["realized_r"] or 0.0) for r in funded)
        unrec = sum(1 for r in funded if r["exit_px"] is None)
        return {
            "n_funded": len(funded),
            "flat_r": round(tot_flat_r, 4),
            "weighted_r": round(tot_usd / tot_risk, 4) if tot_risk > 1e-9 else 0.0,
            "usd": round(tot_usd, 2),
            "risk_usd": round(tot_risk, 2),
            "unrec": unrec,
        }

    def snapshot_strategy_perf(self) -> dict[str, Any]:
        """Compute exact separated LIVE vs DRY/shadow strategy metrics and equity curves across all trades."""
        with self._lock:
            rows = [
                dict(r)
                for r in self._conn.execute(
                    "SELECT id, signal_key, sym, side, venue, mode, entry_px, sl_orig, sl_cur, tp_px, risk_usd, max_r, status, exit_px, exit_reason, realized_r, realized_usd, opened_ts, closed_ts, venue_pos_id, sl_order_id, trail_phase, server_sl FROM trades ORDER BY opened_ts ASC, id ASC"
                ).fetchall()
            ]

        def _is_void(r: dict[str, Any]) -> bool:
            er = str(r.get("exit_reason") or "").upper()
            return er.startswith("CANCELLED") or er in ("LIMIT_EXPIRED", "REPEG_ABORTED", "CLOSED_ON_VENUE_UNRECONCILED")

        def _calc_lane(key: str, label: str, mode_grp: str, subset: list[dict[str, Any]]) -> dict[str, Any]:
            opn = [r for r in subset if r.get("status") == "OPEN"]
            cls_all = [r for r in subset if r.get("status") == "CLOSED"]
            expired = [r for r in cls_all if _is_void(r)]
            cls = [r for r in cls_all if not _is_void(r)]
            cls_sorted = sorted(cls, key=lambda x: (int(x.get("closed_ts") or x.get("opened_ts") or 0), int(x.get("id") or 0)))

            wins = [r for r in cls if float(r.get("realized_r") or 0.0) > 0.0]
            losses = [r for r in cls if float(r.get("realized_r") or 0.0) < 0.0]
            gross_win = sum(float(r.get("realized_r") or 0.0) for r in wins)
            gross_loss = abs(sum(float(r.get("realized_r") or 0.0) for r in losses))
            pf = round(gross_win / gross_loss, 2) if gross_loss > 1e-9 else (99.0 if gross_win > 0 else 0.0)

            open_r = sum(float(r.get("realized_r") or 0.0) for r in opn)
            open_usd = sum(float(r.get("realized_usd") or 0.0) for r in opn)
            open_risk = sum(float(r.get("risk_usd") or 0.0) for r in opn)
            closed_r = sum(float(r.get("realized_r") or 0.0) for r in cls)
            closed_usd = sum(float(r.get("realized_usd") or 0.0) for r in cls)
            closed_risk = sum(float(r.get("risk_usd") or 0.0) for r in cls)

            cum = 0.0
            cum_usd = 0.0
            peak = 0.0
            mdd = 0.0
            curve: list[dict[str, Any]] = []
            rs: list[float] = []
            for r in cls_sorted:
                rv = float(r.get("realized_r") or 0.0)
                uv = float(r.get("realized_usd") or 0.0)
                rs.append(rv)
                cum += rv
                cum_usd += uv
                if cum > peak:
                    peak = cum
                dd = peak - cum
                if dd > mdd:
                    mdd = dd
                curve.append({
                    "ts": int(r.get("closed_ts") or r.get("opened_ts") or 0),
                    "sym": str(r.get("sym") or ""),
                    "r": round(cum, 3),
                    "usd": round(cum_usd, 2),
                    "dr": round(rv, 3),
                    "du": round(uv, 2),
                })

            gains_losses_ready = bool(wins and losses and gross_loss > 1e-9 and gross_win > 1e-9)
            qd_cvar_r: float | None = None
            qd_sortino: float | None = None
            qd_psr_pct: float | None = None
            qd_half_kelly_pct: float | None = None
            if _qrisk is not None and len(rs) >= 2:
                try:
                    cv = float(_qrisk.cvar(rs, 0.05))
                    if math.isfinite(cv):
                        qd_cvar_r = round(cv, 2)
                except Exception:
                    pass
                if len(rs) >= 5:
                    mean_r = sum(rs) / len(rs)
                    var_r = sum((x - mean_r) ** 2 for x in rs) / len(rs)
                    if var_r > 1e-12:
                        try:
                            psr = float(_qrisk.probabilistic_sharpe(rs, sr_benchmark=0.0))
                            if math.isfinite(psr):
                                qd_psr_pct = round(max(0.0, min(100.0, psr * 100.0)), 1)
                        except Exception:
                            pass
                    if any(x < 0.0 for x in rs):
                        try:
                            so = float(_qrisk.sortino(rs, periods=1))
                            if math.isfinite(so):
                                qd_sortino = round(so, 2)
                        except Exception:
                            pass
            if _qsize is not None and gains_losses_ready:
                try:
                    wr_f = len(wins) / len(cls)
                    payoff = (gross_win / len(wins)) / (gross_loss / len(losses))
                    if payoff > 0.0:
                        hk = float(_qsize.fractional_kelly(_qsize.kelly_binary(wr_f, payoff), 0.5))
                        if math.isfinite(hk):
                            qd_half_kelly_pct = round(hk * 100.0, 1)
                except Exception:
                    pass

            return {
                "key": key,
                "label": label,
                "group": mode_grp,
                "open_cnt": len(opn),
                "closed_cnt": len(cls),
                "expired_cnt": len(expired),
                "wins": len(wins),
                "losses": len(losses),
                "wr_pct": round((len(wins) / len(cls)) * 100.0, 1) if cls else 0.0,
                "open_r": round(open_r, 2),
                "open_usd": round(open_usd, 2),
                "open_risk_usd": round(open_risk, 2),
                "closed_r": round(closed_r, 2),
                "closed_usd": round(closed_usd, 2),
                "closed_risk_usd": round(closed_risk, 2),
                "total_r": round(open_r + closed_r, 2),
                "total_usd": round(open_usd + closed_usd, 2),
                "flat_r": round(closed_r, 2),
                "weighted_r": round(closed_usd / closed_risk, 2) if closed_risk > 1e-9 else 0.0,
                "avg_r": round(closed_r / len(cls), 2) if cls else 0.0,
                "pf": pf,
                "mdd_r": round(mdd, 2),
                "best_r": round(max(rs), 2) if rs else 0.0,
                "worst_r": round(min(rs), 2) if rs else 0.0,
                "qd_psr_pct": qd_psr_pct,
                "qd_cvar_r": qd_cvar_r,
                "qd_sortino": qd_sortino,
                "qd_half_kelly_pct": qd_half_kelly_pct,
                "curve": curve,
            }

        live_all = [r for r in rows if r.get("mode") == "LIVE"]
        live_delta = [r for r in live_all if r.get("venue") == "DELTA"]
        live_mt5 = [r for r in live_all if r.get("venue") == "MT5_GUI"]
        dry_all = [r for r in rows if r.get("mode") == "DRY"]
        live_sp_linked = [r for r in live_all if "SP_EMA1597:" in str(r.get("signal_key") or "")]
        live_ray1d_linked = [r for r in live_all if any(tag in str(r.get("signal_key") or "") for tag in ("RAY1D:", "BOS5M:"))]
        dry_champ = [r for r in dry_all if r.get("venue") not in SHADOW_VENUES]
        dry_ct = [r for r in rows if r.get("venue") == "CT_LONG_DRY"]
        dry_fz = [r for r in rows if r.get("venue") == "FUND_Z_DRY"]
        dry_h4 = [r for r in rows if r.get("venue") == "H4_BIDIR_DRY"]
        dry_pd = [r for r in rows if r.get("venue") == "PERPDISC_DRY"]
        dry_sp = [r for r in rows if r.get("venue") == "SP_EMA1597_DRY"]
        dry_ray1d = [r for r in rows if r.get("venue") == "RAY1D_DRY"]
        dry_brk4h = [r for r in rows if r.get("venue") == "BRK4H_DRY"]
        dry_vwap4h = [r for r in rows if r.get("venue") == "VWAP4H_DRY"]
        dry_vwap6h = [r for r in rows if r.get("venue") == "VWAP6H_DRY"]
        dry_tl4h = [r for r in rows if r.get("venue") == "TL4H_DRY"]
        dry_nest = [r for r in rows if r.get("venue") == "NEST4H1H_DRY"]
        dry_fib_gp = [r for r in rows if r.get("venue") == "FIB_GP_DRY"]
        dry_comm7 = [r for r in rows if r.get("venue") == "COMM7_DRY"]
        dry_pb_short = [r for r in rows if r.get("venue") == "PB_SHORT_DRY"]
        dry_btc_lag = [r for r in rows if r.get("venue") == "BTC_LAG_DRY"]
        dry_volexp = [r for r in rows if r.get("venue") == "VOLEXP_DRY"]
        dry_orb1230 = [r for r in rows if r.get("venue") == "ORB1230_DRY"]
        dry_ou_poc = [r for r in rows if r.get("venue") == "OU_POC_DRY"]
        dry_oi_trap = [r for r in rows if r.get("venue") == "OI_TRAP_DRY"]

        def _with_live_link(base_obj: dict[str, Any], linked: list[dict[str, Any]]) -> dict[str, Any]:
            l_op = [r for r in linked if r.get("status") == "OPEN"]
            l_cl = [r for r in linked if r.get("status") == "CLOSED" and not _is_void(r)]
            base_obj["live_open_cnt"] = len(l_op)
            base_obj["live_closed_cnt"] = len(l_cl)
            base_obj["live_open_r"] = round(sum(float(r.get("realized_r") or 0.0) for r in l_op), 2)
            base_obj["live_closed_r"] = round(sum(float(r.get("realized_r") or 0.0) for r in l_cl), 2)
            base_obj["live_total_usd"] = round(sum(float(r.get("realized_usd") or 0.0) for r in (l_op + l_cl)), 2)
            return base_obj

        lanes = [
            _calc_lane("LIVE_TOTAL", "LIVE · Total", "LIVE", live_all),
            _calc_lane("LIVE_DELTA", "LIVE · Delta India", "LIVE", live_delta),
            _calc_lane("LIVE_MT5", "LIVE · MT5 GUI", "LIVE", live_mt5),
            _calc_lane("DRY_TOTAL", "DRY · Total (All Sim)", "DRY", dry_all),
            _calc_lane("DRY_CHAMP", "DRY · Champion C", "DRY", dry_champ),
            _with_live_link(_calc_lane("DRY_RAY1D", "0 · 1D-Ray F6_SYNC2 Bear", "DRY", dry_ray1d), live_ray1d_linked),
            _with_live_link(_calc_lane("DRY_SP", "1 · 30m Liq Trend", "DRY", dry_sp), live_sp_linked),
            _calc_lane("DRY_BRK4H", "2 · 4H Range Break", "DRY", dry_brk4h),
            _calc_lane("DRY_VWAP4H", "3 · 4H VWAP Break", "DRY", dry_vwap4h),
            _calc_lane("DRY_VWAP6H", "4 · 6H VWAP Break", "DRY", dry_vwap6h),
            _calc_lane("DRY_TL4H", "5 · 6H Line Break", "DRY", dry_tl4h),
            _calc_lane("DRY_NEST", "6 · Multi-TF Wedge", "DRY", dry_nest),
            _calc_lane("DRY_FIB_GP", "7 · 4H Fib Pullback", "DRY", dry_fib_gp),
            _calc_lane("DRY_COMM7", "8 · 4H Commodity Liq", "DRY", dry_comm7),
            _calc_lane("DRY_PB_SHORT", "9 · 4H Pullback Short", "DRY", dry_pb_short),
            _calc_lane("DRY_BTC_LAG", "10 · 4H BTC Catch-Up", "DRY", dry_btc_lag),
            _calc_lane("DRY_VOLEXP", "11 · 4H Vol Breakdown", "DRY", dry_volexp),
            _calc_lane("DRY_ORB1230", "12 · 30m Liq-ORB 8R Trail", "DRY", dry_orb1230),
            _calc_lane("DRY_H4", "DRY · H4-Bidir", "DRY", dry_h4),
            _calc_lane("DRY_PD", "DRY · PerpDisc", "DRY", dry_pd),
            _calc_lane("DRY_CT", "DRY · CT-Long", "DRY", dry_ct),
            _calc_lane("DRY_FZ", "DRY · FundZ", "DRY", dry_fz),
            _calc_lane("DRY_OU_POC", "DRY · OU-POC Bear", "DRY", dry_ou_poc),
            _calc_lane("DRY_OI_TRAP", "DRY · OI-Trap Above Mean", "DRY", dry_oi_trap),
        ]
        return {"lanes": {l["key"]: l for l in lanes}, "order": [l["key"] for l in lanes], "total_rows": len(rows)}

    def recent_logs(self, limit: int = 120) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (int(max(1, limit)),)).fetchall()]

    def snapshot_signals_trades(self, limit: int = 100) -> dict[str, Any]:
        lim = int(max(1, min(1000, limit)))
        with self._lock:
            sigs = [dict(r) for r in self._conn.execute("SELECT * FROM signals ORDER BY confirm_bar_ts DESC LIMIT ?", (min(lim, 200),)).fetchall()]
            trades = [dict(r) for r in self._conn.execute("SELECT * FROM trades ORDER BY opened_ts DESC, id DESC LIMIT ?", (lim,)).fetchall()]
        return {"signals": sigs, "trades": trades, "summary": self.snapshot_summary()}

    def snapshot_tables(self) -> dict[str, Any]:
        st = self.snapshot_signals_trades()
        return {"signals": st["signals"], "trades": st["trades"], "logs": self.recent_logs(120), "summary": st["summary"]}

    def close(self) -> None:
        with self._lock:
            self._conn.close()

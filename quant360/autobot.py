#!/usr/bin/env python3
"""
=========================================================================================
QUANT-360° UNIVERSAL SPOT + PERPETUAL FUTURES CVD AUTONOMOUS ENGINE (v2.3 PRODUCTION)
=========================================================================================
Remediated against all Initial Audit Blockers + Windows/MT5/Delta Live Production Fixes:
  1. [MICRO-RISK-01] `--clob-fixed-risk-usd` (e.g. `0.31` = Rs 25–30 INR) & Effective `R` Breaker:
       - Supports fixed USD per-slot CLOB risk (`--clob-fixed-risk-usd 0.31`, default `0.0` = `%`
         sizing) so micro Delta accounts (`$2.44`) are not starved to `size_contracts=0` by `1%`
         (`$0.0061/slot`), while keeping MT5 `#11808165` strictly segregated (`$4,711.40`).
       - Computes `delta_daily_pnl_r` against effective `target_slot_risk_usd` (preventing `+60.47R`
         distortions and false `-3.0R` circuit-breaker trips, and auto-clearing stale micro-unit trips).
  2. [MARGIN-ORD-02] Delta `available_balance` + `order_margin` + Resting `/v2/orders` Accounting:
       - `DeltaIndiaCLOBAdapter.reconcile_account()` reads `available_balance`, `order_margin`, and
         `position_margin` from `/v2/wallet/balances`, fetches open/pending orders (`/v2/orders`) so
         resting maker orders count toward slot/margin/risk headroom, and fails closed whenever
         `required_margin > available_balance * 0.90`.
  3. [SAFE-LEV-03] Liquidation-Safe Isolated Leverage (`1/lev - mm - 0.002 >= sl_pct * 1.15`):
       - Computes max safe integer isolated leverage per setup so `mark_price` SL triggers strictly
         BEFORE isolated liquidation, and sets leverage via `POST /v2/products/{id}/orders/leverage`
         (with `/v2/orders/leverage` fallback) BEFORE placing any Delta order (never leaving
         `ETHUSD` at `200x` or `LTCUSD`/`AVAXUSD` at `100x`).
  4. [ATOMIC-BRK-04] Atomic `post_only: true` GTC Maker Bracket Orders + Emergency Market Close:
       - Replaces taker `ioc` + separate post-fill SL in `_dispatch_live_delta_india_order` with
         atomic passive maker `post_only: True` GTC bracket orders (`bracket_stop_loss_price`,
         `bracket_take_profit_price`, `bracket_stop_trigger_method="mark_price"`), plus automatic
         emergency `close_position_market` if any SL verification/placement ever fails.
  5. [MT5-BASIS-05] `DEFAULT_FALLBACK_EQUITY_USD = 4711.40` & Live 24h `(MT5 Ask - Binance High)` SL Pad:
       - Updates fallback equity to `4711.40` and pads MT5 SHORT Stop-Losses by the live 24-hour
         maximum `(MT5 Ask - Binance High)` spread/basis offset (timestamp-aligned to UTC), resizing
         MT5 lots against the padded SL so dollar risk stays strictly `<= mt5_slot_risk_usd`.
  6. [CORE-v2.2] Retains `+14.92s` Delta clock-skew sync (`Date` + CloudFront `Age` + `expired_signature`
       retry), `.env` auto-loader, `:00:05 UTC` close-aligned daemon, `23:30–00:30` MT5 rollover &
       `XLMUSD` overnight swap veto, atomic SL ratchet, and zero synthetic padding.
=========================================================================================
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import email.utils
import hashlib
import hmac
import json
import logging
import math
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import numpy as np
import requests

# Optional Read-Only MetaTrader5 Bridge on Windows Host (per AUTHORITY.md §1)
try:
    import MetaTrader5 as mt5  # type: ignore
    HAS_LOCAL_MT5 = True
except ImportError:
    mt5 = None
    HAS_LOCAL_MT5 = False

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("Quant360CVD")

# ---------------------------------------------------------------------------
# Exact 40-Asset Universal Crypto Universe (Identical to cycle27_walk_forward_backtest.py)
# Format: (HL_Sym, Binance_Spot, Binance_UM_Perp, OKX_Base, Sector, Spot_Scale)
# ---------------------------------------------------------------------------
UNIVERSE_40: List[Tuple[str, str, str, str, str, float]] = [
    ("BTC", "BTCUSDT", "BTCUSDT", "BTC", "MAJORS", 1.0),
    ("ETH", "ETHUSDT", "ETHUSDT", "ETH", "MAJORS", 1.0),
    ("SOL", "SOLUSDT", "SOLUSDT", "SOL", "MAJORS", 1.0),
    ("BNB", "BNBUSDT", "BNBUSDT", "BNB", "MAJORS", 1.0),
    ("XRP", "XRPUSDT", "XRPUSDT", "XRP", "MAJORS", 1.0),
    ("DOGE", "DOGEUSDT", "DOGEUSDT", "DOGE", "LARGE_L1", 1.0),
    ("ADA", "ADAUSDT", "ADAUSDT", "ADA", "LARGE_L1", 1.0),
    ("AVAX", "AVAXUSDT", "AVAXUSDT", "AVAX", "LARGE_L1", 1.0),
    ("TRX", "TRXUSDT", "TRXUSDT", "TRX", "LARGE_L1", 1.0),
    ("DOT", "DOTUSDT", "DOTUSDT", "DOT", "LARGE_L1", 1.0),
    ("LINK", "LINKUSDT", "LINKUSDT", "LINK", "LARGE_L1", 1.0),
    ("LTC", "LTCUSDT", "LTCUSDT", "LTC", "LARGE_L1", 1.0),
    ("BCH", "BCHUSDT", "BCHUSDT", "BCH", "LARGE_L1", 1.0),
    ("NEAR", "NEARUSDT", "NEARUSDT", "NEAR", "LARGE_L1", 1.0),
    ("SUI", "SUIUSDT", "SUIUSDT", "SUI", "L1_L2_MODULAR", 1.0),
    ("APT", "APTUSDT", "APTUSDT", "APT", "L1_L2_MODULAR", 1.0),
    ("SEI", "SEIUSDT", "SEIUSDT", "SEI", "L1_L2_MODULAR", 1.0),
    ("TIA", "TIAUSDT", "TIAUSDT", "TIA", "L1_L2_MODULAR", 1.0),
    ("INJ", "INJUSDT", "INJUSDT", "INJ", "L1_L2_MODULAR", 1.0),
    ("HBAR", "HBARUSDT", "HBARUSDT", "HBAR", "L1_L2_MODULAR", 1.0),
    ("XLM", "XLMUSDT", "XLMUSDT", "XLM", "L1_L2_MODULAR", 1.0),
    ("ARB", "ARBUSDT", "ARBUSDT", "ARB", "L1_L2_MODULAR", 1.0),
    ("OP", "OPUSDT", "OPUSDT", "OP", "L1_L2_MODULAR", 1.0),
    ("UNI", "UNIUSDT", "UNIUSDT", "UNI", "DEFI_RWA", 1.0),
    ("AAVE", "AAVEUSDT", "AAVEUSDT", "AAVE", "DEFI_RWA", 1.0),
    ("LDO", "LDOUSDT", "LDOUSDT", "LDO", "DEFI_RWA", 1.0),
    ("CRV", "CRVUSDT", "CRVUSDT", "CRV", "DEFI_RWA", 1.0),
    ("ONDO", "ONDOUSDT", "ONDOUSDT", "ONDO", "DEFI_RWA", 1.0),
    ("PENDLE", "PENDLEUSDT", "PENDLEUSDT", "PENDLE", "DEFI_RWA", 1.0),
    ("ENA", "ENAUSDT", "ENAUSDT", "ENA", "DEFI_RWA", 1.0),
    ("TAO", "TAOUSDT", "TAOUSDT", "TAO", "AI_INFRA", 1.0),
    ("RENDER", "RENDERUSDT", "RENDERUSDT", "RENDER", "AI_INFRA", 1.0),
    ("FET", "FETUSDT", "FETUSDT", "FET", "AI_INFRA", 1.0),
    ("WLD", "WLDUSDT", "WLDUSDT", "WLD", "AI_INFRA", 1.0),
    ("ZRO", "ZROUSDT", "ZROUSDT", "ZRO", "AI_INFRA", 1.0),
    ("kPEPE", "PEPEUSDT", "1000PEPEUSDT", "PEPE", "MEME_HIGHBETA", 1000.0),
    ("WIF", "WIFUSDT", "WIFUSDT", "WIF", "MEME_HIGHBETA", 1.0),
    ("kBONK", "BONKUSDT", "1000BONKUSDT", "BONK", "MEME_HIGHBETA", 1000.0),
    ("kFLOKI", "FLOKIUSDT", "1000FLOKIUSDT", "FLOKI", "MEME_HIGHBETA", 1000.0),
    ("TRUMP", "TRUMPUSDT", "TRUMPUSDT", "TRUMP", "MEME_HIGHBETA", 1.0),
]

# ---------------------------------------------------------------------------
# FundedNext MT5 #11808165 Verified Symbol Catalog & Tradeable Whitelist
#   - SOLUSD, BNBUSD, DOGEUSD, LINKUSD, AVAXUSD, DOTUSD, UNIUSD, BCHUSD DO NOT EXIST!
#   - LTCUSD (280 bps), ADAUSD (255 bps), XRPUSD (84 bps) fail PIT-18 / cost efficiency!
#   - Strictly tradeable MT5 proposal whitelist: BTCUSD, ETHUSD, XLMUSD.
# ---------------------------------------------------------------------------
MT5_ACCOUNT_ID = 11808165
DEFAULT_FALLBACK_EQUITY_USD = 4711.40
DEFAULT_FALLBACK_BALANCE_USD = 4748.95

MT5_SUPPORTED_BASES: Dict[str, str] = {
    "BTC": "BTCUSD",
    "ETH": "ETHUSD",
    "XLM": "XLMUSD",
}

MT5_FUNDEDNEXT_SPECS: Dict[str, Dict[str, Any]] = {
    "BTC": {
        "mt5_sym": "BTCUSD", "exists": True, "whitelist": True, "cs": 1.0, "margin_rate": 1.00,
        "offline_spread_bps": 4.8,
        "offline_swap_long_pct_day": -0.055, "offline_swap_short_pct_day": -0.025,
    },
    "ETH": {
        "mt5_sym": "ETHUSD", "exists": True, "whitelist": True, "cs": 1.0, "margin_rate": 1.00,
        "offline_spread_bps": 14.5,
        "offline_swap_long_pct_day": -0.055, "offline_swap_short_pct_day": -0.025,
    },
    # Blocker #1 + Production Fix #5: Verified live on FundedNext #11808165 (`cs=100.0`, `16.6 bps`),
    # AND observed punitive `-$89.05` overnight swap on #11808165 -> offline carry baseline vetoes
    # overnight MT5 XLMUSD proposals unless live `mt5.symbol_info("XLMUSD")` confirms benign swap!
    "XLM": {
        "mt5_sym": "XLMUSD", "exists": True, "whitelist": True, "cs": 100.0, "margin_rate": 1.00,
        "offline_spread_bps": 16.6,
        "offline_swap_long_pct_day": -1.85, "offline_swap_short_pct_day": -1.85,
        "punitive_swap_note": "Observed -$89.05 overnight swap on #11808165; requires live swap carry verification",
    },
    # Existing on #11808165 but wide-spread / non-whitelisted (recorded transparently for audit):
    "XRP": {"mt5_sym": "XRPUSD", "exists": True, "whitelist": False, "cs": 100.0, "margin_rate": 1.00, "offline_spread_bps": 84.0},
    "ADA": {"mt5_sym": "ADAUSD", "exists": True, "whitelist": False, "cs": 100.0, "margin_rate": 1.00, "offline_spread_bps": 255.0},
    "LTC": {"mt5_sym": "LTCUSD", "exists": True, "whitelist": False, "cs": 1.0, "margin_rate": 1.00, "offline_spread_bps": 280.0},
}

DEFAULT_DELTA_INDIA_URL = "https://api.india.delta.exchange"
DEFAULT_CLOSE_ALIGN_OFFSET_SEC = 5.0     # Run close-aligned 1H daemon scans at :00:05 UTC
DEFAULT_MT5_ROLLOVER_WINDOW = "23:30-00:30"
DEFAULT_MT5_MAX_OVERNIGHT_SWAP_R = 0.20  # Max tolerated single-rollover negative carry as fraction of 1R slot risk
DEFAULT_MAKER_TTL_HOURS = 6.0            # Cancel stale unfilled post_only maker entry orders after 6h

MIN_ALIGNED_OHLC_BARS = 780     # Required for accurate 4H EMA 200 (span=800h)
MIN_ALIGNED_METRIC_BARS = 168   # Required for 120-bar causal Z-score + 8h/24h windows
DAILY_CIRCUIT_BREAKER_R = -3.0  # Halt new entries if daily realized + floating PnL <= -3.0R
PMC_MIN_THRESHOLD_PCT = 25.0    # Zero-mean bootstrap barrier probability gate


def compute_safe_delta_isolated_leverage(
    sl_frac: float,
    mm_frac: float,
    max_exchange_leverage: int = 100,
) -> int:
    """
    Production v2.3 Blocker #3: Computes maximum safe integer isolated leverage `lev >= 1`
    satisfying:
        (1.0 / lev) - mm_frac - 0.002 >= sl_frac * 1.15
    so the Stop-Loss (`mark_price`) ALWAYS triggers strictly BEFORE isolated liquidation
    (never leaving `ETHUSD` at `200x` or `LTCUSD`/`AVAXUSD` at `100x` with a 1%–1.5% SL).
    """
    denom = max(1e-6, max(0.0, float(sl_frac)) * 1.15 + max(0.0, float(mm_frac)) + 0.002)
    raw_max_lev = int(math.floor((1.0 / denom) + 1e-12))
    return max(1, min(int(max(1, max_exchange_leverage)), raw_max_lev))


# ---------------------------------------------------------------------------
# Production Fix #3, #4, #5 Helpers: `.env` Loader, `:00:05 UTC` Scheduler, & MT5 Swap Guard
# ---------------------------------------------------------------------------
def load_workspace_dotenv(extra_dirs: Optional[List[Path]] = None, log_loaded: bool = False) -> List[str]:
    """
    Production Fix #3: Cleanly parses workspace `.env` (`DELTA_API_KEY`, `DELTA_API_SECRET`,
    `HL_PRIVATE_KEY`, `HL_ACCOUNT_ADDRESS`, `DELTA_BASE_URL`, `QUANT360_*`, etc.) if not
    already populated in `os.environ`. Supports Windows UTF-8 BOM (`utf-8-sig`), `export `,
    single/double quotes, and inline `#` comments without overwriting existing env vars.
    """
    cand_files: List[Path] = [
        Path.cwd() / ".env",
        Path(__file__).resolve().parent / ".env",
        Path(__file__).resolve().parent.parent / ".env",
    ]
    if extra_dirs:
        for d in extra_dirs:
            try:
                rp = d.resolve()
                cand_files.append(rp / ".env")
                cand_files.append(rp.parent / ".env")
            except Exception:
                pass

    seen_paths: set[str] = set()
    loaded_keys: List[str] = []
    loaded_files: List[str] = []

    for fp in cand_files:
        fp_key = str(fp)
        if fp_key in seen_paths or not fp.is_file():
            continue
        seen_paths.add(fp_key)
        file_had_key = False
        try:
            for raw_line in fp.read_text(encoding="utf-8-sig").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export ") :].strip()
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                key = k.strip()
                if not key:
                    continue
                val = v.strip()
                if val and val[0] in ('"', "'"):
                    q_ch = val[0]
                    end_q = -1
                    esc = False
                    for idx_c in range(1, len(val)):
                        ch = val[idx_c]
                        if esc:
                            esc = False
                            continue
                        if ch == "\\":
                            esc = True
                            continue
                        if ch == q_ch:
                            end_q = idx_c
                            break
                    if end_q != -1:
                        val = val[1:end_q]
                else:
                    # Strip unquoted inline comment (`KEY=abc # comment`)
                    if " #" in val:
                        val = val.split(" #", 1)[0].strip()
                    elif "\t#" in val:
                        val = val.split("\t#", 1)[0].strip()
                if key not in os.environ or not os.environ[key].strip():
                    os.environ[key] = val
                    loaded_keys.append(key)
                    file_had_key = True
            if file_had_key:
                loaded_files.append(fp_key)
        except Exception as e:
            log.warning("Failed reading .env at %s: %s", fp, e)

    if log_loaded and loaded_keys:
        masked = []
        for k in loaded_keys:
            v = os.environ.get(k, "")
            if any(sec in k.upper() for sec in ("KEY", "SECRET", "TOKEN", "PASS")):
                masked.append(f"{k}=***{v[-4:]}" if len(v) > 4 else f"{k}=***")
            else:
                masked.append(f"{k}={v}")
        log.info("Auto-loaded %d env var(s) from %s: %s", len(loaded_keys), ", ".join(loaded_files), ", ".join(masked))
    return loaded_keys


# Load workspace `.env` immediately before CLI defaults & adapter initialization
_INITIAL_DOTENV_KEYS = load_workspace_dotenv(log_loaded=False)


def compute_next_1h_close_sleep_sec(
    now_epoch: Optional[float] = None, close_offset_sec: float = 5.0
) -> Tuple[float, str]:
    """
    Production Fix #4: Computes exact sleep seconds until the next `:00:05 UTC` hourly candle close
    so live `AUTO-PUNCH` signal evaluation never suffers mid-hour poll-delay degradation.
    """
    now = float(now_epoch if now_epoch is not None else time.time())
    off = max(0.0, float(close_offset_sec))
    base_hour = math.floor((now - off) / 3600.0) * 3600.0
    next_target = base_hour + 3600.0 + off
    sleep_s = max(0.5, next_target - now)
    next_utc_str = dt.datetime.fromtimestamp(next_target, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return sleep_s, next_utc_str


def _default_mt5_server_utc_offset_hours(utc_dt: dt.datetime) -> int:
    """
    FundedNext MT5 server timezone fallback (`EET/EEST`: UTC+3 during US DST, UTC+2 in winter)
    when live `mt5.symbol_info_tick` server epoch is unavailable. Override via `MT5_SERVER_UTC_OFFSET_HOURS`.
    """
    env_off = os.environ.get("MT5_SERVER_UTC_OFFSET_HOURS", "").strip()
    if env_off:
        try:
            return int(float(env_off))
        except ValueError:
            pass
    # US DST: 2nd Sunday in March 07:00 UTC -> 1st Sunday in November 06:00 UTC
    yr = utc_dt.year
    mar1 = dt.datetime(yr, 3, 1, tzinfo=dt.timezone.utc)
    dst_start = mar1 + dt.timedelta(days=(6 - mar1.weekday()) % 7 + 7, hours=7)
    nov1 = dt.datetime(yr, 11, 1, tzinfo=dt.timezone.utc)
    dst_end = nov1 + dt.timedelta(days=(6 - nov1.weekday()) % 7, hours=6)
    return 3 if (dst_start <= utc_dt < dst_end) else 2


def parse_hhmm_window(win_str: str) -> Tuple[int, int]:
    """Parses `'23:30-00:30'` into minutes-since-midnight `(1410, 30)`."""
    try:
        s_part, e_part = [p.strip() for p in win_str.split("-", 1)]
        sh, sm = [int(x) for x in s_part.split(":", 1)]
        eh, em = [int(x) for x in e_part.split(":", 1)]
        return (sh * 60 + sm) % 1440, (eh * 60 + em) % 1440
    except Exception:
        return 23 * 60 + 30, 30


def is_in_mt5_rollover_window(server_dt: dt.datetime, window_str: str = DEFAULT_MT5_ROLLOVER_WINDOW) -> bool:
    """Returns True if `server_dt` falls inside the rollover blackout window (supports midnight wrap)."""
    cur_min = server_dt.hour * 60 + server_dt.minute
    start_min, end_min = parse_hhmm_window(window_str)
    if start_min <= end_min:
        return start_min <= cur_min <= end_min
    return cur_min >= start_min or cur_min <= end_min


def estimate_mt5_overnight_swap_usd(
    mt5_q: Dict[str, Any],
    direction: str,
    entry_px: float,
    lots: float,
    server_dt: dt.datetime,
) -> Tuple[float, int, str]:
    """
    Production Fix #5: Estimates single-rollover overnight swap PnL in USD on MT5 (`<= 0` = cost,
    `> 0` = positive carry), accounting for `swap_mode` (`points`, `currency`, `interest %`, or
    offline `% notional` baseline) and triple-swap rollover weekday (`swap_rollover3days`).
    Returns `(est_overnight_swap_usd, rollover_mult, swap_source)`.
    """
    vol = max(0.0, float(lots))
    cs = max(0.0, float(mt5_q.get("cs") or 0.0))
    if vol <= 0 or cs <= 0 or entry_px <= 0:
        return 0.0, 1, "ZERO_VOLUME"

    is_long = direction.upper() == "LONG"
    # MT5 day-of-week: Sunday=0, Monday=1, ..., Wednesday=3, ..., Friday=5; Python weekday(): Mon=0..Sun=6
    mt5_dow = (server_dt.weekday() + 1) % 7
    triple_dow = int(mt5_q.get("swap_rollover3days", 3))
    mult = 3 if mt5_dow == triple_dow else 1

    swap_mode = mt5_q.get("swap_mode")
    raw_rate = mt5_q.get("swap_long" if is_long else "swap_short")
    point = float(mt5_q.get("point") or 0.0)

    if swap_mode is not None and raw_rate is not None:
        sm = int(swap_mode)
        rt = float(raw_rate)
        offline_pct = float(
            mt5_q.get("offline_swap_long_pct_day" if is_long else "offline_swap_short_pct_day", -0.05)
        )
        # Guard against brokers reporting `swap_mode=0` / `0.0` while levying punitive rollover carry (e.g. XLMUSD -$89.05)
        if sm == 0 or abs(rt) < 1e-12:
            if offline_pct <= -0.50:
                notional = entry_px * cs * vol
                return round(notional * (offline_pct / 100.0) * mult, 2), mult, "EMPIRICAL_PUNITIVE_SWAP_FLOOR"
            return 0.0, mult, "LIVE_MT5_SWAP_DISABLED"
        if sm == 1:  # SYMBOL_SWAP_MODE_POINTS
            pt = point if point > 0 else (0.00001 if entry_px < 2.0 else 0.01)
            one_day_usd = rt * pt * cs * vol
            return round(one_day_usd * mult, 2), mult, "LIVE_MT5_SWAP_POINTS"
        if sm == 2:  # SYMBOL_SWAP_MODE_CURRENCY_SYMBOL (base asset units per lot)
            one_day_usd = rt * entry_px * vol
            return round(one_day_usd * mult, 2), mult, "LIVE_MT5_SWAP_BASE_CCY"
        if sm in (3, 4):  # SYMBOL_SWAP_MODE_CURRENCY_MARGIN / CURRENCY_DEPOSIT (USD per lot)
            one_day_usd = rt * vol
            return round(one_day_usd * mult, 2), mult, "LIVE_MT5_SWAP_USD_CCY"
        if sm in (5, 6):  # SYMBOL_SWAP_MODE_INTEREST_* (annual % / 360)
            one_day_usd = (rt / 100.0 / 360.0) * entry_px * cs * vol
            return round(one_day_usd * mult, 2), mult, "LIVE_MT5_SWAP_INTEREST_PCT"
        if sm in (7, 8):  # Margin/Reopen percentage
            one_day_usd = (rt / 100.0 / 360.0) * entry_px * cs * vol
            return round(one_day_usd * mult, 2), mult, f"LIVE_MT5_SWAP_MODE_{sm}"

    # Offline conservative fallback (% of notional per day)
    pct_day = float(
        mt5_q.get("offline_swap_long_pct_day" if is_long else "offline_swap_short_pct_day", -0.05)
    )
    notional = entry_px * cs * vol
    one_day_usd = notional * (pct_day / 100.0)
    return round(one_day_usd * mult, 2), mult, "OFFLINE_CONSERVATIVE_SWAP_SPEC"


# ---------------------------------------------------------------------------
# Strictly Causal NaN-Aware Math Helpers (Zero Synthetic Padding)
# ---------------------------------------------------------------------------
def ema_1d(x: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (span + 1.0)
    out = np.full_like(x, np.nan, dtype=np.float64)
    valid_idx = np.flatnonzero(~np.isnan(x))
    if len(valid_idx) == 0:
        return out
    start = int(valid_idx[0])
    out[start] = x[start]
    for i in range(start + 1, len(x)):
        val = x[i] if not np.isnan(x[i]) else out[i - 1]
        out[i] = alpha * val + (1.0 - alpha) * out[i - 1]
    return out


def sum_win_nan_aware(x: np.ndarray, k: int) -> np.ndarray:
    """Returns rolling k-bar sum ONLY where all k trailing bars are valid (non-NaN)."""
    n = len(x)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < k:
        return out
    isnan = np.isnan(x).astype(np.int32)
    x0 = np.where(np.isnan(x), 0.0, x)
    cs = np.concatenate([[0.0], np.cumsum(x0)])
    cs_nan = np.concatenate([[0], np.cumsum(isnan)])
    nan_cnt = cs_nan[k:] - cs_nan[:-k]
    sums = cs[k:] - cs[:-k]
    out[k - 1 :] = np.where(nan_cnt == 0, sums, np.nan)
    return out


def zscore_nan_aware(x: np.ndarray, w: int = 120) -> Tuple[np.ndarray, int]:
    """
    Computes causal w-bar Z-score strictly over contiguous valid (non-NaN) windows.
    Returns `(z_array, valid_trailing_count)`. Never pads missing history!
    """
    n = len(x)
    z = np.full(n, np.nan, dtype=np.float64)
    # Measure contiguous valid tail
    bad = np.flatnonzero(np.isnan(x))
    valid_start = int(bad[-1] + 1) if len(bad) > 0 else 0
    valid_tail_len = n - valid_start
    if valid_tail_len < w:
        return z, valid_tail_len

    sub = x[valid_start:]
    cs = np.concatenate([[0.0], np.cumsum(sub)])
    cs2 = np.concatenate([[0.0], np.cumsum(sub * sub)])
    m = (cs[w:] - cs[:-w]) / w
    var = (cs2[w:] - cs2[:-w]) / w - m * m
    s = np.sqrt(np.maximum(var, 1e-12))
    z_sub = np.clip((sub[w - 1 :] - m) / s, -5.0, 5.0)
    z[valid_start + w - 1 :] = z_sub
    return z, valid_tail_len


def round_hl_price(px: float, sz_decimals: int) -> float:
    """Hyperliquid Perp tick rounding: <= 5 significant figures & <= (6 - szDecimals) decimals."""
    if px <= 0:
        return 0.0
    max_dec = max(0, 6 - sz_decimals)
    sig_5 = float(f"{px:.5g}")
    return round(sig_5, max_dec)


def _json_safe(obj: Any) -> Any:
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        return float(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def round_hl_size(sz: float, sz_decimals: int) -> float:
    if sz <= 0:
        return 0.0
    factor = 10 ** max(0, sz_decimals)
    return math.floor(sz * factor) / factor


def driftless_ig_and_zero_mean_mc(
    entry: float,
    target: float,
    stop: float,
    hourly_log_rets: np.ndarray,
    hi_exc: np.ndarray,
    lo_exc: np.ndarray,
    horizon_h: int = 44,
    n_paths: int = 2000,
) -> Tuple[float, float]:
    """
    Audit Rule 4 & Blocker #4:
      1. Driftless (mu = 0) First-Passage Barrier Probability P_IG.
      2. De-meaned Empirical Bootstrap P_MC incorporating intra-bar high/low excursions
         and conservative stop-first tie-breaking (`hit_tp < hit_sl`).
    """
    dist_tp = abs(math.log(max(target, 1e-12) / max(entry, 1e-12)))
    dist_sl = abs(math.log(max(stop, 1e-12) / max(entry, 1e-12)))
    if dist_tp + dist_sl <= 1e-12:
        return 0.0, 0.0

    sigma_h = float(np.std(hourly_log_rets)) if len(hourly_log_rets) > 10 else 0.012
    sigma_T = max(sigma_h * math.sqrt(horizon_h), 1e-6)
    p_cond = dist_sl / (dist_tp + dist_sl)
    p_reach_any = min(1.0, math.erfc(min(dist_tp, dist_sl) / (math.sqrt(2.0) * sigma_T)) + 0.35)
    p_ig = float(np.clip(p_cond * min(1.0, p_reach_any), 0.02, 0.95))

    if len(hourly_log_rets) < 30:
        return round(p_ig * 100.0, 1), 0.0

    demean = hourly_log_rets - float(np.mean(hourly_log_rets))
    rng = np.random.default_rng(int(abs(entry * 1e4 + target * 1e3)) % (2**31 - 1))
    idx = rng.integers(0, len(demean), size=(n_paths, horizon_h))
    cum_close = np.cumsum(demean[idx], axis=1)
    prev_close = np.zeros_like(cum_close)
    prev_close[:, 1:] = cum_close[:, :-1]
    path_hi = np.maximum(prev_close, cum_close) + hi_exc[idx]
    path_lo = np.minimum(prev_close, cum_close) - lo_exc[idx]

    steps = np.arange(horizon_h)[None, :]
    if target > entry:
        hit_tp = np.where(path_hi >= dist_tp, steps, 999999).min(axis=1)
        hit_sl = np.where(path_lo <= -dist_sl, steps, 999999).min(axis=1)
    else:
        hit_tp = np.where(path_lo <= -dist_tp, steps, 999999).min(axis=1)
        hit_sl = np.where(path_hi >= dist_sl, steps, 999999).min(axis=1)

    p_mc = float(np.mean((hit_tp < hit_sl) & (hit_tp < 999999)))
    return round(p_ig * 100.0, 1), round(p_mc * 100.0, 1)


# ---------------------------------------------------------------------------
# Persistent SQLite State & Bracket Tracking Manager
# ---------------------------------------------------------------------------
class PortfolioStateDB:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(db_path))
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS open_positions (
                sym TEXT PRIMARY KEY,
                venue TEXT NOT NULL,
                direction TEXT NOT NULL,
                engine TEXT NOT NULL,
                score REAL NOT NULL,
                entry_px REAL NOT NULL,
                sl_px REAL NOT NULL,
                tp1_px REAL NOT NULL,
                tp2_px REAL NOT NULL,
                tp3_px REAL NOT NULL,
                risk_dist REAL NOT NULL DEFAULT 0.0,
                risk_usd REAL NOT NULL,
                initial_units REAL NOT NULL DEFAULT 0.0,
                size_units REAL NOT NULL,
                ratchet_stage INTEGER NOT NULL DEFAULT 0,
                hl_sl_oid INTEGER,
                hl_tp1_oid INTEGER,
                hl_tp2_oid INTEGER,
                hl_tp3_oid INTEGER,
                opened_utc TEXT NOT NULL,
                status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS execution_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_utc TEXT NOT NULL,
                mode TEXT NOT NULL,
                sym TEXT NOT NULL,
                venue TEXT NOT NULL,
                action TEXT NOT NULL,
                score REAL NOT NULL,
                details_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS daily_circuit_breaker (
                utc_date TEXT PRIMARY KEY,
                tripped INTEGER NOT NULL,
                daily_pnl_usd REAL NOT NULL,
                daily_pnl_r REAL NOT NULL,
                reason TEXT NOT NULL,
                updated_utc TEXT NOT NULL
            );
            """
        )
        # Backward-compatible column migrations if upgrading an existing v1.0 DB
        existing_cols = {
            r[1] for r in self.conn.execute("PRAGMA table_info(open_positions)").fetchall()
        }
        migrations = [
            ("risk_dist", "ALTER TABLE open_positions ADD COLUMN risk_dist REAL NOT NULL DEFAULT 0.0"),
            ("initial_units", "ALTER TABLE open_positions ADD COLUMN initial_units REAL NOT NULL DEFAULT 0.0"),
            ("ratchet_stage", "ALTER TABLE open_positions ADD COLUMN ratchet_stage INTEGER NOT NULL DEFAULT 0"),
            ("hl_sl_oid", "ALTER TABLE open_positions ADD COLUMN hl_sl_oid INTEGER"),
            ("hl_tp1_oid", "ALTER TABLE open_positions ADD COLUMN hl_tp1_oid INTEGER"),
            ("hl_tp2_oid", "ALTER TABLE open_positions ADD COLUMN hl_tp2_oid INTEGER"),
            ("hl_tp3_oid", "ALTER TABLE open_positions ADD COLUMN hl_tp3_oid INTEGER"),
        ]
        for col_name, ddl in migrations:
            if col_name not in existing_cols:
                self.conn.execute(ddl)
        self.conn.commit()

    def get_open_positions(self) -> List[Dict[str, Any]]:
        cur = self.conn.execute("SELECT * FROM open_positions WHERE status='OPEN'")
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    def upsert_position(self, pos: Dict[str, Any]) -> None:
        self.conn.execute(
            """
            INSERT OR REPLACE INTO open_positions (
                sym, venue, direction, engine, score, entry_px, sl_px, tp1_px, tp2_px, tp3_px,
                risk_dist, risk_usd, initial_units, size_units, ratchet_stage,
                hl_sl_oid, hl_tp1_oid, hl_tp2_oid, hl_tp3_oid, opened_utc, status
            ) VALUES (
                :sym, :venue, :direction, :engine, :score, :entry_px, :sl_px, :tp1_px, :tp2_px, :tp3_px,
                :risk_dist, :risk_usd, :initial_units, :size_units, :ratchet_stage,
                :hl_sl_oid, :hl_tp1_oid, :hl_tp2_oid, :hl_tp3_oid, :opened_utc, :status
            )
            """,
            pos,
        )
        self.conn.commit()

    def update_position_status(self, sym: str, status: str) -> None:
        self.conn.execute("UPDATE open_positions SET status=? WHERE sym=?", (status, sym))
        self.conn.commit()

    def record_audit(self, mode: str, sym: str, venue: str, action: str, score: float, details: Dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO execution_audit_log (ts_utc, mode, sym, venue, action, score, details_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                mode, sym, venue, action, score, json.dumps(details),
            ),
        )
        self.conn.commit()

    def reset_circuit_breakers(self) -> None:
        self.conn.execute("DELETE FROM daily_circuit_breaker")
        self.conn.commit()

    def get_or_update_circuit_breaker(
        self,
        utc_date: str,
        daily_pnl_usd: float,
        daily_pnl_r: float,
        r_unit_usd: Optional[float] = None,
    ) -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT tripped, reason, daily_pnl_usd FROM daily_circuit_breaker WHERE utc_date=?", (utc_date,)
        ).fetchone()
        already_tripped = bool(row[0]) if row else False
        # Auto-heal stale false trips caused by micro `$0.0061` slot units once `target_slot_risk_usd` is configured:
        if already_tripped and r_unit_usd is not None and r_unit_usd > 0.0 and row is not None:
            prev_pnl_usd = float(row[2] or 0.0)
            if prev_pnl_usd > (DAILY_CIRCUIT_BREAKER_R * r_unit_usd) and daily_pnl_r > DAILY_CIRCUIT_BREAKER_R:
                already_tripped = False

        tripped = already_tripped or (daily_pnl_r <= DAILY_CIRCUIT_BREAKER_R)
        reason = (
            row[1] if (already_tripped and row is not None)
            else (
                f"Daily PnL {daily_pnl_r:+.2f}R (${daily_pnl_usd:+.2f}, 1R=${(r_unit_usd or 0.0):.4f}) breached {DAILY_CIRCUIT_BREAKER_R:.1f}R limit"
                if tripped
                else "ACTIVE_OK"
            )
        )
        self.conn.execute(
            """
            INSERT OR REPLACE INTO daily_circuit_breaker
            (utc_date, tripped, daily_pnl_usd, daily_pnl_r, reason, updated_utc)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                utc_date, int(tripped), round(daily_pnl_usd, 4), round(daily_pnl_r, 3), reason,
                dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
        self.conn.commit()
        return {
            "utc_date": utc_date,
            "tripped": tripped,
            "daily_pnl_usd": round(daily_pnl_usd, 4),
            "daily_pnl_r": round(daily_pnl_r, 3),
            "r_unit_usd": round(float(r_unit_usd or 0.0), 4),
            "reason": reason,
        }


def round_tick_price(px: float, tick_size: float) -> float:
    """Rounds a price cleanly to an arbitrary exchange tick quantum (e.g. Delta Exchange India)."""
    if px <= 0 or tick_size <= 0:
        return max(0.0, px)
    steps = round(px / tick_size)
    dec = max(0, int(round(-math.log10(tick_size))) + 2) if tick_size < 1.0 else 2
    return round(steps * tick_size, dec)


def _clean_fx_symbol(sym: str) -> str:
    """Strips common broker suffixes (.pro, .raw, .r, m, #) while preserving 6-char FX/crypto root."""
    base = str(sym or "").strip().split(".")[0].rstrip("#")
    if len(base) == 7 and base[-1].islower():
        base = base[:-1]
    return base.upper()


def _calc_mt5_risk_usd(
    mt5_mod: Any,
    symbol: str,
    is_buy: bool,
    volume: float,
    price_open: float,
    sl_px: float,
    price_current: float,
    sinfo: Optional[Any] = None,
) -> float:
    """
    Blocker #2: Converts MT5 position or pending-order SL risk to account USD accurately
    across BOTH USD-quoted symbols (BTCUSD, ETHUSD, XAUUSD) AND non-USD quote FX pairs
    (e.g. 0.01 USDJPY -> ~$3.11 USD instead of ¥500 = $500 deadlock!).
      1. Primary: Queries `mt5.order_calc_profit(ORDER_TYPE_BUY|SELL, symbol, vol, open, target)`.
         - If `sl_px > 0` and `pnl_at_sl >= 0` (SL already trailed into profit), risk is $0.00!
         - If `sl_px <= 0` (unprotected position), evaluates a conservative 2% adverse move.
      2. Deterministic Fallback (when `order_calc_profit` returns None or offline mock):
         - Divides quote-currency risk by `price_current` (or `price_open`) for `USD*` base pairs
           (`USDJPY`, `USDCAD`, `USDCHF`, etc.) or multiplies/divides via cross-currency rate.
    """
    vol = max(0.0, float(volume or 0.0))
    p_open = float(price_open or 0.0)
    p_cur = float(price_current or p_open or 0.0)
    sl = float(sl_px or 0.0)
    if vol <= 0 or p_open <= 0:
        return 0.0

    order_type = (
        getattr(mt5_mod, "ORDER_TYPE_BUY", 0) if is_buy else getattr(mt5_mod, "ORDER_TYPE_SELL", 1)
    )
    target_px = sl if sl > 0 else (p_cur * (0.98 if is_buy else 1.02))

    # 1. Primary: Native MT5 Account-Currency Profit Calculator
    if mt5_mod is not None and hasattr(mt5_mod, "order_calc_profit"):
        try:
            calc_pnl = mt5_mod.order_calc_profit(order_type, symbol, vol, p_open if sl > 0 else p_cur, target_px)
            if calc_pnl is not None and not math.isnan(float(calc_pnl)):
                # Positive calc_pnl at SL means stop is already locked in profit => $0 downside risk!
                return max(0.0, -float(calc_pnl)) if sl > 0 else abs(float(calc_pnl))
        except Exception:
            pass

    # 2. Deterministic Quote-to-USD Conversion Fallback
    cs = float(getattr(sinfo, "trade_contract_size", 0.0) or 0.0) if sinfo is not None else 0.0
    if cs <= 0:
        clean_s = _clean_fx_symbol(symbol)
        cs = 100000.0 if (len(clean_s) == 6 and clean_s.isalpha() and not clean_s.startswith(("BTC", "ETH", "XLM", "XRP", "ADA", "LTC", "SOL"))) else 1.0

    if sl > 0:
        signed_loss_quote = (p_open - sl) * vol * cs if is_buy else (sl - p_open) * vol * cs
        if signed_loss_quote <= 0:
            return 0.0
        raw_quote_risk = signed_loss_quote
    else:
        raw_quote_risk = p_cur * 0.02 * vol * cs

    ccy_profit = str(getattr(sinfo, "currency_profit", "") or "").upper() if sinfo is not None else ""
    clean_sym = _clean_fx_symbol(symbol)
    if not ccy_profit and len(clean_sym) == 6 and clean_sym.isalpha():
        ccy_profit = clean_sym[3:]

    if ccy_profit in ("", "USD", "USDT", "USDC") or clean_sym.endswith(("USD", "USDT")):
        return max(0.0, raw_quote_risk)

    # USD-base FX pair (USDJPY, USDCAD, USDCHF, USDMXN, etc.): Quote -> USD = / current_rate!
    if clean_sym.startswith("USD") and p_cur > 0:
        return max(0.0, raw_quote_risk / p_cur)

    # Cross-FX fallback (e.g. EURJPY, GBPJPY, EURGBP): query USD<ccy> or <ccy>USD tick if available
    if mt5_mod is not None and hasattr(mt5_mod, "symbol_info_tick") and ccy_profit:
        try:
            t_direct = mt5_mod.symbol_info_tick(f"{ccy_profit}USD")
            if t_direct and getattr(t_direct, "bid", 0) > 0:
                return max(0.0, raw_quote_risk * float(t_direct.bid))
            t_inv = mt5_mod.symbol_info_tick(f"USD{ccy_profit}")
            if t_inv and getattr(t_inv, "ask", 0) > 0:
                return max(0.0, raw_quote_risk / float(t_inv.ask))
        except Exception:
            pass

    if ccy_profit == "JPY":
        return max(0.0, raw_quote_risk / (p_cur if p_cur > 50.0 else 155.0))
    return max(0.0, raw_quote_risk)


# ---------------------------------------------------------------------------
# Blocker #6 + Production Fixes #2 & #3: Delta Exchange India CLOB Adapter
# ---------------------------------------------------------------------------
class DeltaIndiaCLOBAdapter:
    """
    Production V2 REST CLOB Execution & Reconciliation Adapter for Delta Exchange India
    (`https://api.india.delta.exchange`, FIU-IND registered).
    Includes:
      - Automatic `server_time_offset_sec` sync from `/v2/products` HTTP `Date` header AND
        Delta's `expired_signature` (`context.server_time`) response with one-shot retry.
      - Explicit logging & state surfacing of auth/IP-whitelist errors
        (`expired_signature`, `ip_not_whitelisted_for_api_key`, `invalid_api_key`).
    """

    def __init__(self, base_url: Optional[str] = None):
        self.base_url = (base_url or os.environ.get("DELTA_BASE_URL") or DEFAULT_DELTA_INDIA_URL).rstrip("/")
        self.api_key = os.environ.get("DELTA_API_KEY", "").strip()
        self.api_secret = os.environ.get("DELTA_API_SECRET", "").strip()
        self.sess = requests.Session()
        self.sess.headers.update({"User-Agent": "Quant360-AutoBot/2.2", "Accept": "application/json"})
        self.products_by_hl_sym: Dict[str, Dict[str, Any]] = {}
        self.all_products_by_delta_sym: Dict[str, Dict[str, Any]] = {}
        self.hl_sym_by_delta_sym: Dict[str, str] = {}
        self.server_time_offset_sec: float = 0.0
        self._time_synced: bool = False
        self._authoritative_time_synced: bool = False
        self.last_auth_error: Optional[str] = None
        self.last_auth_error_context: Dict[str, Any] = {}

    def refresh_credentials_from_env(self) -> None:
        self.base_url = (os.environ.get("DELTA_BASE_URL") or self.base_url or DEFAULT_DELTA_INDIA_URL).rstrip("/")
        self.api_key = os.environ.get("DELTA_API_KEY", "").strip()
        self.api_secret = os.environ.get("DELTA_API_SECRET", "").strip()

    @property
    def has_credentials(self) -> bool:
        return bool(self.api_key and self.api_secret)

    def _sync_offset_from_date_header(self, resp: Any, t_mid: Optional[float] = None, force: bool = False) -> bool:
        """
        Parses RFC-2822 HTTP `Date` + CloudFront `Age` headers to calibrate `server_time_offset_sec`.
        Adding `Age` eliminates the ~30s stale-timestamp trap on CloudFront cache hits!
        """
        if self._authoritative_time_synced and not force:
            return True
        try:
            hdrs = resp.headers if (hasattr(resp, "headers") and resp.headers) else {}
            date_hdr = hdrs.get("Date")
            if not date_hdr:
                return False
            srv_dt = email.utils.parsedate_to_datetime(date_hdr)
            if srv_dt.tzinfo is None:
                srv_dt = srv_dt.replace(tzinfo=dt.timezone.utc)
            age_sec = float(hdrs.get("Age") or 0.0)
            ref_local = float(t_mid if t_mid is not None else time.time())
            # Add CloudFront `Age` + 0.5s midpoint correction for 1-second HTTP Date truncation
            self.server_time_offset_sec = (srv_dt.timestamp() + age_sec + 0.5) - ref_local
            self._time_synced = True
            return True
        except Exception:
            return False

    def sync_server_time_offset(self, force: bool = False) -> float:
        """Proactively syncs `server_time_offset_sec` via cache-busted `/v2/settings?_ts=...` (CloudFront Miss)."""
        if self._time_synced and not force:
            return self.server_time_offset_sec
        try:
            cb_ts = str(int(time.time() * 1000))
            t0 = time.time()
            r = self.sess.get(f"{self.base_url}/v2/settings", params={"_ts": cb_ts}, timeout=8)
            if r.status_code != 200:
                t0 = time.time()
                r = self.sess.get(f"{self.base_url}/v2/products", params={"page_size": 1, "_ts": cb_ts}, timeout=8)
            t1 = time.time()
            if self._sync_offset_from_date_header(r, 0.5 * (t0 + t1), force=force):
                if abs(self.server_time_offset_sec) >= 2.0:
                    log.info(
                        "Delta India clock offset synced from uncached HTTP Date header: server_time_offset_sec=%+.2fs",
                        self.server_time_offset_sec,
                    )
        except Exception as e:
            log.warning("Delta India proactive time sync warning: %s", e)
        return self.server_time_offset_sec

    @staticmethod
    def _extract_error_info(data: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        err = data.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or "unknown_delta_error")
            ctx = err.get("context") if isinstance(err.get("context"), dict) else {}
            return code, ctx
        if err:
            return str(err), {}
        return f"http_status_{data.get('status_code', 'error')}", {"text": data.get("text", "")}

    def _signed_request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        payload: Optional[Dict[str, Any]] = None,
        _retry_on_skew: bool = True,
    ) -> Dict[str, Any]:
        if not self.has_credentials:
            return {"success": False, "error": {"code": "missing_delta_credentials", "context": {}}}
        if not self._time_synced:
            self.sync_server_time_offset()

        method_u = method.upper()
        q_str = ("?" + urlencode(params)) if params else ""
        body_str = json.dumps(payload, separators=(",", ":")) if payload is not None else ""
        ts = str(int(round(time.time() + self.server_time_offset_sec)))
        sig_payload = f"{method_u}{ts}{path}{q_str}{body_str}"
        sig = hmac.new(self.api_secret.encode("utf-8"), sig_payload.encode("utf-8"), hashlib.sha256).hexdigest()
        headers = {
            "api-key": self.api_key,
            "timestamp": ts,
            "signature": sig,
            "Content-Type": "application/json",
        }
        t_req = time.time()
        r = self.sess.request(
            method_u, f"{self.base_url}{path}{q_str}", data=body_str if body_str else None, headers=headers, timeout=10
        )
        t_done = time.time()
        try:
            data = r.json()
        except Exception:
            data = {"success": False, "status_code": r.status_code, "text": r.text[:300]}

        if not data.get("success"):
            err_code, err_ctx = self._extract_error_info(data)
            # Production Fix #2: Auto-recover from `-16s` clock-skew `expired_signature`!
            if err_code == "expired_signature":
                srv_time = err_ctx.get("server_time")
                if srv_time is not None:
                    self.server_time_offset_sec = (float(srv_time) + 0.5) - t_done
                    self._time_synced = True
                    self._authoritative_time_synced = True
                else:
                    self._sync_offset_from_date_header(r, 0.5 * (t_req + t_done), force=True)
                log.warning(
                    "Delta India clock-skew detected on %s %s [expired_signature: req=%s vs srv=%s] -> "
                    "updated server_time_offset_sec=%+.2fs%s",
                    method_u, path, err_ctx.get("request_time", ts), srv_time,
                    self.server_time_offset_sec,
                    " (retrying once)" if _retry_on_skew else "",
                )
                if _retry_on_skew:
                    return self._signed_request(
                        method, path, params=params, payload=payload, _retry_on_skew=False
                    )

            # Production Fix #3: Surface explicit Delta API auth / IP-whitelist errors clearly!
            if err_code in (
                "ip_not_whitelisted_for_api_key",
                "expired_signature",
                "invalid_api_key",
                "unauthorized",
                "signature_mismatch",
                "api_key_expired",
            ):
                self.last_auth_error = err_code
                self.last_auth_error_context = err_ctx
                if err_code == "ip_not_whitelisted_for_api_key":
                    log.error(
                        "Delta Exchange India API BLOCKED [ip_not_whitelisted_for_api_key] on %s: "
                        "whitelist client_ip=%s in Delta India API Key dashboard! Context=%s",
                        path, err_ctx.get("client_ip", "unknown"), err_ctx,
                    )
                else:
                    log.error(
                        "Delta Exchange India API AUTH ERROR [%s] on %s %s (offset=%+.2fs): context=%s",
                        err_code, method_u, path, self.server_time_offset_sec, err_ctx,
                    )
        else:
            self.last_auth_error = None
            self.last_auth_error_context = {}
        return data

    def fetch_universe_snapshot(self) -> Dict[str, Dict[str, Any]]:
        """Fetches live Delta Exchange India perpetual specs & L1 quotes for UNIVERSE_40 & syncs clock offset."""
        out: Dict[str, Dict[str, Any]] = {}
        try:
            t0 = time.time()
            r_p = self.sess.get(
                f"{self.base_url}/v2/products",
                params={"contract_types": "perpetual_futures", "states": "live"},
                timeout=10,
            )
            t1 = time.time()
            self._sync_offset_from_date_header(r_p, 0.5 * (t0 + t1))
            r_t = self.sess.get(
                f"{self.base_url}/v2/tickers",
                params={"contract_types": "perpetual_futures"},
                timeout=10,
            )
            if r_p.status_code != 200 or r_t.status_code != 200:
                return out
            pmap = {p["symbol"]: p for p in (r_p.json().get("result") or [])}
            tmap = {t["symbol"]: t for t in (r_t.json().get("result") or [])}
            self.all_products_by_delta_sym = {
                sym_k: {
                    "product_id": int(p_k.get("id") or 0),
                    "contract_value": float(p_k.get("contract_value") or 1.0),
                    "tick_size": float(p_k.get("tick_size") or 0.0001),
                }
                for sym_k, p_k in pmap.items()
            }

            for sp in UNIVERSE_40:
                hl_sym = sp[0]
                base = hl_sym[1:] if hl_sym.startswith("k") else hl_sym
                cands = [f"{hl_sym}USD", f"1000{base}USD", f"{base}USD", f"1000000{base}USD"]
                d_sym = next((c for c in cands if c in pmap), None)
                if not d_sym:
                    continue
                p = pmap[d_sym]
                t = tmap.get(d_sym, {})
                q = t.get("quotes") or {}
                mark = float(t.get("mark_price") or 0.0)
                bid = float(q.get("best_bid") or 0.0)
                ask = float(q.get("best_ask") or 0.0)
                mid = 0.5 * (bid + ask) if (bid > 0 and ask > 0) else mark
                sp_bps = ((ask - bid) / max(mid, 1e-12) * 10000.0) if (bid > 0 and ask > 0) else 8.0
                mm_pct = float(p.get("maintenance_margin") or 0.5)
                im_pct = float(p.get("initial_margin") or 1.0)
                mm_frac = mm_pct / 100.0 if mm_pct >= 0.05 else mm_pct
                im_frac = im_pct / 100.0 if im_pct >= 0.05 else im_pct
                def_lev = float(p.get("default_leverage") or (1.0 / max(im_frac, 0.002)))
                max_lev = max(1, int(round(min(def_lev, 1.0 / max(im_frac, 0.002)))))
                spec = {
                    "delta_symbol": d_sym,
                    "product_id": int(p["id"]),
                    "contract_value": float(p.get("contract_value") or 1.0),
                    "tick_size": float(p.get("tick_size") or 0.0001),
                    "taker_fee": float(p.get("taker_commission_rate") or 0.0005),
                    "maker_fee": float(p.get("maker_commission_rate") or 0.0002),
                    "maintenance_margin_frac": round(mm_frac, 6),
                    "initial_margin_frac": round(im_frac, 6),
                    "max_leverage": max_lev,
                    "best_bid": bid,
                    "best_ask": ask,
                    "mark_px": mark,
                    "spread_bps": round(max(0.1, sp_bps), 2),
                }
                out[hl_sym] = spec
                self.hl_sym_by_delta_sym[d_sym] = hl_sym
        except Exception as e:
            log.warning("Delta Exchange India public snapshot warning: %s", e)
        self.products_by_hl_sym = out
        return out

    def fetch_bbo_quote(self, delta_symbol: Any) -> Tuple[float, float, float]:
        """Fetches fresh `(best_bid, best_ask, mark_px)` from `/v2/tickers/{symbol}` for passive `post_only` pegging."""
        sym_q = str(delta_symbol or "").strip()
        if sym_q.isdigit():
            pid_int = int(sym_q)
            for dsym, meta in self.all_products_by_delta_sym.items():
                if int(meta.get("product_id") or 0) == pid_int:
                    sym_q = dsym
                    break
            if sym_q.isdigit():
                for meta in self.products_by_hl_sym.values():
                    if int(meta.get("product_id") or 0) == pid_int and meta.get("delta_symbol"):
                        sym_q = str(meta["delta_symbol"])
                        break
        if not sym_q:
            return 0.0, 0.0, 0.0
        try:
            r = self.sess.get(f"{self.base_url}/v2/tickers/{sym_q}", timeout=5)
            if r.status_code == 200:
                res = (r.json() or {}).get("result") or {}
                q = res.get("quotes") or {}
                bid = float(q.get("best_bid") or 0.0)
                ask = float(q.get("best_ask") or 0.0)
                mark = float(res.get("mark_price") or 0.0)
                return bid, ask, mark
        except Exception:
            pass
        return 0.0, 0.0, 0.0

    def set_isolated_leverage(self, product_id: int, leverage: int) -> Tuple[bool, Dict[str, Any]]:
        """
        Production v2.3 Blocker #3: Sets product order/isolated leverage BEFORE any order submission.
        Calls live Delta V2 route `POST /v2/products/{product_id}/orders/leverage` and falls back
        to `POST /v2/orders/leverage` if a gateway/mock routes the flat path.
        """
        if not self.has_credentials:
            return False, {"success": False, "error": "missing_delta_credentials"}
        lev_int = max(1, int(leverage))
        pid = int(product_id)
        resp = self._signed_request(
            "POST",
            f"/v2/products/{pid}/orders/leverage",
            payload={"leverage": str(lev_int)},
        )
        if resp.get("success"):
            return True, resp
        # Fallback to flat `/v2/orders/leverage` if custom proxy/mock returned 404 on `/v2/products/{id}/orders/leverage`
        if resp.get("status_code") == 404 or "404" in str(resp.get("error", "")):
            resp2 = self._signed_request(
                "POST",
                "/v2/orders/leverage",
                payload={"product_id": pid, "leverage": str(lev_int)},
            )
            if resp2.get("success"):
                return True, resp2
            return False, resp2
        return False, resp

    def cancel_order(self, product_id: int, order_id: int) -> bool:
        if not self.has_credentials or order_id <= 0:
            return False
        resp = self._signed_request(
            "DELETE",
            "/v2/orders",
            payload={"id": int(order_id), "product_id": int(product_id)},
        )
        return bool(resp.get("success"))

    def reconcile_account(self, day_start_us: int) -> Dict[str, Any]:
        """
        Production v2.3 Blocker #2: Queries live Delta Exchange India wallet balances
        (`balance`, `available_balance`, `order_margin`, `position_margin`), open margined
        positions, resting open/pending orders (`/v2/orders`), & daily realized fills.
        """
        res: Dict[str, Any] = {
            "connected": False,
            "equity_usd": 0.0,
            "available_balance_usd": 0.0,
            "order_margin_usd": 0.0,
            "position_margin_usd": 0.0,
            "blocked_margin_usd": 0.0,
            "floating_pnl_usd": 0.0,
            "daily_realized_usd": 0.0,
            "positions": {},
            "open_orders": [],
            "resting_entry_orders": {},
            "reduce_only_sl_oids": {},
            "server_time_offset_sec": round(self.server_time_offset_sec, 3),
            "auth_error": None,
            "auth_error_context": {},
        }
        if not self.has_credentials:
            return res
        try:
            wb = self._signed_request("GET", "/v2/wallet/balances")
            res["server_time_offset_sec"] = round(self.server_time_offset_sec, 3)
            if wb.get("success"):
                res["connected"] = True
                eq = 0.0
                avail = 0.0
                ord_m = 0.0
                pos_m = 0.0
                blk_m = 0.0
                for b in (wb.get("result") or []):
                    asym = str(b.get("asset_symbol") or "").upper()
                    if asym in ("USD", "USDT"):
                        bal_v = float(b.get("balance") or 0.0)
                        eq += bal_v
                        avail += float(b.get("available_balance") if b.get("available_balance") is not None else bal_v)
                        ord_m += float(b.get("order_margin") or 0.0) + float(b.get("cross_order_margin") or 0.0)
                        pos_m += float(b.get("position_margin") or 0.0) + float(b.get("cross_position_margin") or 0.0)
                        blk_m += float(b.get("blocked_margin") or 0.0)
                res["equity_usd"] = eq
                res["available_balance_usd"] = max(0.0, avail)
                res["order_margin_usd"] = max(0.0, ord_m)
                res["position_margin_usd"] = max(0.0, pos_m)
                res["blocked_margin_usd"] = max(0.0, blk_m)
            else:
                err_code, err_ctx = self._extract_error_info(wb)
                res["auth_error"] = err_code
                res["auth_error_context"] = err_ctx
                log.error(
                    "Delta Exchange India wallet reconciliation failed [code=%s]: context=%s (failing closed with delta_eq=$0.00)",
                    err_code, err_ctx,
                )
                return res

            pm = self._signed_request("GET", "/v2/positions/margined")
            if pm.get("success"):
                for pos in (pm.get("result") or []):
                    sz = int(float(pos.get("size") or 0))
                    if sz == 0:
                        continue
                    dsym = str(pos.get("product_symbol") or "")
                    hl_sym = self.hl_sym_by_delta_sym.get(dsym, dsym.replace("USD", ""))
                    upnl = float(pos.get("unrealized_pnl") or 0.0)
                    epx = float(pos.get("entry_price") or 0.0)
                    mpx = float(pos.get("mark_price") or epx)
                    prod_cv = (pos.get("product") or {}).get("contract_value")
                    cv = float(
                        prod_cv
                        or self.products_by_hl_sym.get(hl_sym, {}).get("contract_value")
                        or self.all_products_by_delta_sym.get(dsym, {}).get("contract_value")
                        or 1.0
                    )
                    res["floating_pnl_usd"] += upnl
                    res["positions"][hl_sym] = {
                        "delta_symbol": dsym,
                        "product_id": int(pos.get("product_id") or 0),
                        "size_contracts": sz,
                        "entry_px": epx,
                        "mark_px": mpx,
                        "margin_usd": float(pos.get("margin") or 0.0),
                        "liquidation_px": float(pos.get("liquidation_price") or 0.0),
                        "notional_usd": abs(sz) * cv * mpx,
                        "upnl": upnl,
                    }
            else:
                err_code, err_ctx = self._extract_error_info(pm)
                log.warning("Delta Exchange India /v2/positions/margined error [%s]: %s", err_code, err_ctx)

            # Production v2.3 Blocker #2: Fetch open/pending resting orders (`/v2/orders?states=open,pending` with `state=open` fallback)
            ro = self._signed_request("GET", "/v2/orders", params={"states": "open,pending", "page_size": 100})
            if not ro.get("success"):
                ro = self._signed_request("GET", "/v2/orders", params={"state": "open"})
            if ro.get("success"):
                for o in (ro.get("result") or []):
                    st_o = str(o.get("state") or "open").lower()
                    if st_o not in ("open", "pending"):
                        continue
                    unfilled = int(float(o.get("unfilled_size") if o.get("unfilled_size") is not None else (o.get("size") or 0)))
                    if unfilled <= 0:
                        continue
                    dsym = str(o.get("product_symbol") or "")
                    hl_sym = self.hl_sym_by_delta_sym.get(dsym, dsym.replace("USD", ""))
                    pid = int(o.get("product_id") or 0)
                    oid = int(o.get("id") or 0)
                    red_only = bool(o.get("reduce_only"))
                    stop_otype = str(o.get("stop_order_type") or "").lower()
                    lim_px = float(o.get("limit_price") or o.get("stop_price") or self.products_by_hl_sym.get(hl_sym, {}).get("mark_px") or 0.0)
                    prod_cv = (o.get("product") or {}).get("contract_value")
                    cv = float(
                        prod_cv
                        or self.products_by_hl_sym.get(hl_sym, {}).get("contract_value")
                        or self.all_products_by_delta_sym.get(dsym, {}).get("contract_value")
                        or 1.0
                    )
                    b_sl = float(o.get("bracket_stop_loss_price") or o.get("bracket_stop_loss_limit_price") or 0.0)
                    b_tp = float(o.get("bracket_take_profit_price") or o.get("bracket_take_profit_limit_price") or 0.0)
                    parsed_o = {
                        "id": oid,
                        "product_id": pid,
                        "delta_symbol": dsym,
                        "hl_sym": hl_sym,
                        "side": str(o.get("side") or ""),
                        "size_contracts": unfilled,
                        "limit_price": lim_px,
                        "stop_price": float(o.get("stop_price") or 0.0),
                        "stop_order_type": stop_otype,
                        "reduce_only": red_only,
                        "post_only": bool(o.get("post_only")),
                        "bracket_stop_loss_price": b_sl,
                        "bracket_take_profit_price": b_tp,
                        "notional_usd": unfilled * cv * lim_px,
                    }
                    res["open_orders"].append(parsed_o)
                    if red_only or stop_otype in ("stop_loss_order", "take_profit_order"):
                        if stop_otype == "stop_loss_order" or (red_only and float(o.get("stop_price") or 0.0) > 0):
                            res["reduce_only_sl_oids"][hl_sym] = oid
                    else:
                        # Non-reduce-only resting maker/entry order -> occupies slot, margin, and risk headroom!
                        est_r_usd = abs(lim_px - b_sl) * unfilled * cv if (b_sl > 0 and lim_px > 0) else 0.0
                        prev_entry = res["resting_entry_orders"].get(hl_sym)
                        if prev_entry is None:
                            res["resting_entry_orders"][hl_sym] = {
                                **parsed_o,
                                "bracket_risk_usd": round(est_r_usd, 6),
                            }
                        else:
                            prev_entry["size_contracts"] += unfilled
                            prev_entry["notional_usd"] += parsed_o["notional_usd"]
                            prev_entry["bracket_risk_usd"] = round(prev_entry["bracket_risk_usd"] + est_r_usd, 6)
            else:
                err_code, err_ctx = self._extract_error_info(ro)
                log.warning("Delta Exchange India /v2/orders error [%s]: %s", err_code, err_ctx)

            fl = self._signed_request("GET", "/v2/fills", params={"start_time": day_start_us})
            if fl.get("success"):
                for f in (fl.get("result") or []):
                    res["daily_realized_usd"] += float(f.get("realized_pnl") or 0.0) - float(f.get("commission") or 0.0)
            else:
                err_code, err_ctx = self._extract_error_info(fl)
                log.warning("Delta Exchange India /v2/fills error [%s]: %s", err_code, err_ctx)
        except Exception as e:
            res["auth_error"] = f"exception:{type(e).__name__}"
            res["auth_error_context"] = {"detail": str(e)}
            log.error("Delta Exchange India account reconciliation exception: %s", e)
        return res

    def replace_sl_trigger_atomic(
        self, product_id: int, close_side: str, size_contracts: int, new_sl_px: float, tick_size: float, old_sl_oid: Optional[int]
    ) -> Optional[int]:
        """Blocker #3 & #6: Places & confirms new reduce-only stop-loss BEFORE cancelling old_sl_oid!"""
        if not self.has_credentials or size_contracts <= 0:
            return old_sl_oid
        sl_str = str(round_tick_price(new_sl_px, tick_size))
        r_new = self._signed_request(
            "POST",
            "/v2/orders",
            payload={
                "product_id": int(product_id),
                "size": int(size_contracts),
                "side": close_side,
                "order_type": "market_order",
                "stop_order_type": "stop_loss_order",
                "stop_price": sl_str,
                "stop_trigger_method": "mark_price",
                "reduce_only": True,
            },
        )
        if not r_new.get("success") or not (r_new.get("result") or {}).get("id"):
            log.warning("Delta India new SL trigger failed (%s) — keeping old_sl_oid=%s active!", r_new, old_sl_oid)
            return old_sl_oid
        new_oid = int(r_new["result"]["id"])
        if old_sl_oid and int(old_sl_oid) != new_oid:
            try:
                self._signed_request("DELETE", "/v2/orders", payload={"id": int(old_sl_oid), "product_id": int(product_id)})
            except Exception as e:
                log.warning("Delta India old SL cancel warning (new_oid=%s already active): %s", new_oid, e)
        return new_oid

    def close_position_market(self, product_id: int, close_side: str, size_contracts: int) -> bool:
        if not self.has_credentials or size_contracts <= 0:
            return False
        resp = self._signed_request(
            "POST",
            "/v2/orders",
            payload={
                "product_id": int(product_id),
                "size": int(size_contracts),
                "side": close_side,
                "order_type": "market_order",
                "reduce_only": True,
            },
        )
        return bool(resp.get("success"))


# ---------------------------------------------------------------------------
# Multi-Venue Live Data, Portfolio Reconciler & Execution Engine
# ---------------------------------------------------------------------------
class Quant360SpotPerpAutoBot:
    def __init__(
        self,
        data_dir: Path,
        min_score: float = 82.0,
        max_slots: int = 4,
        perp_source: str = "auto",
        exec_venue: str = "auto",
        fallback_equity: float = DEFAULT_FALLBACK_EQUITY_USD,
        clob_fixed_risk_usd: float = 0.0,
        maker_ttl_hours: float = DEFAULT_MAKER_TTL_HOURS,
        mt5_rollover_window: str = DEFAULT_MT5_ROLLOVER_WINDOW,
        mt5_max_swap_r: float = DEFAULT_MT5_MAX_OVERNIGHT_SWAP_R,
        allow_mt5_crypto_overnight: bool = True,
        stage_armed_limits: bool = False,
    ):
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        # Production Fix #3: Ensure `.env` in cwd / script dir / data_dir is loaded before adapters init
        load_workspace_dotenv([self.data_dir], log_loaded=True)

        self.min_score = min_score
        self.max_slots = max(1, max_slots)
        self.perp_source = perp_source.lower()
        self.exec_venue = exec_venue.lower()
        self.fallback_equity = fallback_equity
        self.clob_fixed_risk_usd = max(0.0, float(clob_fixed_risk_usd))
        self.maker_ttl_hours = max(0.5, float(maker_ttl_hours))
        self.mt5_rollover_window = mt5_rollover_window
        self.mt5_max_swap_r = mt5_max_swap_r
        self.allow_mt5_crypto_overnight = allow_mt5_crypto_overnight
        self.stage_armed_limits = bool(stage_armed_limits)

        self.db_path = self.data_dir / "quant360_autobot_state.db"
        local_bt = self.data_dir / "cycle27_quant360_backtest_forensics.json"
        pkg_bt = Path(__file__).resolve().parent / "reports" / "cycle27_quant360_backtest_forensics.json"
        self.backtest_path = local_bt if local_bt.exists() else (pkg_bt if pkg_bt.exists() else local_bt)
        self.legend_path = self.data_dir / "cycle25_all31_real_legend_spectra.json"
        self.whale_path = self.data_dir / "cycle25_whale_triggers_liqs_e89.json"
        self.master_out_path = self.data_dir / "cycle27_spot_perp_cvd_360_master.json"
        self.mt5_proposals_path = self.data_dir / "antigravity_mt5_proposals.json"
        self.armed_triggers_path = self.data_dir / "quant360_armed_triggers.json"

        self.db = PortfolioStateDB(self.db_path)
        self.legend_map = self._load_real_legend_spectra()
        self.whale_map = self._load_whale_overlays()
        self.hl_meta: Dict[str, Dict[str, Any]] = {}
        self.delta_adapter = DeltaIndiaCLOBAdapter()
        self.delta_meta: Dict[str, Dict[str, Any]] = {}
        self.binance_fapi_ok: Optional[bool] = None

    def _load_real_legend_spectra(self) -> Dict[str, Dict[str, Any]]:
        """Audit Rule 1: Only attach CoinGlass Workspace-2 (BHAkRy0T) clusters when len(buckets) > 0."""
        out: Dict[str, Dict[str, Any]] = {}
        if not self.legend_path.exists():
            return out
        try:
            raw = json.loads(self.legend_path.read_text(encoding="utf-8"))
            assets = raw.get("assets", raw) if isinstance(raw, dict) else {}
            if isinstance(assets, dict):
                for k, v in assets.items():
                    if not isinstance(v, dict):
                        continue
                    buckets = v.get("buckets") or v.get("liq_buckets") or []
                    n_b = len(buckets) if isinstance(buckets, list) else int(v.get("bucket_count", 0) or 0)
                    if n_b > 0:
                        out[k.upper()] = {"bucket_count": n_b}
        except Exception as e:
            log.warning("Legend spectra load skipped: %s", e)
        return out

    def _load_whale_overlays(self) -> Dict[str, Dict[str, Any]]:
        if not self.whale_path.exists():
            return {}
        try:
            raw = json.loads(self.whale_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {k.upper(): v for k, v in raw.get("by_coin", raw).items() if isinstance(v, dict)}
        except Exception:
            pass
        return {}

    def _resolve_hl_wallet_address(self) -> str:
        addr = os.environ.get("HL_ACCOUNT_ADDRESS", "").strip()
        if addr:
            return addr
        pk = os.environ.get("HL_PRIVATE_KEY", "").strip()
        if pk:
            try:
                from eth_account import Account  # type: ignore
                return Account.from_key(pk).address
            except Exception:
                pass
        return ""

    def _resolve_active_clob_venue(self) -> str:
        """
        Blocker #6: Resolves active live CLOB execution venue:
          - `hyperliquid` if forced or (`auto` and `HL_PRIVATE_KEY` is configured)
          - `delta_india` if forced or (`auto` and `HL_PRIVATE_KEY` is unset while `DELTA_API_KEY` is set)
        """
        if self.exec_venue == "delta_india":
            return "DELTA_INDIA"
        if self.exec_venue == "hyperliquid":
            return "HYPERLIQUID"
        if os.environ.get("HL_PRIVATE_KEY", "").strip():
            return "HYPERLIQUID"
        if self.delta_adapter.has_credentials:
            return "DELTA_INDIA"
        return "HYPERLIQUID"

    # -----------------------------------------------------------------------
    # Blocker #1, #2, #5, #6 + Production Fixes #1, #3, #5:
    # Live Segregated MT5 + Hyperliquid + Delta Exchange India Reconciliation
    # -----------------------------------------------------------------------
    def _get_mt5_server_datetime(self, now_utc: Optional[dt.datetime] = None) -> Tuple[dt.datetime, str]:
        """Returns `(mt5_server_dt, clock_source)` using live MT5 tick epoch when connected, else EET/EEST fallback."""
        ref_utc = now_utc or dt.datetime.now(dt.timezone.utc)
        if HAS_LOCAL_MT5 and mt5 is not None:
            try:
                if mt5.initialize():
                    for probe_sym in ("BTCUSD", "ETHUSD", "EURUSD", "XAUUSD"):
                        t = mt5.symbol_info_tick(probe_sym)
                        if t is not None and int(getattr(t, "time", 0) or 0) > 1_600_000_000:
                            srv_dt = dt.datetime.fromtimestamp(int(t.time), dt.timezone.utc)
                            return srv_dt, f"LIVE_MT5_TICK_CLOCK({probe_sym})"
            except Exception:
                pass
        off_h = _default_mt5_server_utc_offset_hours(ref_utc)
        return ref_utc + dt.timedelta(hours=off_h), f"CONFIGURED_MT5_UTC{off_h:+d}"

    def get_mt5_live_symbol_quote(
        self,
        base_sym: str,
        ref_px: float,
        bin_24h_highs: Optional[Dict[int, float]] = None,
    ) -> Dict[str, Any]:
        """
        Blocker #1 & #2 + Production Fixes #5 & v2.3-#5:
        Strictly verifies FundedNext #11808165 symbol existence, live `cs` (`trade_contract_size`),
        volume step/min, live MT5 tick spread, swap specs, AND the live 24h max
        `(MT5 Ask - Binance High)` spread/basis offset for SHORT Stop-Loss padding!
        NEVER substitutes Hyperliquid spread for MT5 `pit18_pass`!
        """
        spec = MT5_FUNDEDNEXT_SPECS.get(base_sym)
        default_digits = max(2, min(6, int(-math.floor(math.log10(max(ref_px, 1e-8)))) + 4))
        if not spec or not spec.get("exists", False):
            return {
                "mt5_symbol": "NON_EXISTENT_ON_11808165",
                "exists": False,
                "whitelist": False,
                "quote_source": "VERIFIED_ABSENT_11808165",
                "cs": 0.0,
                "digits": default_digits,
                "vol_min": 0.01,
                "vol_step": 0.01,
                "vol_max": 100.0,
                "margin_rate": 1.0,
                "spread_bps": None,
                "short_sl_pad": 0.0,
                "short_sl_pad_source": "NOT_APPLICABLE",
                "swap_mode": None,
                "swap_long": None,
                "swap_short": None,
                "point": 0.0,
                "swap_rollover3days": 3,
            }

        mt5_sym = spec["mt5_sym"]
        offline_pad = max(0.0, float(ref_px) * (float(spec["offline_spread_bps"]) / 10000.0))

        if HAS_LOCAL_MT5 and mt5 is not None:
            try:
                if mt5.initialize():
                    sinfo = mt5.symbol_info(mt5_sym)
                    if sinfo is None:
                        return {
                            "mt5_symbol": mt5_sym, "exists": False, "whitelist": False,
                            "quote_source": "LIVE_MT5_SYMBOL_MISSING", "cs": 0.0, "digits": default_digits,
                            "vol_min": 0.01, "vol_step": 0.01, "vol_max": 100.0, "margin_rate": 1.0,
                            "spread_bps": None, "short_sl_pad": 0.0, "short_sl_pad_source": "MISSING",
                            "swap_mode": None, "swap_long": None, "swap_short": None,
                            "point": 0.0, "swap_rollover3days": 3,
                        }
                    if not sinfo.visible:
                        mt5.symbol_select(mt5_sym, True)
                    tick = mt5.symbol_info_tick(mt5_sym)
                    live_cs = float(getattr(sinfo, "trade_contract_size", 0.0) or spec["cs"])
                    digits = int(getattr(sinfo, "digits", default_digits) or default_digits)
                    vol_min = float(getattr(sinfo, "volume_min", 0.01) or 0.01)
                    vol_step = float(getattr(sinfo, "volume_step", 0.01) or 0.01)
                    vol_max = float(getattr(sinfo, "volume_max", 100.0) or 100.0)
                    swap_mode = getattr(sinfo, "swap_mode", None)
                    swap_long = getattr(sinfo, "swap_long", None)
                    swap_short = getattr(sinfo, "swap_short", None)
                    point = float(getattr(sinfo, "point", 0.0) or 0.0)
                    rollover3d = int(getattr(sinfo, "swap_rollover3days", 3) or 3)
                    if tick is not None and tick.ask > 0 and tick.bid > 0:
                        live_ask = float(tick.ask)
                        live_bid = float(tick.bid)
                        live_sp_px = max(0.0, live_ask - live_bid)
                        mid = 0.5 * (live_ask + live_bid)
                        sp_bps = round(live_sp_px / max(mid, 1e-12) * 10000.0, 2)
                        tick_ep = int(getattr(tick, "time", 0) or 0)

                        # Production v2.3 Blocker #5: Compute live 24h max `(MT5 Ask - Binance High)` spread/basis offset!
                        max_24h_offset = max(live_sp_px, live_ask - float(ref_px))
                        pad_src = "LIVE_MT5_TICK_ASK_OFFSET"
                        if bin_24h_highs and hasattr(mt5, "copy_rates_from_pos"):
                            try:
                                h1_tf = getattr(mt5, "TIMEFRAME_H1", 16385)
                                rates = mt5.copy_rates_from_pos(mt5_sym, h1_tf, 0, 26)
                                if rates is not None and len(rates) > 0:
                                    # Align MT5 broker server H1 bar timestamps (exact integer-hour timezone offset) to UTC ms
                                    srv_off_s = (
                                        int(round((float(tick_ep) - time.time()) / 3600.0) * 3600)
                                        if tick_ep > 1_600_000_000
                                        else (_default_mt5_server_utc_offset_hours(dt.datetime.now(dt.timezone.utc)) * 3600)
                                    )
                                    matched_cnt = 0
                                    for r_bar in rates:
                                        bar_utc_ms = (int(r_bar["time"]) - srv_off_s) * 1000
                                        bin_hi = bin_24h_highs.get(bar_utc_ms)
                                        if bin_hi is not None and bin_hi > 0:
                                            bar_sp = max(float(r_bar["spread"]) * (point if point > 0 else 0.0), live_sp_px)
                                            mt5_ask_hi = float(r_bar["high"]) + bar_sp
                                            max_24h_offset = max(max_24h_offset, mt5_ask_hi - float(bin_hi))
                                            matched_cnt += 1
                                    if matched_cnt > 0:
                                        pad_src = f"LIVE_24H_MAX_MT5_ASK_MINUS_BIN_HIGH({matched_cnt}h)"
                            except Exception as rate_exc:
                                log.warning("MT5 24h H1 rates basis check warning on %s: %s", mt5_sym, rate_exc)

                        # Cap outlier basis spike at 1.50% of ref_px while guaranteeing >= live Ask-Bid spread
                        short_sl_pad = min(max(float(ref_px) * 0.015, live_sp_px), max(live_sp_px, max_24h_offset))
                        return {
                            "mt5_symbol": mt5_sym,
                            "exists": True,
                            "whitelist": bool(spec["whitelist"]),
                            "quote_source": "LIVE_MT5_TICK",
                            "bid": live_bid,
                            "ask": live_ask,
                            "cs": live_cs,
                            "digits": digits,
                            "vol_min": vol_min,
                            "vol_step": vol_step,
                            "vol_max": vol_max,
                            "margin_rate": float(spec["margin_rate"]),
                            "spread_bps": sp_bps,
                            "short_sl_pad": round(short_sl_pad, 8),
                            "short_sl_pad_source": pad_src,
                            "swap_mode": swap_mode,
                            "swap_long": swap_long,
                            "swap_short": swap_short,
                            "point": point,
                            "swap_rollover3days": rollover3d,
                            "server_epoch": tick_ep,
                            "offline_swap_long_pct_day": float(spec.get("offline_swap_long_pct_day", -0.05)),
                            "offline_swap_short_pct_day": float(spec.get("offline_swap_short_pct_day", -0.05)),
                        }
            except Exception as e:
                log.warning("MT5 tick query warning for %s: %s", mt5_sym, e)

        return {
            "mt5_symbol": mt5_sym,
            "exists": True,
            "whitelist": bool(spec["whitelist"]),
            "quote_source": "VERIFIED_FUNDEDNEXT_OFFLINE_SPEC",
            "cs": float(spec["cs"]),
            "digits": default_digits,
            "vol_min": 0.01,
            "vol_step": 0.01,
            "vol_max": 100.0,
            "margin_rate": float(spec["margin_rate"]),
            "spread_bps": float(spec["offline_spread_bps"]),
            "short_sl_pad": round(offline_pad, 8),
            "short_sl_pad_source": "OFFLINE_SPREAD_SPEC_PAD",
            "swap_mode": None,
            "swap_long": None,
            "swap_short": None,
            "point": 0.0,
            "swap_rollover3days": 3,
            "offline_swap_long_pct_day": float(spec.get("offline_swap_long_pct_day", -0.05)),
            "offline_swap_short_pct_day": float(spec.get("offline_swap_short_pct_day", -0.05)),
        }

    def reconcile_live_portfolio_state(self) -> Dict[str, Any]:
        """
        Production v2.3 Live Segregated Risk, Margin, & Open-Order Reconciler:
          - Segregates MT5 (`$4,711.40`) vs Delta Exchange India (`$2.44`) vs Hyperliquid.
          - Supports `--clob-fixed-risk-usd` (e.g. `0.31` = Rs 25–30 INR) on CLOB venues and
            computes `delta_daily_pnl_r` against effective `target_slot_risk_usd` (never `$0.0061`).
          - Tracks Delta `available_balance`, `order_margin`, and resting `/v2/orders` maker brackets.
        """
        now_utc = dt.datetime.now(dt.timezone.utc)
        day_start = dt.datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=dt.timezone.utc)
        day_str = day_start.strftime("%Y-%m-%d")
        day_start_ms = int(day_start.timestamp() * 1000)
        day_start_us = int(day_start.timestamp() * 1_000_000)

        # Ensure live venue metadata is populated before risk conversion & Delta clock sync
        if not self.hl_meta:
            self.hl_meta = self.fetch_hyperliquid_universe_snapshot()
        if not self.delta_meta:
            self.delta_meta = self.delta_adapter.fetch_universe_snapshot()

        mt5_connected = False
        mt5_login_id = str(MT5_ACCOUNT_ID)
        mt5_eq = 0.0
        mt5_bal = 0.0
        mt5_free_margin = 0.0
        mt5_floating_pnl = 0.0
        mt5_daily_realized = 0.0
        mt5_committed_risk_usd = 0.0
        mt5_open_symbols: set[str] = set()

        hl_committed_risk_usd = 0.0
        hl_open_symbols: set[str] = set()

        delta_committed_risk_usd = 0.0
        delta_open_symbols: set[str] = set()

        venue_positions_detail: List[Dict[str, Any]] = []

        # 1. Live MetaTrader 5 (#5126976 / #11808165) Reconciliation (Segregated MT5 Ledger, Non-USD FX Safe!)
        if HAS_LOCAL_MT5 and mt5 is not None:
            try:
                if mt5.initialize():
                    acct = mt5.account_info()
                    if acct is not None:
                        mt5_connected = True
                        mt5_login_id = str(getattr(acct, "login", "") or MT5_ACCOUNT_ID)
                        mt5_eq = float(acct.equity)
                        mt5_bal = float(acct.balance)
                        mt5_free_margin = float(acct.margin_free)
                        mt5_floating_pnl = float(acct.profit)

                        mt5_crypto_rev = {v["mt5_sym"]: k for k, v in MT5_FUNDEDNEXT_SPECS.items()}
                        for p in (mt5.positions_get() or []):
                            raw_sym = str(p.symbol)
                            clean_s = _clean_fx_symbol(raw_sym)
                            sym_key = mt5_crypto_rev.get(clean_s, clean_s[:-3] if (clean_s.startswith("USD") is False and clean_s.endswith("USD")) else clean_s)
                            mt5_open_symbols.add(sym_key)
                            sinfo = mt5.symbol_info(raw_sym)
                            is_buy = int(getattr(p, "type", 0)) == int(getattr(mt5, "POSITION_TYPE_BUY", 0))
                            pos_risk = _calc_mt5_risk_usd(
                                mt5, raw_sym, is_buy, float(p.volume),
                                float(p.price_open), float(getattr(p, "sl", 0.0) or 0.0),
                                float(getattr(p, "price_current", p.price_open) or p.price_open), sinfo,
                            )
                            mt5_committed_risk_usd += pos_risk
                            venue_positions_detail.append({
                                "venue": "MT5", "symbol": raw_sym, "volume": float(p.volume),
                                "price_open": float(p.price_open), "sl": float(getattr(p, "sl", 0.0) or 0.0),
                                "risk_usd": round(pos_risk, 2),
                            })

                        for o in (mt5.orders_get() or []):
                            raw_sym = str(o.symbol)
                            clean_s = _clean_fx_symbol(raw_sym)
                            sym_key = mt5_crypto_rev.get(clean_s, clean_s[:-3] if (clean_s.startswith("USD") is False and clean_s.endswith("USD")) else clean_s)
                            mt5_open_symbols.add(sym_key)
                            sinfo = mt5.symbol_info(raw_sym)
                            ot = int(getattr(o, "type", 0))
                            is_buy_ord = ot in (
                                int(getattr(mt5, "ORDER_TYPE_BUY", 0)),
                                int(getattr(mt5, "ORDER_TYPE_BUY_LIMIT", 2)),
                                int(getattr(mt5, "ORDER_TYPE_BUY_STOP", 4)),
                                int(getattr(mt5, "ORDER_TYPE_BUY_STOP_LIMIT", 6)),
                            )
                            ord_risk = _calc_mt5_risk_usd(
                                mt5, raw_sym, is_buy_ord, float(o.volume_current),
                                float(o.price_open), float(getattr(o, "sl", 0.0) or 0.0),
                                float(getattr(o, "price_current", o.price_open) or o.price_open), sinfo,
                            )
                            mt5_committed_risk_usd += ord_risk

                        deals = mt5.history_deals_get(day_start, now_utc) or []
                        deal_buy = int(getattr(mt5, "DEAL_TYPE_BUY", 0))
                        deal_sell = int(getattr(mt5, "DEAL_TYPE_SELL", 1))
                        for dl in deals:
                            # Exclude DEAL_TYPE_BALANCE (2), CREDIT (3), CHARGE/WITHDRAWAL so non-trade cashflows never trip -3.0R!
                            if int(getattr(dl, "type", -1)) not in (deal_buy, deal_sell):
                                continue
                            mt5_daily_realized += (
                                float(getattr(dl, "profit", 0.0) or 0.0)
                                + float(getattr(dl, "commission", 0.0) or 0.0)
                                + float(getattr(dl, "swap", 0.0) or 0.0)
                                + float(getattr(dl, "fee", 0.0) or 0.0)
                            )
            except Exception as e:
                log.warning("Live MT5 reconciliation error: %s", e)

        mt5_server_dt, mt5_clock_source = self._get_mt5_server_datetime(now_utc)
        mt5_in_rollover = is_in_mt5_rollover_window(mt5_server_dt, self.mt5_rollover_window)

        # 2. Live Hyperliquid Clearinghouse State Reconciliation (Segregated HL Ledger!)
        hl_addr = self._resolve_hl_wallet_address()
        hl_connected = False
        hl_eq = 0.0
        hl_floating_pnl = 0.0
        hl_daily_realized = 0.0
        hl_live_pos_map: Dict[str, Dict[str, Any]] = {}

        if hl_addr:
            try:
                r_ch = requests.post(
                    "https://api.hyperliquid.xyz/info",
                    json={"type": "clearinghouseState", "user": hl_addr},
                    timeout=10,
                )
                if r_ch.status_code == 200:
                    ch = r_ch.json()
                    hl_connected = True
                    msum = ch.get("marginSummary") or {}
                    hl_eq = float(msum.get("accountValue") or 0.0)
                    for ap in (ch.get("assetPositions") or []):
                        pos = ap.get("position") or {}
                        coin = str(pos.get("coin") or "")
                        szi = float(pos.get("szi") or 0.0)
                        if abs(szi) > 0:
                            entry_px = float(pos.get("entryPx") or 0.0)
                            upnl = float(pos.get("unrealizedPnl") or 0.0)
                            mark_px = float(self.hl_meta.get(coin, {}).get("mark_px") or entry_px or 0.0)
                            hl_floating_pnl += upnl
                            hl_open_symbols.add(coin)
                            hl_live_pos_map[coin] = {
                                "szi": szi, "entry_px": entry_px, "mark_px": mark_px,
                                "notional_usd": abs(szi) * mark_px, "upnl": upnl,
                            }

                r_fl = requests.post(
                    "https://api.hyperliquid.xyz/info",
                    json={"type": "userFillsByTime", "user": hl_addr, "startTime": day_start_ms},
                    timeout=10,
                )
                if r_fl.status_code == 200:
                    for fl in (r_fl.json() or []):
                        hl_daily_realized += float(fl.get("closedPnl") or 0.0) - float(fl.get("fee") or 0.0)
            except Exception as e:
                log.warning("Hyperliquid clearinghouse reconciliation error: %s", e)

        # 3. Live Delta Exchange India Account, Margin, & Resting Order Reconciliation (v2.3 Blocker #2!)
        delta_state = self.delta_adapter.reconcile_account(day_start_us)
        delta_connected = bool(delta_state["connected"])
        delta_eq = float(delta_state["equity_usd"])
        delta_avail_bal = float(delta_state.get("available_balance_usd", delta_eq))
        delta_ord_margin = float(delta_state.get("order_margin_usd", 0.0))
        delta_pos_margin = float(delta_state.get("position_margin_usd", 0.0))
        delta_floating_pnl = float(delta_state["floating_pnl_usd"])
        delta_daily_realized = float(delta_state["daily_realized_usd"])
        delta_live_pos_map: Dict[str, Dict[str, Any]] = delta_state["positions"]
        delta_resting_orders: Dict[str, Dict[str, Any]] = delta_state.get("resting_entry_orders", {})
        delta_sl_oids_map: Dict[str, int] = delta_state.get("reduce_only_sl_oids", {})
        for d_coin in delta_live_pos_map:
            delta_open_symbols.add(d_coin)
        for d_ord_coin in delta_resting_orders:
            delta_open_symbols.add(d_ord_coin)

        # 4. Reconcile SQLite Open Positions per Venue + Reserve Risk for Resting Orders & Untracked Exposure!
        db_open = self.db.get_open_positions()
        tracked_hl_syms: set[str] = set()
        tracked_delta_syms: set[str] = set()

        for dbp in db_open:
            sym = dbp["sym"]
            ven = dbp["venue"]
            if ven == "HYPERLIQUID":
                if hl_connected and sym not in hl_live_pos_map:
                    self.db.update_position_status(sym, "CLOSED_ON_VENUE")
                    continue
                tracked_hl_syms.add(sym)
                hl_open_symbols.add(sym)
                hl_committed_risk_usd += float(dbp["risk_usd"])
            elif ven == "DELTA_INDIA":
                # Keep `OPEN` if EITHER filled in `delta_live_pos_map` OR still resting in `delta_resting_orders`!
                if delta_connected and (sym not in delta_live_pos_map) and (sym not in delta_resting_orders):
                    self.db.update_position_status(sym, "CLOSED_ON_VENUE")
                    continue
                tracked_delta_syms.add(sym)
                delta_open_symbols.add(sym)
                delta_committed_risk_usd += float(dbp["risk_usd"])
            else:
                if sym not in mt5_open_symbols:
                    mt5_open_symbols.add(sym)
                    mt5_committed_risk_usd += float(dbp["risk_usd"])

        for coin, hpos in hl_live_pos_map.items():
            if coin not in tracked_hl_syms:
                ext_risk = float(hpos.get("notional_usd", abs(hpos["szi"]) * hpos["entry_px"])) * 0.02
                hl_committed_risk_usd += ext_risk
                venue_positions_detail.append({
                    "venue": "HYPERLIQUID_EXTERNAL_UNTRACKED", "symbol": coin,
                    "volume": float(hpos["szi"]), "price_open": float(hpos["entry_px"]),
                    "sl": 0.0, "risk_usd": round(ext_risk, 2),
                })

        for coin, dpos in delta_live_pos_map.items():
            if coin not in tracked_delta_syms:
                ext_risk = float(dpos.get("notional_usd", 0.0)) * 0.02
                delta_committed_risk_usd += ext_risk
                venue_positions_detail.append({
                    "venue": "DELTA_INDIA_EXTERNAL_UNTRACKED", "symbol": dpos["delta_symbol"],
                    "volume": float(dpos["size_contracts"]), "price_open": float(dpos["entry_px"]),
                    "sl": 0.0, "risk_usd": round(ext_risk, 4),
                })

        for coin, rord in delta_resting_orders.items():
            if coin not in tracked_delta_syms and coin not in delta_live_pos_map:
                b_risk = float(rord.get("bracket_risk_usd") or 0.0)
                ext_ord_risk = b_risk if b_risk > 0 else (float(rord.get("notional_usd") or 0.0) * 0.02)
                delta_committed_risk_usd += ext_ord_risk
                venue_positions_detail.append({
                    "venue": "DELTA_INDIA_RESTING_MAKER_ORDER",
                    "symbol": rord["delta_symbol"],
                    "volume": float(rord["size_contracts"]),
                    "price_open": float(rord["limit_price"]),
                    "sl": float(rord.get("bracket_stop_loss_price") or 0.0),
                    "risk_usd": round(ext_ord_risk, 4),
                })

        # 5. Production v2.3 Blocker #1: Segregated Per-Venue Risk Caps + `--clob-fixed-risk-usd` Support!
        pure_offline_sim = (
            (not mt5_connected)
            and (not hl_connected)
            and (not delta_connected)
            and (not hl_addr)
            and (not self.delta_adapter.has_credentials)
        )

        # MT5 #11808165 ALWAYS uses its own prop equity (`1%` portfolio cap / `max_slots`)
        mt5_effective_eq = mt5_eq if mt5_connected else self.fallback_equity
        mt5_1pct_cap = mt5_effective_eq * 0.01
        mt5_slot_risk = mt5_1pct_cap / self.max_slots
        mt5_rem_headroom = max(0.0, mt5_1pct_cap - mt5_committed_risk_usd)

        delta_effective_eq = delta_eq if delta_connected else (self.fallback_equity if pure_offline_sim else 0.0)
        delta_effective_avail = delta_avail_bal if delta_connected else (delta_effective_eq if pure_offline_sim else 0.0)
        if self.clob_fixed_risk_usd > 0.0:
            if delta_effective_eq > 0.0:
                delta_slot_risk = min(self.clob_fixed_risk_usd, delta_effective_eq * 0.50)
                delta_max_cap = min(delta_slot_risk * self.max_slots, delta_effective_eq * 0.85)
            else:
                delta_slot_risk = 0.0
                delta_max_cap = 0.0
            delta_r_unit = self.clob_fixed_risk_usd
        else:
            delta_max_cap = delta_effective_eq * 0.01
            delta_slot_risk = delta_max_cap / self.max_slots
            # Prevent micro-account `$0.0061` denominator from reporting `+60.47R` or tripping false `-3R` breakers
            delta_r_unit = max(delta_slot_risk, 0.25 if (0.0 < delta_effective_eq < 25.0) else 0.01)
        delta_rem_headroom = max(0.0, delta_max_cap - delta_committed_risk_usd)

        hl_effective_eq = hl_eq if hl_connected else (self.fallback_equity if pure_offline_sim else 0.0)
        if self.clob_fixed_risk_usd > 0.0:
            if hl_effective_eq > 0.0:
                hl_slot_risk = min(self.clob_fixed_risk_usd, hl_effective_eq * 0.50)
                hl_max_cap = min(hl_slot_risk * self.max_slots, hl_effective_eq * 0.85)
            else:
                hl_slot_risk = 0.0
                hl_max_cap = 0.0
            hl_r_unit = self.clob_fixed_risk_usd
        else:
            hl_max_cap = hl_effective_eq * 0.01
            hl_slot_risk = hl_max_cap / self.max_slots
            hl_r_unit = max(hl_slot_risk, 0.25 if (0.0 < hl_effective_eq < 25.0) else 0.01)
        hl_rem_headroom = max(0.0, hl_max_cap - hl_committed_risk_usd)

        # Segregated Per-Venue & Per-Account Daily `-3.0R` Circuit Breakers (computed against effective `target_slot_risk_usd`!)
        mt5_daily_pnl_usd = mt5_daily_realized + mt5_floating_pnl
        mt5_daily_pnl_r = mt5_daily_pnl_usd / max(mt5_slot_risk, 0.01)
        cb_mt5 = self.db.get_or_update_circuit_breaker(
            f"{day_str}:MT5:{mt5_login_id}", mt5_daily_pnl_usd, mt5_daily_pnl_r, r_unit_usd=max(mt5_slot_risk, 0.01)
        )

        delta_daily_pnl_usd = delta_daily_realized + delta_floating_pnl
        delta_daily_pnl_r = (delta_daily_pnl_usd / delta_r_unit) if delta_r_unit > 1e-6 else 0.0
        cb_delta = self.db.get_or_update_circuit_breaker(
            f"{day_str}:DELTA_INDIA", delta_daily_pnl_usd, delta_daily_pnl_r, r_unit_usd=delta_r_unit
        )

        hl_daily_pnl_usd = hl_daily_realized + hl_floating_pnl
        hl_daily_pnl_r = (hl_daily_pnl_usd / hl_r_unit) if hl_r_unit > 1e-6 else 0.0
        cb_hl = self.db.get_or_update_circuit_breaker(
            f"{day_str}:HYPERLIQUID", hl_daily_pnl_usd, hl_daily_pnl_r, r_unit_usd=hl_r_unit
        )

        active_clob = self._resolve_active_clob_venue()
        if active_clob == "DELTA_INDIA":
            active_clob_eq = delta_effective_eq
            active_clob_max_cap = delta_max_cap
            active_clob_slot = delta_slot_risk
            active_clob_committed = delta_committed_risk_usd
            active_clob_headroom = delta_rem_headroom
            active_clob_open_syms = delta_open_symbols
            active_clob_cb = cb_delta
        else:
            active_clob_eq = hl_effective_eq
            active_clob_max_cap = hl_max_cap
            active_clob_slot = hl_slot_risk
            active_clob_committed = hl_committed_risk_usd
            active_clob_headroom = hl_rem_headroom
            active_clob_open_syms = hl_open_symbols
            active_clob_cb = cb_hl

        parts = []
        if mt5_connected:
            parts.append(f"MT5(${mt5_eq:.2f})")
        if hl_connected:
            parts.append(f"HL(${hl_eq:.2f})")
        if delta_connected:
            parts.append(f"DELTA_INDIA(${delta_eq:.2f},avail=${delta_avail_bal:.2f})")
        elif self.delta_adapter.has_credentials and delta_state.get("auth_error"):
            parts.append(f"DELTA_AUTH_ERR({delta_state['auth_error']})")
        source = "SEGREGATED_LIVE_" + "+".join(parts) if parts else "SEGREGATED_FALLBACK_SIM"

        all_open_union = sorted(mt5_open_symbols | hl_open_symbols | delta_open_symbols)

        return {
            "portfolio_source": source,
            "active_clob_venue": active_clob,
            "clob_fixed_risk_usd": round(self.clob_fixed_risk_usd, 4),
            "mt5_account": mt5_login_id,
            "mt5_connected": mt5_connected,
            "hl_connected": hl_connected,
            "delta_india_connected": delta_connected,
            "delta_india_auth_error": delta_state.get("auth_error"),
            "delta_india_auth_error_context": delta_state.get("auth_error_context", {}),
            "delta_server_time_offset_sec": delta_state.get("server_time_offset_sec", 0.0),
            # Active CLOB venue top-level summary (NEVER pooled with MT5!)
            "equity_usd": round(active_clob_eq, 2),
            "max_portfolio_risk_usd": round(active_clob_max_cap, 4),
            "max_slot_risk_usd": round(active_clob_slot, 4),
            "target_slot_risk_usd": round(active_clob_slot, 4),
            "committed_open_risk_usd": round(active_clob_committed, 4),
            "remaining_risk_headroom_usd": round(active_clob_headroom, 4),
            "open_slot_count": len(active_clob_open_syms),
            "open_symbols": sorted(active_clob_open_syms),
            "all_venues_open_symbols": all_open_union,
            "circuit_breaker": active_clob_cb,
            # Segregated MT5 Risk Ledger
            "mt5_equity_usd": round(mt5_effective_eq, 2),
            "mt5_balance_usd": round(mt5_bal if mt5_connected else DEFAULT_FALLBACK_BALANCE_USD, 2),
            "mt5_free_margin_usd": round(mt5_free_margin if mt5_connected else mt5_effective_eq * 0.85, 2),
            "mt5_max_portfolio_risk_usd": round(mt5_1pct_cap, 2),
            "mt5_slot_risk_usd": round(mt5_slot_risk, 4),
            "mt5_committed_risk_usd": round(mt5_committed_risk_usd, 2),
            "mt5_remaining_headroom_usd": round(mt5_rem_headroom, 2),
            "mt5_open_symbols": sorted(mt5_open_symbols),
            "mt5_circuit_breaker": cb_mt5,
            "mt5_server_time": mt5_server_dt.strftime("%Y-%m-%dT%H:%M:%S"),
            "mt5_clock_source": mt5_clock_source,
            "mt5_in_rollover_window": mt5_in_rollover,
            # Segregated Delta Exchange India Risk & Margin Ledger
            "delta_equity_usd": round(delta_effective_eq, 4),
            "delta_available_balance_usd": round(delta_effective_avail, 4),
            "delta_usable_margin_90pct_usd": round(delta_effective_avail * 0.90, 4),
            "delta_order_margin_usd": round(delta_ord_margin, 4),
            "delta_position_margin_usd": round(delta_pos_margin, 4),
            "delta_max_portfolio_risk_usd": round(delta_max_cap, 6),
            "delta_slot_risk_usd": round(delta_slot_risk, 6),
            "delta_target_slot_risk_usd": round(delta_r_unit, 6),
            "delta_committed_risk_usd": round(delta_committed_risk_usd, 6),
            "delta_remaining_headroom_usd": round(delta_rem_headroom, 6),
            "delta_open_symbols": sorted(delta_open_symbols),
            "delta_resting_entry_orders": delta_resting_orders,
            "delta_reduce_only_sl_oids": delta_sl_oids_map,
            "delta_circuit_breaker": cb_delta,
            # Segregated Hyperliquid Risk Ledger
            "hl_equity_usd": round(hl_effective_eq, 4),
            "hl_max_portfolio_risk_usd": round(hl_max_cap, 6),
            "hl_slot_risk_usd": round(hl_slot_risk, 6),
            "hl_committed_risk_usd": round(hl_committed_risk_usd, 6),
            "hl_remaining_headroom_usd": round(hl_rem_headroom, 6),
            "hl_open_symbols": sorted(hl_open_symbols),
            "hl_circuit_breaker": cb_hl,
            # Shared metadata & live position maps
            "max_concurrent_slots": self.max_slots,
            "hl_live_positions": hl_live_pos_map,
            "delta_live_positions": delta_live_pos_map,
            "venue_positions_detail": venue_positions_detail,
            "min_confluence_score": self.min_score,
            "tc09_min_eff_r": 2.00,
            "pit18_max_sp_sl_pct": 20.0,
            "pmc_min_pct": PMC_MIN_THRESHOLD_PCT,
        }

    # -----------------------------------------------------------------------
    # Blocker #3, #4, #6 + v2.3-#4: Active Open-Position BE / Ratchet / SL Guard / Time-Stop Loop
    # -----------------------------------------------------------------------
    def reconcile_and_trail_open_positions(
        self, portfolio_state: Dict[str, Any], live_orders: bool = False
    ) -> List[Dict[str, Any]]:
        """
        Monitors all open positions & resting maker orders (Hyperliquid & Delta Exchange India):
          - Resting unfilled `post_only` maker orders (`sym in delta_resting_entry_orders` & not yet in
            `delta_live_positions`): cancelled cleanly after `self.maker_ttl_hours` (`6h` default).
          - Missing-SL Emergency Guard (v2.3 Blocker #4): if a filled live Delta position has no active
            reduce-only `stop_loss_order`, re-attaches `mark_price` SL immediately — and if SL placement
            fails, executes `close_position_market` emergency exit so zero unstopped risk can persist!
          - Stage 1 (`mark_px` reaches `TP1 = 2.25R`): Atomic SL ratchet to `entry + dir * 0.55R`.
          - Stage 2 (`mark_px` reaches `TP2 = 3.80R`): Atomic SL ratchet to `entry + dir * 1.65R`.
          - Stage 3 (`age_hours >= 44.0`): Time-stop exit via reduce-only market/IOC.
        """
        actions: List[Dict[str, Any]] = []
        db_open = self.db.get_open_positions()
        if not db_open:
            return actions

        now_utc = dt.datetime.now(dt.timezone.utc)
        hl_pos_map = portfolio_state.get("hl_live_positions", {})
        delta_pos_map = portfolio_state.get("delta_live_positions", {})
        delta_resting_map = portfolio_state.get("delta_resting_entry_orders", {})
        delta_sl_oids_map = portfolio_state.get("delta_reduce_only_sl_oids", {})

        for pos in db_open:
            sym = pos["sym"]
            ven = pos["venue"]
            hl_info = self.hl_meta.get(sym, {})
            d_info = self.delta_meta.get(sym, {})
            opened_dt = dt.datetime.strptime(pos["opened_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
            age_h = (now_utc - opened_dt).total_seconds() / 3600.0

            # Handle resting unfilled `post_only` maker entry orders on Delta Exchange India
            if ven == "DELTA_INDIA" and (sym in delta_resting_map) and (sym not in delta_pos_map):
                if age_h >= self.maker_ttl_hours:
                    r_ord = delta_resting_map[sym]
                    if live_orders and d_info:
                        self.delta_adapter.cancel_order(int(d_info["product_id"]), int(r_ord["id"]))
                    self.db.update_position_status(sym, "CANCELLED_STALE_MAKER_TTL")
                    act = {"sym": sym, "venue": ven, "action": "CANCEL_STALE_MAKER_TTL", "order_id": r_ord["id"], "age_h": round(age_h, 2)}
                    self.db.record_audit("TRAIL_MONITOR", sym, ven, "CANCEL_STALE_MAKER_TTL", float(pos["score"]), act)
                    actions.append(act)
                continue

            mark_px = (
                float(d_info.get("mark_px") or hl_info.get("mark_px") or 0.0)
                if ven == "DELTA_INDIA"
                else float(hl_info.get("mark_px") or d_info.get("mark_px") or 0.0)
            )
            if mark_px <= 0:
                continue

            dr = 1.0 if pos["direction"] == "LONG" else -1.0
            entry = float(pos["entry_px"])
            r_dist = float(pos["risk_dist"]) if float(pos["risk_dist"]) > 0 else abs(entry - float(pos["sl_px"]))
            cur_stage = int(pos.get("ratchet_stage") or 0)
            sz_dec = int(hl_info.get("sz_decimals", 2))

            if ven == "HYPERLIQUID" and sym in hl_pos_map:
                pos["size_units"] = abs(float(hl_pos_map[sym]["szi"]))
            elif ven == "DELTA_INDIA" and sym in delta_pos_map:
                pos["size_units"] = float(abs(int(delta_pos_map[sym]["size_contracts"])))
                live_sl_oid = delta_sl_oids_map.get(sym)
                if live_sl_oid:
                    pos["hl_sl_oid"] = int(live_sl_oid)
                elif live_orders and portfolio_state.get("delta_india_connected") and d_info:
                    # Production v2.3 Blocker #4: Live Delta position missing active SL -> attach or emergency market close!
                    close_side = "buy" if pos["direction"] != "LONG" else "sell"
                    c_sz = int(round(float(pos["size_units"])))
                    recovered_sl_oid = self.delta_adapter.replace_sl_trigger_atomic(
                        int(d_info["product_id"]), close_side, c_sz,
                        float(pos["sl_px"]), float(d_info["tick_size"]), None,
                    )
                    if recovered_sl_oid is None:
                        log.critical(
                            "EMERGENCY CLOSE %s on Delta India: active position (%d contracts) has NO Stop-Loss and SL placement failed!",
                            sym, c_sz,
                        )
                        self.delta_adapter.close_position_market(int(d_info["product_id"]), close_side, c_sz)
                        self.db.update_position_status(sym, "EMERGENCY_CLOSED_SL_FAILED")
                        act = {"sym": sym, "venue": ven, "action": "EMERGENCY_CLOSE_SL_FAILED", "contracts": c_sz}
                        self.db.record_audit("EMERGENCY_GUARD", sym, ven, "EMERGENCY_CLOSE_SL_FAILED", float(pos["score"]), act)
                        actions.append(act)
                        continue
                    pos["hl_sl_oid"] = int(recovered_sl_oid)
                    self.db.upsert_position(pos)

            # 1. Check 44-Hour Time-Stop Expiry
            if age_h >= 44.0:
                if live_orders:
                    if ven == "HYPERLIQUID":
                        self._close_hl_position_market(sym, pos["direction"], float(pos["size_units"]), mark_px, sz_dec)
                    elif ven == "DELTA_INDIA" and d_info:
                        close_side = "buy" if pos["direction"] != "LONG" else "sell"
                        self.delta_adapter.close_position_market(
                            int(d_info["product_id"]), close_side, int(round(float(pos["size_units"])))
                        )
                self.db.update_position_status(sym, "CLOSED_TIME_STOP_44H")
                act = {"sym": sym, "venue": ven, "action": "TIME_STOP_44H", "mark_px": mark_px, "age_h": round(age_h, 2)}
                self.db.record_audit("TRAIL_MONITOR", sym, ven, "TIME_STOP_44H", float(pos["score"]), act)
                actions.append(act)
                continue

            # 2. Check TP2 -> Lock +1.65R, or TP1 -> Lock +0.55R
            unreal_r = dr * (mark_px - entry) / max(r_dist, 1e-12)
            new_stage = cur_stage
            raw_new_sl = float(pos["sl_px"])

            if unreal_r >= 3.80 and cur_stage < 2:
                new_stage = 2
                raw_new_sl = entry + dr * 1.65 * r_dist
            elif unreal_r >= 2.25 and cur_stage < 1:
                new_stage = 1
                raw_new_sl = entry + dr * 0.55 * r_dist

            if new_stage > cur_stage:
                new_sl = (
                    round_tick_price(raw_new_sl, float(d_info.get("tick_size", 0.0001)))
                    if ven == "DELTA_INDIA" and d_info
                    else round_hl_price(raw_new_sl, sz_dec)
                )
                old_oid = pos.get("hl_sl_oid")
                ratchet_ok = True
                if live_orders:
                    if ven == "HYPERLIQUID":
                        new_oid = self._replace_hl_sl_trigger(
                            sym, pos["direction"], float(pos["size_units"]), new_sl, old_oid
                        )
                        if old_oid is not None and new_oid == old_oid:
                            ratchet_ok = False
                        else:
                            pos["hl_sl_oid"] = new_oid
                    elif ven == "DELTA_INDIA" and d_info:
                        close_side = "buy" if pos["direction"] != "LONG" else "sell"
                        new_oid = self.delta_adapter.replace_sl_trigger_atomic(
                            int(d_info["product_id"]), close_side, int(round(float(pos["size_units"]))),
                            new_sl, float(d_info["tick_size"]), old_oid,
                        )
                        if old_oid is not None and new_oid == old_oid:
                            ratchet_ok = False
                        else:
                            pos["hl_sl_oid"] = new_oid

                if ratchet_ok:
                    pos["sl_px"] = new_sl
                    pos["ratchet_stage"] = new_stage
                    self.db.upsert_position(pos)
                    act = {"sym": sym, "venue": ven, "action": f"RATCHET_STAGE_{new_stage}", "new_sl_px": new_sl, "unreal_r": round(unreal_r, 2)}
                    self.db.record_audit("TRAIL_MONITOR", sym, ven, f"RATCHET_STAGE_{new_stage}", float(pos["score"]), act)
                    actions.append(act)

        return actions

    # -----------------------------------------------------------------------
    # Blocker #1: Zero-Synthetic-Padding Paginated Real History Fetchers
    # -----------------------------------------------------------------------
    def fetch_hyperliquid_universe_snapshot(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        try:
            r = requests.post("https://api.hyperliquid.xyz/info", json={"type": "metaAndAssetCtxs"}, timeout=10)
            r.raise_for_status()
            meta, ctxs = r.json()
            for u, c in zip(meta.get("universe", []), ctxs):
                name = u["name"]
                mark = float(c.get("markPx") or 0.0)
                oracle = float(c.get("oraclePx") or mark or 1.0)
                mid = float(c.get("midPx") or mark or 0.0)
                impact = c.get("impactPxs") or [mid, mid]
                bid_px = float(impact[0]) if impact and impact[0] else mark * 0.9998
                ask_px = float(impact[1]) if len(impact) > 1 and impact[1] else mark * 1.0002
                spread_bps = max(0.5, abs(ask_px - bid_px) / max(mark, 1e-12) * 10000.0)
                out[name] = {
                    "mark_px": mark,
                    "oracle_px": oracle,
                    "spread_bps": round(spread_bps, 2),
                    "funding_1h_pct": round(float(c.get("funding") or 0.0) * 100.0, 5),
                    "oi_usd": round(float(c.get("openInterest") or 0.0) * mark, 2),
                    "sz_decimals": int(u.get("szDecimals", 2)),
                    "max_leverage": int(u.get("maxLeverage", 20)),
                }
        except Exception as e:
            log.error("Hyperliquid snapshot error: %s", e)
        self.hl_meta = out
        return out

    def _probe_binance_fapi(self) -> bool:
        if self.perp_source == "okx":
            return False
        if self.perp_source == "binance":
            return True
        if self.binance_fapi_ok is not None:
            return self.binance_fapi_ok
        try:
            r = requests.get("https://fapi.binance.com/fapi/v1/time", timeout=4)
            self.binance_fapi_ok = r.status_code == 200
        except Exception:
            self.binance_fapi_ok = False
        log.info("Perp data provider auto-probe: fapi.binance.com reachable=%s", self.binance_fapi_ok)
        return self.binance_fapi_ok

    @staticmethod
    def _okx_paginate(
        sess: requests.Session,
        url: str,
        base_params: Dict[str, str],
        cursor_key: str,
        target_bars: int,
        max_pages: int = 5,
    ) -> List[List[str]]:
        collected: Dict[int, List[str]] = {}
        cursor: Optional[int] = None
        for _ in range(max_pages):
            params = dict(base_params)
            if cursor is not None:
                params[cursor_key] = str(cursor)
            rows = []
            for attempt in range(4):
                try:
                    r = sess.get(url, params=params, timeout=10)
                    if r.status_code == 200:
                        rj = r.json()
                        if str(rj.get("code", "0")) == "0":
                            rows = rj.get("data") or []
                            break
                    if r.status_code == 429 or (r.status_code == 200 and str(r.json().get("code")) == "50011"):
                        time.sleep(0.35 * (attempt + 1))
                        continue
                    break
                except Exception:
                    time.sleep(0.25 * (attempt + 1))
            if not rows:
                break
            added = 0
            for row in rows:
                t = int(row[0])
                if t not in collected:
                    collected[t] = row
                    added += 1
            oldest = min(int(row[0]) for row in rows)
            if added == 0 or len(collected) >= target_bars:
                break
            cursor = oldest
        return [collected[k] for k in sorted(collected.keys())]

    def _fetch_single_asset_360(
        self, spec: Tuple[str, str, str, str, str, float], use_fapi: bool
    ) -> Dict[str, Any]:
        """
        Blocker #1: Fetches 840 real 1H Spot bars + full aligned real Perp OHLCV,
        Perp Taker USD, 1H Open Interest USD, and 1H L/S Ratio with ZERO synthetic padding!
        Any missing/short series sets `degraded=True` with explicit `degraded_reasons`.
        """
        hl_sym, spot_sym, fu_sym, okx_ccy, sector, scale = spec
        sess = requests.Session()
        degraded_reasons: List[str] = []
        now_ms = int(time.time() * 1000)

        # 1. Binance Vision Cash Spot 1H Klines (840 bars)
        rs = sess.get(
            "https://data-api.binance.vision/api/v3/klines",
            params={"symbol": spot_sym, "interval": "1h", "limit": 840},
            timeout=10,
        )
        if rs.status_code != 200:
            return {"sym": hl_sym, "sector": sector, "degraded": True, "degraded_reasons": [f"spot_http_{rs.status_code}"]}
        sk = rs.json()
        if not isinstance(sk, list) or len(sk) < MIN_ALIGNED_OHLC_BARS:
            return {"sym": hl_sym, "sector": sector, "degraded": True, "degraded_reasons": [f"spot_bars_{len(sk) if isinstance(sk, list) else 0}"]}

        n = len(sk)
        ts = np.array([int(x[0]) for x in sk], dtype=np.int64)
        ts_to_idx = {int(t): i for i, t in enumerate(ts)}
        sc = np.array([float(x[4]) * scale for x in sk], dtype=np.float64)
        sq = np.maximum(np.array([float(x[7]) for x in sk], dtype=np.float64), 1.0)
        sn = np.maximum(np.array([float(x[8]) for x in sk], dtype=np.float64), 1.0)
        sb = np.array([float(x[10]) for x in sk], dtype=np.float64)

        if (now_ms - int(ts[-1])) > 2.5 * 3600 * 1000:
            degraded_reasons.append("stale_spot_klines")

        # Initialize all Perp/OI/LS arrays strictly with NaN (ZERO synthetic padding!)
        fo = np.full(n, np.nan, dtype=np.float64)
        fh = np.full(n, np.nan, dtype=np.float64)
        fl = np.full(n, np.nan, dtype=np.float64)
        fc = np.full(n, np.nan, dtype=np.float64)
        fq = np.full(n, np.nan, dtype=np.float64)
        fb = np.full(n, np.nan, dtype=np.float64)
        oi_arr = np.full(n, np.nan, dtype=np.float64)
        w_ls = np.full(n, np.nan, dtype=np.float64)
        r_ls = np.full(n, np.nan, dtype=np.float64)

        perp_provider_used = "NONE"

        # 2A. Primary Windows Path: Binance UM Futures Direct (`fapi.binance.com`)
        if use_fapi:
            try:
                rf = sess.get(
                    "https://fapi.binance.com/fapi/v1/klines",
                    params={"symbol": fu_sym, "interval": "1h", "limit": 840},
                    timeout=10,
                )
                if rf.status_code == 200:
                    perp_provider_used = "BINANCE_UM_FAPI"
                    for row in rf.json():
                        idx = ts_to_idx.get(int(row[0]))
                        if idx is not None:
                            fo[idx] = float(row[1])
                            fh[idx] = float(row[2])
                            fl[idx] = float(row[3])
                            fc[idx] = float(row[4])
                            fq[idx] = max(float(row[7]), 1.0)
                            fb[idx] = float(row[10])

                    roi = sess.get(
                        "https://fapi.binance.com/futures/data/openInterestHist",
                        params={"symbol": fu_sym, "period": "1h", "limit": 500},
                        timeout=10,
                    )
                    if roi.status_code == 200:
                        for row in roi.json():
                            idx = ts_to_idx.get(int(row["timestamp"]))
                            if idx is not None and float(row["sumOpenInterestValue"]) > 0:
                                oi_arr[idx] = float(row["sumOpenInterestValue"])

                    rw = sess.get(
                        "https://fapi.binance.com/futures/data/topLongShortPositionRatio",
                        params={"symbol": fu_sym, "period": "1h", "limit": 500},
                        timeout=10,
                    )
                    if rw.status_code == 200:
                        for row in rw.json():
                            idx = ts_to_idx.get(int(row["timestamp"]))
                            if idx is not None and float(row["longShortRatio"]) > 0:
                                w_ls[idx] = float(row["longShortRatio"])

                    rr = sess.get(
                        "https://fapi.binance.com/futures/data/globalLongShortAccountRatio",
                        params={"symbol": fu_sym, "period": "1h", "limit": 500},
                        timeout=10,
                    )
                    if rr.status_code == 200:
                        for row in rr.json():
                            idx = ts_to_idx.get(int(row["timestamp"]))
                            if idx is not None and float(row["longShortRatio"]) > 0:
                                r_ls[idx] = float(row["longShortRatio"])
            except Exception as e:
                log.warning("FAPI fetch fallback on %s: %s", hl_sym, e)

        # 2B. Geo-Safe Paginated OKX V5 Path (Zero Unit Bug, Zero Fake Padding!)
        if perp_provider_used == "NONE":
            perp_provider_used = "OKX_V5_PAGINATED"
            okx_inst = f"{okx_ccy}-USDT-SWAP"

            # Paginate 840+ 1H SWAP candles (`after=...`)
            c_rows = self._okx_paginate(
                sess,
                "https://www.okx.com/api/v5/market/candles",
                {"instId": okx_inst, "bar": "1H", "limit": "300"},
                cursor_key="after",
                target_bars=850,
                max_pages=4,
            )
            for row in c_rows:
                idx = ts_to_idx.get(int(row[0]))
                if idx is not None:
                    raw_c = float(row[4])
                    p_mult = scale if (scale > 1.0 and raw_c < sc[idx] * 0.05) else 1.0
                    fo[idx] = float(row[1]) * p_mult
                    fh[idx] = float(row[2]) * p_mult
                    fl[idx] = float(row[3]) * p_mult
                    fc[idx] = raw_c * p_mult

            # Paginate 300+ 1H Perp Taker Buy/Sell Volume DIRECTLY IN USD (`unit=2` USD!)
            tk_rows = self._okx_paginate(
                sess,
                "https://www.okx.com/api/v5/rubik/stat/taker-volume-contract",
                {"instId": okx_inst, "period": "1H", "unit": "2", "limit": "100"},
                cursor_key="end",
                target_bars=300,
                max_pages=4,
            )
            if len(tk_rows) < MIN_ALIGNED_METRIC_BARS:
                # Fallback to currency-level `taker-volume` (also already in USD — NO `* fc`!)
                tk_rows = self._okx_paginate(
                    sess,
                    "https://www.okx.com/api/v5/rubik/stat/taker-volume",
                    {"ccy": okx_ccy, "instType": "CONTRACTS", "period": "1H"},
                    cursor_key="end",
                    target_bars=300,
                    max_pages=5,
                )
            for row in tk_rows:
                idx = ts_to_idx.get(int(row[0]))
                if idx is not None:
                    sell_usd = float(row[1])
                    buy_usd = float(row[2])
                    tot_usd = sell_usd + buy_usd
                    if tot_usd > 0:
                        fq[idx] = tot_usd
                        fb[idx] = buy_usd

            # Fetch 720 1H Open Interest USD bars
            oi_rows = self._okx_paginate(
                sess,
                "https://www.okx.com/api/v5/rubik/stat/contracts/open-interest-volume",
                {"ccy": okx_ccy, "period": "1H"},
                cursor_key="end",
                target_bars=720,
                max_pages=2,
            )
            for row in oi_rows:
                idx = ts_to_idx.get(int(row[0]))
                if idx is not None and float(row[1]) > 0:
                    oi_arr[idx] = float(row[1])

            # Fetch 720 1H Retail Account Long/Short Ratio bars
            ls_rows = self._okx_paginate(
                sess,
                "https://www.okx.com/api/v5/rubik/stat/contracts/long-short-account-ratio",
                {"ccy": okx_ccy, "period": "1H"},
                cursor_key="end",
                target_bars=720,
                max_pages=2,
            )
            for row in ls_rows:
                idx = ts_to_idx.get(int(row[0]))
                if idx is not None and float(row[1]) > 0:
                    r_ls[idx] = float(row[1])
                    w_ls[idx] = 1.0  # Contrarian ratio uses 1.0 / r_ls when top-trader series absent on OKX

        # Allow 1-bar forming-hour carry ONLY on index -1 if rubric endpoint lags the current unfinished hour by 1 bar
        for arr in (fq, fb, oi_arr, w_ls, r_ls):
            if np.isnan(arr[-1]) and len(arr) >= 2 and not np.isnan(arr[-2]):
                arr[-1] = arr[-2]

        # Validate exact aligned coverage (ZERO synthetic padding!)
        n_perp_ohlc = int(np.sum(~np.isnan(fc)))
        if n_perp_ohlc < MIN_ALIGNED_OHLC_BARS or np.isnan(fc[-1]):
            degraded_reasons.append(f"insufficient_perp_ohlc_{n_perp_ohlc}")

        hl_info = self.hl_meta.get(hl_sym, {})
        hl_mark = float(hl_info.get("mark_px") or 0.0)
        if hl_mark <= 0:
            degraded_reasons.append("missing_hyperliquid_mark_px")
        elif not np.isnan(fc[-1]) and abs(hl_mark - fc[-1]) / max(fc[-1], 1e-12) > 0.03:
            degraded_reasons.append("perp_mark_divergence_gt_3pct")

        return {
            "sym": hl_sym,
            "spot_sym": spot_sym,
            "fu_sym": fu_sym,
            "okx_ccy": okx_ccy,
            "sector": sector,
            "perp_provider": perp_provider_used,
            "ts": ts,
            "fo": fo, "fh": fh, "fl": fl, "fc": fc, "fq": fq, "fb": fb,
            "sc": sc, "sq": sq, "sn": sn, "sb": sb,
            "oi": oi_arr, "w_ls": w_ls, "r_ls": r_ls,
            "hl": hl_info,
            "degraded": len(degraded_reasons) > 0,
            "degraded_reasons": degraded_reasons,
        }

    def scan_universe_360(self, portfolio_state: Dict[str, Any]) -> Dict[str, Any]:
        """
        Parallel 40-asset live 360° Spot+Perp CVD scan with:
          - Blocker #4: Strict closed-bar (`[-2]` when last 1H candle is forming) `AUTO-PUNCH`
            evaluation separated from real-time (`[-1]` / `mark_px`) armed queue monitoring.
          - Blocker #5: Healthy-only cross-sectional `cs_rank` (excludes `degraded=True` assets).
          - Blocker #1 & #6: Live `mt5_q["cs"]` sizing + Delta Exchange India CLOB venue specs.
        """
        t0 = time.time()
        now_ms = int(time.time() * 1000)
        self.fetch_hyperliquid_universe_snapshot()
        self.delta_meta = self.delta_adapter.fetch_universe_snapshot()
        use_fapi = self._probe_binance_fapi()
        active_clob = str(portfolio_state.get("active_clob_venue") or self._resolve_active_clob_venue())

        raw_assets: List[Dict[str, Any]] = []
        workers = 10 if use_fapi else 4
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(self._fetch_single_asset_360, sp, use_fapi) for sp in UNIVERSE_40]
            for f in concurrent.futures.as_completed(futs):
                raw_assets.append(f.result())

        order_idx = {sp[0]: idx for idx, sp in enumerate(UNIVERSE_40)}
        raw_assets.sort(key=lambda x: order_idx.get(x["sym"], 999))

        computed: List[Dict[str, Any]] = []
        above_89_cnt = 0
        above_200_cnt = 0
        healthy_cnt = 0
        btc_state = {"fc": 0.0, "fc_cl": 0.0, "e89_4h": 0.0, "e200_4h": 0.0, "bull": False, "bear": False, "bull_cl": False, "bear_cl": False}
        closed_bar_utc_str = ""
        forming_bar_utc_str = ""

        for item in raw_assets:
            degraded_reasons = list(item.get("degraded_reasons", []))
            if item.get("degraded") and "ts" not in item:
                computed.append({"raw": item, "degraded": True, "degraded_reasons": degraded_reasons, "comp_flow": 0.0, "comp_flow_cl": 0.0})
                continue

            ts_arr = item["ts"]
            fo, fh, fl, fc = item["fo"], item["fh"], item["fl"], item["fc"]
            fq, fb = item["fq"], item["fb"]
            sc, sq, sn, sb = item["sc"], item["sq"], item["sn"], item["sb"]
            oi, w_ls, r_ls = item["oi"], item["w_ls"], item["r_ls"]

            # Blocker #4: Identify last CLOSED 1H bar (`c_i = -2` mid-hour, `-1` if exact boundary closed)
            last_ts_ms = int(ts_arr[-1])
            last_is_forming = bool(len(ts_arr) >= 25 and (now_ms < last_ts_ms + 3600_000 - 5_000))
            c_i = len(fc) - 2 if last_is_forming else len(fc) - 1
            if not closed_bar_utc_str and c_i >= 0:
                closed_bar_utc_str = dt.datetime.fromtimestamp(int(ts_arr[c_i]) / 1000.0, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                forming_bar_utc_str = dt.datetime.fromtimestamp(last_ts_ms / 1000.0, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            f_del = 2.0 * fb - fq
            s_del = 2.0 * sb - sq
            s_imb1 = s_del / np.maximum(sq, 1.0)
            f_imb1 = f_del / np.maximum(fq, 1.0)

            zf3, n_zf3 = zscore_nan_aware(sum_win_nan_aware(f_del, 3) / np.maximum(sum_win_nan_aware(fq, 3), 1.0), 96)
            zs3, _ = zscore_nan_aware(sum_win_nan_aware(s_del, 3) / np.maximum(sum_win_nan_aware(sq, 3), 1.0), 96)
            zf8, n_zf8 = zscore_nan_aware(sum_win_nan_aware(f_del, 8) / np.maximum(sum_win_nan_aware(fq, 8), 1.0), 120)
            zs8, _ = zscore_nan_aware(sum_win_nan_aware(s_del, 8) / np.maximum(sum_win_nan_aware(sq, 8), 1.0), 120)
            zs24, _ = zscore_nan_aware(sum_win_nan_aware(s_del, 24) / np.maximum(sum_win_nan_aware(sq, 24), 1.0), 168)

            spot_share = sum_win_nan_aware(sq, 6) / np.maximum(sum_win_nan_aware(sq + fq, 6), 1.0)
            z_sshare, _ = zscore_nan_aware(spot_share, 120)

            ret6 = np.full_like(fc, np.nan)
            ret6[6:] = np.log(fc[6:] / fc[:-6])
            z_ret6, _ = zscore_nan_aware(ret6, 120)

            doi4 = np.full_like(oi, np.nan)
            doi4[4:] = np.log(oi[4:] / oi[:-4])
            z_doi4, n_oi = zscore_nan_aware(doi4, 120)

            basis_bps = (fc - sc) / np.maximum(sc, 1e-12) * 10000.0
            z_basis, _ = zscore_nan_aware(basis_bps - ema_1d(basis_bps, 24), 120)

            z_ls, n_ls = zscore_nan_aware(np.log(w_ls / r_ls), 120)
            z_stkt, _ = zscore_nan_aware(np.log(np.maximum(sq / sn, 1e-6)), 120)

            # Enforce strict real-history depth checks on closed bar (ZERO synthetic fallback!)
            if n_zf8 < MIN_ALIGNED_METRIC_BARS or np.isnan(zf8[c_i]):
                degraded_reasons.append(f"perp_taker_aligned_bars_{n_zf8}_lt_{MIN_ALIGNED_METRIC_BARS}")
            if n_oi < MIN_ALIGNED_METRIC_BARS or np.isnan(z_doi4[c_i]):
                degraded_reasons.append(f"oi_aligned_bars_{n_oi}_lt_{MIN_ALIGNED_METRIC_BARS}")
            if n_ls < MIN_ALIGNED_METRIC_BARS or np.isnan(z_ls[c_i]):
                degraded_reasons.append(f"ls_aligned_bars_{n_ls}_lt_{MIN_ALIGNED_METRIC_BARS}")

            prev_c = np.empty_like(fc)
            prev_c[0] = fc[0]
            prev_c[1:] = fc[:-1]
            tr = np.maximum(fh - fl, np.maximum(np.abs(fh - prev_c), np.abs(fl - prev_c)))
            tr[0] = fh[0] - fl[0]
            atr = sum_win_nan_aware(tr, 14) / 14.0

            rng = np.maximum(fh - fl, 1e-9)
            wick_frac = (rng - np.abs(fc - fo)) / rng
            wick_ma = sum_win_nan_aware(wick_frac, 48) / 48.0
            tail_mult = float(np.clip(wick_ma[c_i] / 0.52, 0.92, 1.38)) if not np.isnan(wick_ma[c_i]) else 1.0

            vwap_num = sum_win_nan_aware(fc * fq, 24)
            vwap_den = sum_win_nan_aware(fq, 24)
            vwap24 = vwap_num / np.maximum(vwap_den, 1.0)
            std24_rt = np.nanstd(fc[-24:]) if len(fc) >= 24 else float(atr[-1] or 1.0)
            std24_cl = np.nanstd(fc[max(0, c_i - 23) : c_i + 1]) if c_i >= 23 else std24_rt
            z_vwap_rt = float(np.clip((fc[-1] - vwap24[-1]) / max(float(std24_rt), float(atr[-1] or 1e-9)), -5.0, 5.0)) if not np.isnan(vwap24[-1]) else 0.0
            z_vwap_cl = float(np.clip((fc[c_i] - vwap24[c_i]) / max(float(std24_cl), float(atr[c_i] or 1e-9)), -5.0, 5.0)) if not np.isnan(vwap24[c_i]) else 0.0

            e34_4h = ema_1d(fc, 136)
            e89_4h = ema_1d(fc, 356)
            e200_4h = ema_1d(fc, 800)

            is_deg = bool(len(degraded_reasons) > 0 or np.isnan(e200_4h[c_i]) or np.isnan(atr[c_i]))
            if not is_deg:
                healthy_cnt += 1
                if fc[c_i] > e89_4h[c_i]:
                    above_89_cnt += 1
                if fc[c_i] > e200_4h[c_i]:
                    above_200_cnt += 1

            if item["sym"] == "BTC" and not np.isnan(fc[-1]):
                btc_state = {
                    "fc": float(fc[-1]),
                    "fc_cl": float(fc[c_i]),
                    "e89_4h": float(e89_4h[-1]),
                    "e200_4h": float(e200_4h[-1]),
                    "bull": bool(fc[-1] > e89_4h[-1] * 0.985),
                    "bear": bool(fc[-1] < e89_4h[-1]),
                    "bull_cl": bool(fc[c_i] > e89_4h[c_i] * 0.985),
                    "bear_cl": bool(fc[c_i] < e89_4h[c_i]),
                }

            # Real-time features (for armed queue monitoring & dashboard display)
            val_zs3 = 0.0 if np.isnan(zs3[-1]) else float(zs3[-1])
            val_zs8 = 0.0 if np.isnan(zs8[-1]) else float(zs8[-1])
            val_zs24 = 0.0 if np.isnan(zs24[-1]) else float(zs24[-1])
            val_zls = 0.0 if np.isnan(z_ls[-1]) else float(z_ls[-1])
            comp_flow = 0.45 * val_zs3 + 0.35 * val_zs8 + 0.20 * val_zs24 + 0.50 * val_zls

            # Closed-bar features (strictly causal bar `c_i` for AUTO-PUNCH parity!)
            cl_zs3 = 0.0 if np.isnan(zs3[c_i]) else float(zs3[c_i])
            cl_zs8 = 0.0 if np.isnan(zs8[c_i]) else float(zs8[c_i])
            cl_zs24 = 0.0 if np.isnan(zs24[c_i]) else float(zs24[c_i])
            cl_zls = 0.0 if np.isnan(z_ls[c_i]) else float(z_ls[c_i])
            comp_flow_cl = 0.45 * cl_zs3 + 0.35 * cl_zs8 + 0.20 * cl_zs24 + 0.50 * cl_zls

            # Closed-bar only historical returns [c_i-240 : c_i+1] for P_MC (no partial-hour distortion!)
            sl_end = c_i + 1
            sl_beg = max(0, sl_end - 241)
            valid_tail = ~np.isnan(fc[sl_beg:sl_end])
            fc_t = fc[sl_beg:sl_end][valid_tail]
            fo_t = fo[sl_beg:sl_end][valid_tail]
            fh_t = fh[sl_beg:sl_end][valid_tail]
            fl_t = fl[sl_beg:sl_end][valid_tail]
            hourly_lrets = np.diff(np.log(np.maximum(fc_t, 1e-12))) if len(fc_t) > 30 else np.array([])
            hi_exc = np.log(np.maximum(fh_t[1:], np.maximum(fo_t[1:], fc_t[1:])) / np.maximum(np.maximum(fo_t[1:], fc_t[1:]), 1e-12)) if len(fc_t) > 30 else np.array([])
            lo_exc = np.log(np.maximum(np.minimum(fo_t[1:], fc_t[1:]), 1e-12) / np.maximum(fl_t[1:], 1e-12)) if len(fc_t) > 30 else np.array([])
            bin_24h_highs = {
                int(ts_arr[k]): float(fh[k])
                for k in range(max(0, len(ts_arr) - 26), len(ts_arr))
                if not np.isnan(fh[k]) and float(fh[k]) > 0
            }

            computed.append({
                "raw": item,
                "degraded": is_deg,
                "degraded_reasons": degraded_reasons,
                "bin_24h_highs": bin_24h_highs,
                "px": float(fc[-1]) if not np.isnan(fc[-1]) else float(sc[-1]),
                "hl_mark_px": float(item["hl"].get("mark_px") or fc[-1] or sc[-1]),
                "spot_px": float(sc[-1]),
                "atr": float(atr[c_i]) if not np.isnan(atr[c_i]) else float(sc[-1] * 0.015),
                "tail_mult": tail_mult,
                "e34_4h": float(e34_4h[-1]) if not np.isnan(e34_4h[-1]) else float(sc[-1]),
                "e89_4h": float(e89_4h[-1]) if not np.isnan(e89_4h[-1]) else float(sc[-1]),
                "e200_4h": float(e200_4h[-1]) if not np.isnan(e200_4h[-1]) else float(sc[-1]),
                "vwap24": float(vwap24[-1]) if not np.isnan(vwap24[-1]) else float(sc[-1]),
                "zf3": 0.0 if np.isnan(zf3[c_i]) else float(zf3[c_i]),
                "zs3": cl_zs3,
                "zf8": 0.0 if np.isnan(zf8[c_i]) else float(zf8[c_i]),
                "zs8": cl_zs8,
                "zs24": cl_zs24,
                "z_sshare": 0.0 if np.isnan(z_sshare[c_i]) else float(z_sshare[c_i]),
                "z_ret6": 0.0 if np.isnan(z_ret6[c_i]) else float(z_ret6[c_i]),
                "z_doi4": 0.0 if np.isnan(z_doi4[c_i]) else float(z_doi4[c_i]),
                "basis_bps": 0.0 if np.isnan(basis_bps[-1]) else float(basis_bps[-1]),
                "z_basis": 0.0 if np.isnan(z_basis[c_i]) else float(z_basis[c_i]),
                "z_ls": cl_zls,
                "z_stkt": 0.0 if np.isnan(z_stkt[c_i]) else float(z_stkt[c_i]),
                "z_vwap": z_vwap_rt,
                "s_imb1": 0.0 if np.isnan(s_imb1[-1]) else float(s_imb1[-1]),
                "f_imb1": 0.0 if np.isnan(f_imb1[-1]) else float(f_imb1[-1]),
                "spot_cvd_8h_usd": float(np.nansum(s_del[c_i - 7 : c_i + 1])),
                "perp_cvd_8h_usd": float(np.nansum(f_del[c_i - 7 : c_i + 1])),
                "spot_cvd_24h_usd": float(np.nansum(s_del[c_i - 23 : c_i + 1])),
                "perp_cvd_24h_usd": float(np.nansum(f_del[c_i - 23 : c_i + 1])),
                # Real-time structure windows (for armed limit/stop queue monitoring)
                "hi_10": float(np.nanmax(fh[-11:-1])),
                "lo_10": float(np.nanmin(fl[-11:-1])),
                "hi_18": float(np.nanmax(fh[-19:-1])),
                "lo_18": float(np.nanmin(fl[-19:-1])),
                "sw_hi3": float(np.nanmax(fh[-3:])),
                # Closed-bar (`c_i`) structure & candle state (Blocker #4 AUTO-PUNCH parity!)
                "closed": {
                    "fc": float(fc[c_i]),
                    "fo": float(fo[c_i]),
                    "e34_4h": float(e34_4h[c_i]),
                    "e89_4h": float(e89_4h[c_i]),
                    "e200_4h": float(e200_4h[c_i]),
                    "atr": float(atr[c_i]),
                    "z_vwap": z_vwap_cl,
                    "s_imb1": 0.0 if np.isnan(s_imb1[c_i]) else float(s_imb1[c_i]),
                    "hi_10": float(np.nanmax(fh[c_i - 10 : c_i])),
                    "hi_18": float(np.nanmax(fh[c_i - 18 : c_i])),
                    "lo_18": float(np.nanmin(fl[c_i - 18 : c_i])),
                    "sw_hi3": float(np.nanmax(fh[max(0, c_i - 2) : c_i + 1])),
                    "up_wick": float((fh[c_i] - max(fo[c_i], fc[c_i])) / max(fh[c_i] - fl[c_i], 1e-9)),
                    "bear_candle": bool(fc[c_i] < fo[c_i]),
                    "bull_candle": bool(fc[c_i] > fo[c_i]),
                    "body_atr": float(abs(fc[c_i] - fo[c_i]) / max(atr[c_i], 1e-12)),
                },
                "comp_flow": comp_flow,
                "comp_flow_cl": comp_flow_cl,
                "hourly_lrets": hourly_lrets,
                "hi_exc": hi_exc,
                "lo_exc": lo_exc,
            })

        denom_a = max(1, healthy_cnt)
        mkt_b89 = above_89_cnt / denom_a
        mkt_b200 = above_200_cnt / denom_a

        # Blocker #5: Compute cross-sectional ranks STRICTLY across healthy (`not degraded`) assets!
        ranks_cl = np.full(len(computed), 0.5, dtype=np.float64)
        ranks_rt = np.full(len(computed), 0.5, dtype=np.float64)
        healthy_idxs = [i for i, c in enumerate(computed) if not c["degraded"]]
        if len(healthy_idxs) > 1:
            denom_rk = float(len(healthy_idxs) - 1)
            r_cl_vals = np.argsort(np.argsort(np.array([computed[i]["comp_flow_cl"] for i in healthy_idxs]))) / denom_rk
            r_rt_vals = np.argsort(np.argsort(np.array([computed[i]["comp_flow"] for i in healthy_idxs]))) / denom_rk
            for pos_j, orig_i in enumerate(healthy_idxs):
                ranks_cl[orig_i] = r_cl_vals[pos_j]
                ranks_rt[orig_i] = r_rt_vals[pos_j]

        macro_regime = (
            "MACRO_BEAR_WATERFALL"
            if (mkt_b200 <= 0.45 and mkt_b89 <= 0.45 and btc_state["bear_cl"])
            else ("MACRO_BULL_EXPANSION" if (mkt_b200 >= 0.45 and mkt_b89 >= 0.48 and btc_state["bull_cl"]) else "MACRO_TRANSITION_SELECTIVE")
        )

        log.info(
            "Fetched & verified 360° streams in %.2fs: healthy=%d/%d (degraded=%d) | ClosedBar=%s | Regime=%s",
            time.time() - t0, healthy_cnt, len(computed), len(computed) - healthy_cnt, closed_bar_utc_str, macro_regime,
        )

        # Production Fix #1 + v2.3 Blockers #1, #2, #3, #5: Segregated Risk & Margin Budgets
        hl_max_slot_risk_usd = float(portfolio_state.get("hl_slot_risk_usd", portfolio_state["max_slot_risk_usd"]))
        hl_rem_headroom_usd = float(portfolio_state.get("hl_remaining_headroom_usd", portfolio_state["remaining_risk_headroom_usd"]))
        delta_max_portfolio_risk_usd = float(portfolio_state.get("delta_max_portfolio_risk_usd", portfolio_state["max_portfolio_risk_usd"]))
        delta_max_slot_risk_usd = float(portfolio_state.get("delta_slot_risk_usd", portfolio_state["max_slot_risk_usd"]))
        delta_rem_headroom_usd = float(portfolio_state.get("delta_remaining_headroom_usd", portfolio_state["remaining_risk_headroom_usd"]))
        delta_avail_bal_usd = float(portfolio_state.get("delta_available_balance_usd", portfolio_state.get("delta_equity_usd", 0.0)))
        delta_usable_margin_90pct = max(0.0, delta_avail_bal_usd * 0.90)
        mt5_max_slot_risk_usd = float(portfolio_state.get("mt5_slot_risk_usd", portfolio_state["max_slot_risk_usd"]))
        mt5_rem_headroom_usd = float(portfolio_state.get("mt5_remaining_headroom_usd", portfolio_state["remaining_risk_headroom_usd"]))
        mt5_free_margin = float(portfolio_state.get("mt5_free_margin_usd", 0.0))
        mt5_open_syms_set = set(portfolio_state.get("mt5_open_symbols", []))
        mt5_cb_state = portfolio_state.get("mt5_circuit_breaker") or portfolio_state["circuit_breaker"]
        mt5_cb_tripped = bool(mt5_cb_state.get("tripped", False))
        mt5_srv_dt_default, _ = self._get_mt5_server_datetime()

        asset_payloads: List[Dict[str, Any]] = []
        for idx, c in enumerate(computed):
            sym = c["raw"]["sym"]
            sector = c["raw"]["sector"]
            if c["degraded"] and "px" not in c:
                continue

            rk = float(ranks_cl[idx])
            px = c["hl_mark_px"] if c["hl_mark_px"] > 0 else c["px"]
            at = c["atr"] * c["tail_mult"]
            hl_info = c["raw"]["hl"]
            hl_spread_bps = float(hl_info.get("spread_bps", 2.0))
            sz_dec = int(hl_info.get("sz_decimals", 2))
            d_info = self.delta_meta.get(sym, {})

            sc_s_exh = (
                0.42 * (c["zf8"] - c["zs8"]) + 0.42 * (c["z_ret6"] - c["zs8"])
                + 0.35 * c["z_basis"] - 0.30 * c["z_ls"] + 0.35 * c["closed"]["z_vwap"] - 0.18 * c["z_sshare"]
            )
            sc_s_mom = (
                -0.50 * c["zs8"] - 0.30 * c["zf8"] + 0.35 * max(0.0, c["z_doi4"])
                + 0.25 * max(0.0, c["z_stkt"]) + 0.55 * (0.5 - rk) - 0.18 * c["z_ls"]
            )
            sc_l_mom = (
                0.50 * c["zs8"] + 0.30 * c["zf8"] + 0.35 * max(0.0, c["z_doi4"])
                + 0.25 * max(0.0, c["z_stkt"]) + 0.55 * (rk - 0.5)
                + 0.18 * max(0.0, c["z_sshare"]) + 0.18 * c["z_ls"]
            )

            # Blocker #4: Evaluate E1/E2/E3 AUTO-PUNCH STRICTLY on last CLOSED 1H bar (`c["closed"]`)!
            cl = c["closed"]
            fc_cl = cl["fc"]
            asset_bear_cl = (not c["degraded"]) and (fc_cl < cl["e89_4h"]) and (fc_cl < cl["e200_4h"]) and (mkt_b200 <= 0.45) and (mkt_b89 <= 0.45) and btc_state["bear_cl"]
            asset_bull_cl = (not c["degraded"]) and (fc_cl > cl["e89_4h"]) and (cl["e34_4h"] > cl["e200_4h"]) and (mkt_b200 >= 0.45) and (mkt_b89 >= 0.48) and btc_state["bull_cl"]

            bear_bos_cl = (cl["sw_hi3"] > cl["hi_10"]) and (fc_cl < cl["hi_10"]) and cl["bear_candle"] and ((cl["s_imb1"] < 0) or (cl["up_wick"] > 0.42))
            bear_brk_cl = (fc_cl < cl["lo_18"]) and cl["bear_candle"] and (cl["body_atr"] > 0.32) and (cl["s_imb1"] < -0.015)
            bull_brk_cl = (fc_cl > cl["hi_18"]) and cl["bull_candle"] and (cl["body_atr"] > 0.32) and (cl["s_imb1"] > 0.015)

            # Live intrabar drift guard: ensure current mark `px` hasn't drifted > 1.2 * ATR against closed-bar signal
            drift_ok_short = px <= fc_cl + 1.20 * at
            drift_ok_long = px >= fc_cl - 1.20 * at

            e1_live = asset_bear_cl and bear_bos_cl and (cl["z_vwap"] > 0.65) and (sc_s_exh >= 0.85) and drift_ok_short
            e2_live = asset_bear_cl and bear_brk_cl and (rk <= 0.45) and (cl["z_vwap"] > -2.1) and (sc_s_mom >= 1.40) and drift_ok_short
            e3_live = asset_bull_cl and bull_brk_cl and (rk >= 0.55) and (cl["z_vwap"] < 2.1) and (sc_l_mom >= 1.45) and drift_ok_long

            legend_info = self.legend_map.get(sym)
            has_real_legend = legend_info is not None and legend_info["bucket_count"] > 0
            whale_info = self.whale_map.get(sym)
            overlay_bonus = (1.8 if has_real_legend else 0.0) + (1.2 if whale_info else 0.0)

            if c["degraded"]:
                direction = "SHORT" if px < c["e89_4h"] else "LONG"
                engine = "DEGRADED_DATA_EXCLUDED"
                trigger_mode = "EXCLUDED_MISSING_HISTORY"
                entry_px = px
                conf_score = 0.0
            elif e1_live or e2_live or e3_live:
                if e1_live:
                    direction = "SHORT"
                    engine = "E1_BEAR_EXHAUSTION_SWEEP"
                    nrat = sc_s_exh / 0.85
                    trigger_mode = "MARKET_NOW_BOS_CONFIRMED"
                elif e2_live:
                    direction = "SHORT"
                    engine = "E2_BEAR_LAGGARD_BREAKDOWN"
                    nrat = sc_s_mom / 1.40
                    trigger_mode = "MARKET_NOW_BRK_CONFIRMED"
                else:
                    direction = "LONG"
                    engine = "E3_BULL_LEADER_IGNITION"
                    nrat = sc_l_mom / 1.45
                    trigger_mode = "MARKET_NOW_IGNITION_CONFIRMED"
                entry_px = px
                conf_score = round(min(99.4, 60.0 + 16.5 * nrat + overlay_bonus), 1)
            else:
                if px < c["e89_4h"] and mkt_b200 <= 0.45:
                    direction = "SHORT"
                    if sc_s_exh / 0.85 >= sc_s_mom / 1.40:
                        engine = "E1_BEAR_EXHAUSTION_SWEEP"
                        nrat = max(0.25, sc_s_exh / 0.85)
                        raw_lim = max(c["hi_10"], c["vwap24"] + 0.75 * c["atr"], px * 1.005)
                        entry_px = max(px * 1.004, min(c["e89_4h"] * 1.002, raw_lim))
                        trigger_mode = "ARMED_SWEEP_BOS_LIMIT"
                    else:
                        engine = "E2_BEAR_LAGGARD_BREAKDOWN"
                        nrat = max(0.25, sc_s_mom / 1.40)
                        entry_px = min(c["lo_18"] * 0.999, px * 0.994)
                        trigger_mode = "ARMED_BREAKDOWN_STOP"
                    conf_score = round(min(92.5, max(35.0, 54.0 + 15.0 * nrat + overlay_bonus)), 1)
                elif px >= c["e89_4h"] and mkt_b200 <= 0.45:
                    direction = "SHORT"
                    engine = "STAND_ASIDE_HTF_CONFLICT"
                    entry_px = min(c["e89_4h"] * 0.992, c["lo_18"] * 0.998)
                    trigger_mode = "STAND_ASIDE_ABOVE_EMA89"
                    conf_score = round(38.0 + min(12.0, max(0.0, 6.0 * (sc_s_exh + sc_s_mom))), 1)
                else:
                    direction = "LONG"
                    engine = "E3_BULL_LEADER_IGNITION"
                    nrat = max(0.25, sc_l_mom / 1.45)
                    entry_px = max(c["hi_18"] * 1.001, px * 1.006)
                    trigger_mode = "ARMED_IGNITION_STOP"
                    conf_score = round(min(92.5, max(35.0, 54.0 + 15.0 * nrat + overlay_bonus)), 1)

            dr_num = 1.0 if direction == "LONG" else -1.0
            min_dist = entry_px * 0.0085
            max_dist = entry_px * 0.0750
            sw_ref_src = cl["sw_hi3"] if (e1_live or e2_live or e3_live) else c["sw_hi3"]
            if engine == "E1_BEAR_EXHAUSTION_SWEEP":
                sw_ref = sw_ref_src if sw_ref_src <= entry_px * 1.045 else entry_px + 1.40 * at
                risk_dist = min(max_dist, max(max(sw_ref + 0.35 * at, entry_px + 1.65 * at) - entry_px, min_dist))
            else:
                risk_dist = min(max_dist, max(1.65 * at, min_dist))

            entry_px = round_hl_price(entry_px, sz_dec)
            sl_px = round_hl_price(entry_px - dr_num * risk_dist, sz_dec)

            if direction == "LONG":
                tp1_px = round_hl_price(entry_px + 2.25 * risk_dist, sz_dec)
                tp2_px = round_hl_price(entry_px + 3.80 * risk_dist, sz_dec)
                tp3_px = round_hl_price(entry_px + 5.50 * risk_dist, sz_dec)
            else:
                tp1_px = round_hl_price(max(entry_px * 0.025, entry_px - 2.25 * risk_dist), sz_dec)
                tp2_px = round_hl_price(max(entry_px * 0.022, entry_px - 3.80 * risk_dist), sz_dec)
                tp3_px = round_hl_price(max(entry_px * 0.021, entry_px - 5.50 * risk_dist), sz_dec)

            # Separate Hyperliquid [TC-09], [PIT-18], & Segregated HL Risk Sizing
            hl_rt_cost = entry_px * (0.00070 + (hl_spread_bps / 10000.0))
            hl_half_sp = entry_px * (hl_spread_bps / 20000.0)
            hl_tp1_eff_r = round((abs(tp1_px - entry_px) - hl_rt_cost) / max(risk_dist + hl_half_sp, 1e-12), 2)
            hl_sp_sl_pct = round((entry_px * (hl_spread_bps / 10000.0)) / max(risk_dist, 1e-12) * 100.0, 2)
            hl_tc09_pass = bool(hl_tp1_eff_r >= 2.00)
            hl_pit18_pass = bool(hl_sp_sl_pct <= 20.0)

            conv_mult = 1.00 if conf_score >= 86.0 else 0.85
            clob_conv = 1.00 if self.clob_fixed_risk_usd > 0.0 else conv_mult
            hl_slot_risk_usd = min(hl_max_slot_risk_usd * clob_conv, hl_max_slot_risk_usd, max(0.0, hl_rem_headroom_usd))
            hl_units = round_hl_size(hl_slot_risk_usd / max(risk_dist, 1e-12), sz_dec)
            notional_usd = round(hl_units * entry_px, 2)

            # Production v2.3 Blockers #1, #2, #3, #4:
            # Delta Exchange India Fixed/Segregated Risk + Safe Isolated Leverage + `available_balance * 0.90` Margin Gate!
            delta_slot_risk_usd = min(delta_max_slot_risk_usd * clob_conv, delta_max_slot_risk_usd, max(0.0, delta_rem_headroom_usd))
            if d_info:
                d_sp_bps = float(d_info["spread_bps"])
                # v2.3 Blocker #4: Atomic `post_only` GTC maker entry (2 bps) + GTC maker TP (2 bps) = 4.0 bps fees
                d_rt_fee = 2.0 * float(d_info["maker_fee"])
                d_rt_cost = entry_px * d_rt_fee
                d_half_sp = entry_px * (d_sp_bps / 20000.0)
                d_tp1_eff_r = round((abs(tp1_px - entry_px) - d_rt_cost) / max(risk_dist + d_half_sp, 1e-12), 2)
                d_sp_sl_pct = round((entry_px * (d_sp_bps / 10000.0)) / max(risk_dist, 1e-12) * 100.0, 2)
                d_cv = float(d_info["contract_value"])
                d_mm_frac = float(d_info.get("maintenance_margin_frac", 0.005))
                d_max_lev = int(d_info.get("max_leverage", 50))
                sl_frac_pct = risk_dist / max(entry_px, 1e-12)
                safe_lev = compute_safe_delta_isolated_leverage(sl_frac_pct, d_mm_frac, d_max_lev)

                one_contract_stop_usd = risk_dist * d_cv
                one_contract_notional_usd = entry_px * d_cv
                # Upfront isolated margin at `safe_lev` + round-trip taker fee reserve
                one_contract_margin_usd = one_contract_notional_usd * ((1.0 / float(safe_lev)) + 2.0 * float(d_info["taker_fee"]))
                if (
                    one_contract_stop_usd <= 0
                    or one_contract_margin_usd <= 0
                    or delta_max_portfolio_risk_usd + 1e-12 < one_contract_stop_usd
                    or delta_slot_risk_usd + 1e-12 < one_contract_stop_usd
                    or delta_usable_margin_90pct + 1e-12 < one_contract_margin_usd
                ):
                    d_contracts = 0
                else:
                    max_c_risk = int(math.floor((delta_slot_risk_usd + 1e-12) / one_contract_stop_usd))
                    max_c_margin = int(math.floor((delta_usable_margin_90pct + 1e-12) / one_contract_margin_usd))
                    d_contracts = max(0, min(max_c_risk, max_c_margin))
                req_margin_usd = d_contracts * one_contract_margin_usd
                margin_gate_pass = bool(d_contracts >= 1 and req_margin_usd <= delta_usable_margin_90pct + 1e-9)
                delta_spec = {
                    "listed": True,
                    "delta_symbol": d_info["delta_symbol"],
                    "product_id": int(d_info["product_id"]),
                    "contract_value": d_cv,
                    "tick_size": float(d_info["tick_size"]),
                    "spread_bps": d_sp_bps,
                    "execution_mode": "ATOMIC_POST_ONLY_GTC_BRACKET",
                    "safe_isolated_leverage": safe_lev,
                    "max_exchange_leverage": d_max_lev,
                    "maintenance_margin_pct": round(d_mm_frac * 100.0, 3),
                    "est_liq_dist_pct": round(((1.0 / float(safe_lev)) - d_mm_frac) * 100.0, 3),
                    "tp1_eff_r_net": d_tp1_eff_r,
                    "sp_over_sl_pct": d_sp_sl_pct,
                    "tc09_pass": bool(d_tp1_eff_r >= 2.00),
                    "pit18_pass": bool(d_sp_sl_pct <= 20.0),
                    "one_contract_stop_usd": round(one_contract_stop_usd, 6),
                    "one_contract_notional_usd": round(one_contract_notional_usd, 4),
                    "one_contract_margin_usd": round(one_contract_margin_usd, 4),
                    "required_margin_usd": round(req_margin_usd, 4),
                    "usable_margin_90pct_usd": round(delta_usable_margin_90pct, 4),
                    "margin_gate_pass": margin_gate_pass,
                    "delta_slot_risk_usd": round(delta_slot_risk_usd, 6),
                    "size_contracts": d_contracts,
                }
            else:
                delta_spec = {
                    "listed": False, "delta_symbol": "UNLISTED_DELTA_INDIA", "product_id": 0,
                    "contract_value": 0.0, "tick_size": 0.0, "spread_bps": -1.0,
                    "execution_mode": "UNLISTED",
                    "safe_isolated_leverage": 1, "max_exchange_leverage": 1,
                    "maintenance_margin_pct": 0.0, "est_liq_dist_pct": 0.0,
                    "tp1_eff_r_net": 0.0, "sp_over_sl_pct": 999.0,
                    "tc09_pass": False, "pit18_pass": False,
                    "one_contract_stop_usd": 0.0, "one_contract_notional_usd": 0.0,
                    "one_contract_margin_usd": 0.0, "required_margin_usd": 0.0,
                    "usable_margin_90pct_usd": round(delta_usable_margin_90pct, 4),
                    "margin_gate_pass": False,
                    "delta_slot_risk_usd": round(delta_slot_risk_usd, 6),
                    "size_contracts": 0,
                }

            active_slot_risk_usd = round(delta_slot_risk_usd if active_clob == "DELTA_INDIA" else hl_slot_risk_usd, 4)

            # Blocker #1 & #2 + Production Fixes #1, #5, & v2.3-#5:
            # Segregated FundedNext MT5 #11808165 Risk (`$4,711.40` fallback) + Short SL `(MT5 Ask - Bin High)` Padding + Swap Guard!
            mt5_slot_risk_eff = round(min(mt5_max_slot_risk_usd * conv_mult, mt5_max_slot_risk_usd, max(0.0, mt5_rem_headroom_usd)), 2)
            mt5_q = self.get_mt5_live_symbol_quote(sym, entry_px, bin_24h_highs=c.get("bin_24h_highs"))
            mt5_exists = bool(mt5_q["exists"])
            mt5_whitelist = bool(mt5_q["whitelist"])
            mt5_sp_bps = mt5_q["spread_bps"]
            mt5_digits = int(mt5_q.get("digits", 2) or 2)
            mt5_short_sl_pad = float(mt5_q.get("short_sl_pad", 0.0) or 0.0) if direction == "SHORT" else 0.0
            mt5_entry_px = round(float(entry_px), mt5_digits)
            mt5_sl_px = round(float(sl_px) + mt5_short_sl_pad, mt5_digits) if direction == "SHORT" else round(float(sl_px), mt5_digits)
            mt5_tp1_px = round(float(tp1_px), mt5_digits)
            mt5_tp2_px = round(float(tp2_px), mt5_digits)
            mt5_tp3_px = round(float(tp3_px), mt5_digits)
            mt5_risk_dist = max(abs(mt5_entry_px - mt5_sl_px), 1e-12)

            if mt5_exists and mt5_sp_bps is not None:
                mt5_rt_cost = mt5_entry_px * (0.00020 + (mt5_sp_bps / 10000.0))
                mt5_half_sp = 0.0 if direction == "SHORT" else (mt5_entry_px * (mt5_sp_bps / 20000.0))
                mt5_tp1_eff_r = round((abs(mt5_tp1_px - mt5_entry_px) - mt5_rt_cost) / max(mt5_risk_dist + mt5_half_sp, 1e-12), 2)
                mt5_sp_sl_pct = round((mt5_entry_px * (mt5_sp_bps / 10000.0)) / max(mt5_risk_dist, 1e-12) * 100.0, 2)
                mt5_tc09_pass = bool(mt5_tp1_eff_r >= 2.00)
                mt5_pit18_pass = bool(mt5_sp_sl_pct <= 20.0)
            else:
                mt5_tp1_eff_r = 0.0
                mt5_sp_sl_pct = 999.0
                mt5_tc09_pass = False
                mt5_pit18_pass = False

            live_cs = float(mt5_q["cs"])
            v_min = max(0.01, float(mt5_q.get("vol_min", 0.01)))
            v_step = max(0.01, float(mt5_q.get("vol_step", 0.01)))
            v_max = max(v_min, float(mt5_q.get("vol_max", 100.0)))
            if mt5_exists and live_cs > 0:
                risk_per_1_lot = (
                    _calc_mt5_risk_usd(
                        mt5 if HAS_LOCAL_MT5 else None,
                        mt5_q["mt5_symbol"],
                        direction == "LONG",
                        1.0,
                        float(mt5_entry_px),
                        float(mt5_sl_px),
                        float(mt5_entry_px),
                        None,
                    )
                    if (HAS_LOCAL_MT5 and mt5 is not None)
                    else (float(mt5_risk_dist) * live_cs)
                )
                if risk_per_1_lot <= 0:
                    risk_per_1_lot = float(mt5_risk_dist) * max(live_cs, 1e-12)
                raw_mt5_lots = mt5_slot_risk_eff / max(risk_per_1_lot, 1e-12)
                stepped_mt5_lots = math.floor(raw_mt5_lots / v_step + 1e-9) * v_step
                # Fail closed on MT5 lot sizing if even `v_min` exceeds `1.15x` of `mt5_max_slot_risk_usd`
                if v_min * risk_per_1_lot > mt5_max_slot_risk_usd * 1.15 or mt5_slot_risk_eff <= 0:
                    mt5_sized_lots = 0.0
                else:
                    mt5_sized_lots = round(min(v_max, max(v_min, stepped_mt5_lots)), 2)
                mt5_est_notional = mt5_sized_lots * live_cs * mt5_entry_px
            else:
                risk_per_1_lot = 0.0
                mt5_sized_lots = 0.0
                mt5_est_notional = 0.0

            mt5_margin_req_usd = mt5_est_notional * float(mt5_q.get("margin_rate", 1.0))
            mt5_1to1_margin_ok = bool(mt5_sized_lots > 0 and mt5_margin_req_usd <= (mt5_free_margin * 0.85))

            # Production Fix #5: Stop-Overnight-Swap Guard on MT5 Crypto Proposals (`BTCUSD`, `ETHUSD`, `XLMUSD`)
            srv_ep = int(mt5_q.get("server_epoch", 0) or 0)
            sym_srv_dt = (
                dt.datetime.fromtimestamp(srv_ep, dt.timezone.utc) if srv_ep > 1_600_000_000 else mt5_srv_dt_default
            )
            in_rollover_blk = is_in_mt5_rollover_window(sym_srv_dt, self.mt5_rollover_window)
            est_swap_usd, swap_mult, swap_src = (
                estimate_mt5_overnight_swap_usd(mt5_q, direction, entry_px, mt5_sized_lots, sym_srv_dt)
                if (mt5_exists and mt5_sized_lots > 0)
                else (0.0, 1, "NOT_APPLICABLE")
            )
            swap_r_drag = round(max(0.0, -est_swap_usd) / max(mt5_slot_risk_eff, 0.01), 3)
            mt5_tp1_eff_r_after_swap = round(mt5_tp1_eff_r - swap_r_drag, 2)

            mt5_swap_guard_pass = True
            mt5_swap_veto_reason = "SWAP_OK"
            near_rollover_hold_zone = bool(sym_srv_dt.hour >= 19 or sym_srv_dt.hour == 0)
            min_eff_r_post_swap = 2.00 if near_rollover_hold_zone else 1.85
            if mt5_exists and mt5_whitelist:
                if in_rollover_blk:
                    mt5_swap_guard_pass = False
                    mt5_swap_veto_reason = f"MT5_ROLLOVER_BLACKOUT_{sym_srv_dt.strftime('%H:%M')}"
                elif (not self.allow_mt5_crypto_overnight) and near_rollover_hold_zone:
                    mt5_swap_guard_pass = False
                    mt5_swap_veto_reason = "MT5_CRYPTO_OVERNIGHT_DISABLED"
                elif est_swap_usd < 0 and (
                    swap_r_drag > self.mt5_max_swap_r or mt5_tp1_eff_r_after_swap < min_eff_r_post_swap
                ):
                    mt5_swap_guard_pass = False
                    mt5_swap_veto_reason = f"MT5_OVERNIGHT_SWAP_VETO({est_swap_usd:+.2f}USD={swap_r_drag:.2f}R)"

            mt5_tech_eligible = bool(
                (sym not in mt5_open_syms_set)
                and mt5_exists
                and mt5_whitelist
                and mt5_tc09_pass
                and mt5_pit18_pass
                and mt5_1to1_margin_ok
                and mt5_swap_guard_pass
            )
            mt5_proposal_eligible = bool((not mt5_cb_tripped) and mt5_tech_eligible)
            mt5_desktop_review_visible = mt5_tech_eligible

            clob_prefix = "DELTA_INDIA" if active_clob == "DELTA_INDIA" else "HL"
            clob_only_label = "DELTA_INDIA_ONLY" if active_clob == "DELTA_INDIA" else "HYPERLIQUID_ONLY"
            if mt5_proposal_eligible:
                venue_route = f"{clob_prefix}_EXEC_PLUS_MT5_PROPOSAL"
            elif mt5_cb_tripped and mt5_tech_eligible:
                venue_route = f"{clob_prefix}_EXEC_MT5_REVIEW_ONLY (MT5_CB_TRIPPED)"
            elif mt5_exists and not mt5_whitelist:
                venue_route = f"{clob_only_label} (MT5_SPREAD_WHITELIST_VETO)"
            elif mt5_exists and not mt5_swap_guard_pass:
                venue_route = f"{clob_only_label} ({mt5_swap_veto_reason})"
            elif mt5_exists and not mt5_pit18_pass:
                venue_route = f"{clob_only_label} (MT5_PIT18_SPREAD_VETO)"
            elif mt5_exists and not mt5_tc09_pass:
                venue_route = f"{clob_only_label} (MT5_TC09_NET_R_VETO)"
            elif mt5_exists and not mt5_1to1_margin_ok:
                venue_route = f"{clob_only_label} (MT5_1TO1_MARGIN_OR_LOT_CAP)"
            else:
                venue_route = clob_only_label

            p_ig, p_mc = driftless_ig_and_zero_mean_mc(
                entry_px, tp1_px, sl_px, c["hourly_lrets"], c["hi_exc"], c["lo_exc"], horizon_h=44
            )
            pmc_pass = bool(p_mc >= PMC_MIN_THRESHOLD_PCT)

            active_tc09_pass = delta_spec["tc09_pass"] if active_clob == "DELTA_INDIA" else hl_tc09_pass
            active_pit18_pass = delta_spec["pit18_pass"] if active_clob == "DELTA_INDIA" else hl_pit18_pass
            active_tp1_eff_r = delta_spec["tp1_eff_r_net"] if active_clob == "DELTA_INDIA" else hl_tp1_eff_r
            active_sp_bps = delta_spec["spread_bps"] if active_clob == "DELTA_INDIA" else hl_spread_bps
            active_sp_sl_pct = delta_spec["sp_over_sl_pct"] if active_clob == "DELTA_INDIA" else hl_sp_sl_pct

            prec = max(2, min(6, int(-math.floor(math.log10(max(entry_px, 1e-8)))) + 4))
            asset_payloads.append({
                "sym": sym,
                "sector": sector,
                "degraded": c["degraded"],
                "degraded_reasons": c["degraded_reasons"],
                "perp_provider": c["raw"].get("perp_provider", "UNKNOWN"),
                "live_px": round(px, prec),
                "spot_px": round(c["spot_px"], prec),
                "ema89_4h": round(c["e89_4h"], prec),
                "ema200_4h": round(c["e200_4h"], prec),
                "dist_ema89_pct": round((px - c["e89_4h"]) / max(c["e89_4h"], 1e-12) * 100.0, 2),
                "htf_bias": "BEARISH" if px < c["e89_4h"] else "BULLISH",
                "direction": direction,
                "engine": engine,
                "trigger_mode": trigger_mode,
                "is_live_market_trigger": trigger_mode.startswith("MARKET_NOW"),
                "confluence_score": conf_score,
                "cs_flow_percentile": round(rk * 100.0, 1),
                "features_360": {
                    "zs8_spot_cvd": round(c["zs8"], 2),
                    "zf8_perp_cvd": round(c["zf8"], 2),
                    "perp_minus_spot_div": round(c["zf8"] - c["zs8"], 2),
                    "price_minus_spot_exh": round(c["z_ret6"] - c["zs8"], 2),
                    "basis_bps": round(c["basis_bps"], 2),
                    "z_basis": round(c["z_basis"], 2),
                    "z_doi4": round(c["z_doi4"], 2),
                    "z_whale_vs_retail_ls": round(c["z_ls"], 2),
                    "z_spot_whale_ticket": round(c["z_stkt"], 2),
                    "z_spot_vol_share": round(c["z_sshare"], 2),
                    "z_vwap24": round(c["z_vwap"], 2),
                    "spot_cvd_8h_usd": round(c["spot_cvd_8h_usd"], 0),
                    "perp_cvd_8h_usd": round(c["perp_cvd_8h_usd"], 0),
                    "spot_cvd_24h_usd": round(c["spot_cvd_24h_usd"], 0),
                    "perp_cvd_24h_usd": round(c["perp_cvd_24h_usd"], 0),
                    "hl_funding_1h_pct": hl_info.get("funding_1h_pct", 0.0),
                    "hl_oi_usd": hl_info.get("oi_usd", 0.0),
                },
                "trade_spec": {
                    "entry_px": entry_px,
                    "sl_px": sl_px,
                    "tp1_px": tp1_px,
                    "tp2_px": tp2_px,
                    "tp3_px": tp3_px,
                    "risk_dist": round(risk_dist, 8),
                    "sl_pct": round(risk_dist / max(entry_px, 1e-12) * 100.0, 2),
                    "scale_out_plan": "50% @ TP1 (2.25R, lock +0.55R) | 30% @ TP2 (3.80R, lock +1.65R) | 20% @ TP3 (5.50R)",
                    "tp1_eff_r_net": active_tp1_eff_r,
                    "spread_bps": active_sp_bps,
                    "sp_over_sl_pct": active_sp_sl_pct,
                    "tc09_pass": active_tc09_pass,
                    "pit18_pass": active_pit18_pass,
                    "hl_tp1_eff_r_net": hl_tp1_eff_r,
                    "hl_tc09_pass": hl_tc09_pass,
                    "hl_pit18_pass": hl_pit18_pass,
                    "delta_india": delta_spec,
                    "mt5_symbol": mt5_q["mt5_symbol"],
                    "mt5_quote_source": mt5_q["quote_source"],
                    "mt5_contract_size": live_cs,
                    "mt5_digits": mt5_digits,
                    "mt5_entry_px": mt5_entry_px,
                    "mt5_sl_px": mt5_sl_px,
                    "mt5_tp1_px": mt5_tp1_px,
                    "mt5_tp2_px": mt5_tp2_px,
                    "mt5_tp3_px": mt5_tp3_px,
                    "mt5_short_sl_pad": round(mt5_short_sl_pad, mt5_digits + 2),
                    "mt5_short_sl_pad_source": mt5_q.get("short_sl_pad_source", "NOT_APPLICABLE"),
                    "mt5_vol_min": v_min,
                    "mt5_vol_step": v_step,
                    "mt5_vol_max": v_max,
                    "mt5_lots": mt5_sized_lots,
                    "mt5_risk_per_1_lot_usd": round(risk_per_1_lot, 4),
                    "mt5_slot_risk_usd": mt5_slot_risk_eff,
                    "mt5_spread_bps": mt5_sp_bps if mt5_sp_bps is not None else -1.0,
                    "mt5_sp_over_sl_pct": mt5_sp_sl_pct,
                    "mt5_tp1_eff_r_net": mt5_tp1_eff_r,
                    "mt5_tp1_eff_r_after_swap": mt5_tp1_eff_r_after_swap,
                    "mt5_est_overnight_swap_usd": est_swap_usd,
                    "mt5_swap_rollover_mult": swap_mult,
                    "mt5_swap_source": swap_src,
                    "mt5_swap_r_drag": swap_r_drag,
                    "mt5_in_rollover_window": in_rollover_blk,
                    "mt5_swap_guard_pass": mt5_swap_guard_pass,
                    "mt5_swap_veto_reason": mt5_swap_veto_reason,
                    "mt5_pit18_pass": mt5_pit18_pass,
                    "mt5_tc09_pass": mt5_tc09_pass,
                    "mt5_proposal_eligible": mt5_proposal_eligible,
                    "mt5_desktop_review_visible": mt5_desktop_review_visible,
                    "mt5_cb_tripped": bool(mt5_cb_tripped),
                    "venue_route": venue_route,
                    "slot_risk_usd": active_slot_risk_usd,
                    "hl_slot_risk_usd": round(hl_slot_risk_usd, 4),
                    "delta_slot_risk_usd": round(delta_slot_risk_usd, 6),
                    "hl_size_units": hl_units,
                    "sz_decimals": sz_dec,
                    "notional_usd": notional_usd,
                    "p_ig_driftless_pct": p_ig,
                    "p_mc_zeromean_pct": p_mc,
                    "pmc_pass": pmc_pass,
                },
                "overlays": {
                    "coinglass_ws2_verified": has_real_legend,
                    "coinglass_ws2_buckets": legend_info["bucket_count"] if has_real_legend else 0,
                    "coinglass_note": (
                        f"Verified Workspace 2 (BHAkRy0T) Σ±3 ({legend_info['bucket_count']} buckets)"
                        if has_real_legend
                        else "No Legend claim (unverified / 0 buckets)"
                    ),
                    "hl_whale_overlay": bool(whale_info),
                },
            })

        asset_payloads.sort(
            key=lambda x: (
                0 if x["degraded"] else 1,
                1 if x["is_live_market_trigger"] else 0,
                x["confluence_score"],
            ),
            reverse=True,
        )

        cb_tripped = bool(portfolio_state["circuit_breaker"]["tripped"])

        def _has_valid_clob_size(tspec: Dict[str, Any]) -> bool:
            if active_clob == "DELTA_INDIA":
                return (
                    int(tspec["delta_india"]["size_contracts"]) >= 1
                    and bool(tspec["delta_india"].get("margin_gate_pass", False))
                )
            return float(tspec["hl_size_units"]) > 0.0

        auto_punch_queue = [] if cb_tripped else [
            a for a in asset_payloads
            if (not a["degraded"])
            and a["is_live_market_trigger"]
            and a["confluence_score"] >= self.min_score
            and a["trade_spec"]["tc09_pass"]
            and a["trade_spec"]["pit18_pass"]
            and a["trade_spec"]["pmc_pass"]
            and _has_valid_clob_size(a["trade_spec"])
        ][: self.max_slots]

        armed_sniper_queue = [
            a for a in asset_payloads
            if (not a["degraded"])
            and (not a["is_live_market_trigger"])
            and a["engine"] != "STAND_ASIDE_HTF_CONFLICT"
            and a["confluence_score"] >= 74.0
            and (
                ((not cb_tripped) and a["trade_spec"]["tc09_pass"] and a["trade_spec"]["pit18_pass"])
                or a["trade_spec"]["mt5_proposal_eligible"]
            )
            and a["trade_spec"]["pmc_pass"]
        ][:8]

        # Production Fix #1, #5 & v2.3-#5: Build MT5 #11808165 proposals independently off `mt5_slot_risk_usd`
        # (`$4,711.40` fallback equity, short SLs padded by 24h max `(MT5 Ask - Binance High)`, swap/rollover guarded!)
        mt5_proposals = []
        mt5_budget_left = float(portfolio_state.get("mt5_remaining_headroom_usd", portfolio_state["remaining_risk_headroom_usd"]))
        mt5_slots_left = max(0, self.max_slots - len(mt5_open_syms_set))
        mt5_acct_id = str(portfolio_state.get("mt5_account") or MT5_ACCOUNT_ID)
        mt5_candidates = [
            a for a in asset_payloads
            if (not a["degraded"])
            and a["engine"] != "STAND_ASIDE_HTF_CONFLICT"
            and a["trade_spec"].get("mt5_desktop_review_visible", a["trade_spec"]["mt5_proposal_eligible"])
            and a["trade_spec"]["pmc_pass"]
            and (a["confluence_score"] >= self.min_score if a["is_live_market_trigger"] else a["confluence_score"] >= 74.0)
        ]
        for cand in mt5_candidates:
            if len(mt5_proposals) >= mt5_slots_left:
                break
            tspec = cand["trade_spec"]
            mt5_lots = float(tspec["mt5_lots"])
            prop_risk_usd = round(mt5_lots * float(tspec["mt5_risk_per_1_lot_usd"]), 2)
            if mt5_lots <= 0 or prop_risk_usd > mt5_budget_left + 0.05:
                continue
            mt5_budget_left = max(0.0, mt5_budget_left - prop_risk_usd)
            mt5_proposals.append({
                "authority": "ARENA_PROPOSES_ANTIGRAVITY_EXECUTES_MT5",
                "mt5_account": mt5_acct_id,
                "execution_gate": "REVIEW_ONLY_MT5_CB_TRIPPED" if mt5_cb_tripped else "ELIGIBLE",
                "mt5_cb_tripped": bool(mt5_cb_tripped),
                "sym": cand["sym"],
                "mt5_symbol": tspec["mt5_symbol"],
                "mt5_quote_source": tspec["mt5_quote_source"],
                "mt5_contract_size": tspec["mt5_contract_size"],
                "direction": cand["direction"],
                "trigger_mode": cand["trigger_mode"],
                "confluence_score": cand["confluence_score"],
                "volume_lots": mt5_lots,
                "entry_px": tspec["mt5_entry_px"],
                "sl_px": tspec["mt5_sl_px"],
                "unpadded_binance_sl_px": tspec["sl_px"],
                "mt5_short_sl_pad": tspec["mt5_short_sl_pad"],
                "mt5_short_sl_pad_source": tspec["mt5_short_sl_pad_source"],
                "tp1_px": tspec["mt5_tp1_px"],
                "tp2_px": tspec["mt5_tp2_px"],
                "tp3_px": tspec["mt5_tp3_px"],
                "risk_usd": prop_risk_usd,
                "target_slot_risk_usd": tspec["mt5_slot_risk_usd"],
                "mt5_spread_bps": tspec["mt5_spread_bps"],
                "mt5_sp_over_sl_pct": tspec["mt5_sp_over_sl_pct"],
                "mt5_tp1_eff_r_net": tspec["mt5_tp1_eff_r_net"],
                "mt5_tp1_eff_r_after_swap": tspec["mt5_tp1_eff_r_after_swap"],
                "mt5_est_overnight_swap_usd": tspec["mt5_est_overnight_swap_usd"],
                "mt5_swap_guard_status": tspec["mt5_swap_veto_reason"],
                "auto_close_before_rollover_server_time": "23:25",
                "p_mc_zeromean_pct": tspec["p_mc_zeromean_pct"],
                "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            })

        self.mt5_proposals_path.write_text(
            json.dumps(
                {
                    "authority_protocol": "desk/AUTHORITY.md §1 — Arena proposes, Antigravity executes on MT5 #11808165",
                    "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "mt5_server_time": portfolio_state.get("mt5_server_time"),
                    "mt5_rollover_blackout_window": self.mt5_rollover_window,
                    "mt5_in_rollover_window": portfolio_state.get("mt5_in_rollover_window", False),
                    "mt5_equity_usd": portfolio_state.get("mt5_equity_usd"),
                    "mt5_slot_risk_usd": portfolio_state.get("mt5_slot_risk_usd"),
                    "circuit_breaker": mt5_cb_state,
                    "proposals": mt5_proposals,
                },
                indent=2,
                default=_json_safe,
            ),
            encoding="utf-8",
        )

        return {
            "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "macro_state": {
                "regime": macro_regime,
                "closed_signal_bar_utc": closed_bar_utc_str,
                "forming_realtime_bar_utc": forming_bar_utc_str,
                "active_clob_venue": active_clob,
                "btc_px": round(btc_state["fc"], 2),
                "btc_ema89_4h": round(btc_state["e89_4h"], 2),
                "btc_ema200_4h": round(btc_state["e200_4h"], 2),
                "breadth_above_ema89_pct": round(mkt_b89 * 100.0, 1),
                "breadth_above_ema200_pct": round(mkt_b200 * 100.0, 1),
                "assets_scanned": len(asset_payloads),
                "healthy_assets": healthy_cnt,
                "degraded_assets": len(asset_payloads) - healthy_cnt,
            },
            "portfolio_guardrails": portfolio_state,
            "auto_punch_market_now": auto_punch_queue,
            "armed_sniper_limit_stop_queue": armed_sniper_queue,
            "antigravity_mt5_proposals": mt5_proposals,
            "universe_40_ranking": asset_payloads,
        }

    # -----------------------------------------------------------------------
    # Blocker #3, #4, #6: Atomic Hyperliquid & Delta Exchange India Execution
    # -----------------------------------------------------------------------
    @staticmethod
    def _extract_hl_oid_or_fill(resp: Dict[str, Any]) -> Tuple[bool, float, float, Optional[int], str]:
        """Parses Hyperliquid Exchange order response safely."""
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            return False, 0.0, 0.0, None, str(resp)
        statuses = ((resp.get("response") or {}).get("data") or {}).get("statuses") or []
        if not statuses:
            return False, 0.0, 0.0, None, "empty_statuses"
        st0 = statuses[0]
        if isinstance(st0, dict):
            if "error" in st0:
                return False, 0.0, 0.0, None, str(st0["error"])
            if "filled" in st0:
                fl = st0["filled"]
                return True, float(fl.get("totalSz") or 0.0), float(fl.get("avgPx") or 0.0), int(fl.get("oid") or 0), "FILLED"
            if "resting" in st0:
                rs = st0["resting"]
                return True, 0.0, 0.0, int(rs.get("oid") or 0), "RESTING"
        return False, 0.0, 0.0, None, str(st0)

    def _get_hl_exchange(self) -> Optional[Any]:
        hl_key = os.environ.get("HL_PRIVATE_KEY", "").strip()
        if not hl_key:
            return None
        from eth_account import Account  # type: ignore
        from hyperliquid.exchange import Exchange  # type: ignore
        from hyperliquid.utils import constants  # type: ignore

        wallet = Account.from_key(hl_key)
        return Exchange(wallet, constants.MAINNET_API_URL)

    def _close_hl_position_market(
        self, sym: str, direction: str, sz: float, mark_px: float, sz_dec: int
    ) -> None:
        exch = self._get_hl_exchange()
        if exch is None or sz <= 0:
            return
        try:
            close_is_buy = direction != "LONG"
            slip_px = round_hl_price(mark_px * (1.003 if close_is_buy else 0.997), sz_dec)
            exch.order(sym, close_is_buy, round_hl_size(sz, sz_dec), slip_px, {"limit": {"tif": "Ioc"}}, reduce_only=True)
        except Exception as e:
            log.error("Hyperliquid time-stop close error on %s: %s", sym, e)

    def _replace_hl_sl_trigger(
        self, sym: str, direction: str, rem_sz: float, new_sl_px: float, old_sl_oid: Optional[int]
    ) -> Optional[int]:
        """
        Blocker #3: Atomic Place-Then-Cancel SL Replacement!
          1. Places and confirms `new_oid > 0` for the new reduce-only SL trigger FIRST.
          2. If placing the new SL fails, returns `old_sl_oid` WITHOUT cancelling it (zero unstopped window!).
          3. Cancels `old_sl_oid` ONLY AFTER `new_oid` is confirmed active on Hyperliquid.
        """
        exch = self._get_hl_exchange()
        if exch is None or rem_sz <= 0:
            return old_sl_oid
        try:
            close_is_buy = direction != "LONG"
            r_sl = exch.order(
                sym, close_is_buy, rem_sz, new_sl_px,
                {"trigger": {"triggerPx": new_sl_px, "isMarket": True, "tpsl": "sl"}},
                reduce_only=True,
            )
            ok_new, _, _, new_oid, err_msg = self._extract_hl_oid_or_fill(r_sl)
            if (not ok_new) or new_oid is None or new_oid <= 0:
                log.warning(
                    "Hyperliquid new SL trigger rejected on %s (%s) — keeping old_sl_oid=%s intact!",
                    sym, err_msg, old_sl_oid,
                )
                return old_sl_oid

            if old_sl_oid and int(old_sl_oid) != int(new_oid):
                try:
                    exch.cancel(sym, int(old_sl_oid))
                except Exception as cancel_exc:
                    log.warning("Hyperliquid old SL cancel warning on %s (new_oid=%s active): %s", sym, new_oid, cancel_exc)
            return int(new_oid)
        except Exception as e:
            log.error("Hyperliquid SL ratchet error on %s (old_sl_oid=%s preserved): %s", sym, old_sl_oid, e)
            return old_sl_oid

    def _dispatch_live_delta_india_order(self, sig: Dict[str, Any], available_balance_usd: float) -> bool:
        """
        Production v2.3 Blockers #2, #3, #4 — Live Delta Exchange India CLOB Execution:
          1. Verifies `required_margin_usd <= available_balance_usd * 0.90` (fails closed if tight).
          2. Computes & sets `safe_isolated_leverage` via API BEFORE order placement so `mark_price` SL
             triggers strictly BEFORE isolated liquidation (never leaves ETH at 200x or LTC/AVAX at 100x).
          3. Quotes live BBO and submits an ATOMIC `post_only: True` GTC maker bracket order
             (`bracket_stop_loss_price`, `bracket_take_profit_price`, `bracket_stop_trigger_method="mark_price"`),
             eliminating 2x taker fees + spread slippage AND eliminating the 2-step naked-fill SL race!
          4. Emergency Guard: if any filled position ever lacks a confirmed SL, immediately calls
             `close_position_market` so zero unstopped exposure can survive.
        """
        if not self.delta_adapter.has_credentials:
            log.warning("DELTA_API_KEY / DELTA_API_SECRET not set — failing closed safely for %s.", sig["sym"])
            return False

        tspec = sig["trade_spec"]
        dspec = tspec["delta_india"]
        sym = sig["sym"]
        if not dspec.get("listed") or int(dspec.get("size_contracts", 0)) <= 0:
            return False

        pid = int(dspec["product_id"])
        req_c = int(dspec["size_contracts"])
        tick = float(dspec["tick_size"])
        cv = float(dspec["contract_value"])
        d_info = self.delta_meta.get(sym, {})
        taker_fee = float(d_info.get("taker_fee", 0.0005))
        mm_frac = float(d_info.get("maintenance_margin_frac", 0.005))
        max_exch_lev = int(d_info.get("max_leverage", dspec.get("max_exchange_leverage", 50)))

        is_buy = sig["direction"] == "LONG"
        side = "buy" if is_buy else "sell"
        close_side = "sell" if is_buy else "buy"
        r_dist = float(tspec["risk_dist"])
        dr = 1.0 if is_buy else -1.0

        # 1. Compute & set safe isolated leverage BEFORE placing any order (v2.3 Blocker #3)
        ref_entry = float(tspec["entry_px"])
        sl_frac = r_dist / max(ref_entry, 1e-12)
        safe_lev = int(dspec.get("safe_isolated_leverage") or compute_safe_delta_isolated_leverage(sl_frac, mm_frac, max_exch_lev))
        req_margin_usd = req_c * ref_entry * cv * ((1.0 / float(safe_lev)) + 2.0 * taker_fee)
        usable_margin_usd = max(0.0, float(available_balance_usd) * 0.90)
        if req_margin_usd > usable_margin_usd + 1e-9:
            log.warning(
                "Delta India MARGIN GATE VETO on %s: required_margin=$%.4f > usable_90pct=$%.4f (avail=$%.4f) — failing closed.",
                sym, req_margin_usd, usable_margin_usd, available_balance_usd,
            )
            self.db.record_audit(
                "LIVE_DELTA_MARGIN_VETO", sym, "DELTA_INDIA", "MARGIN_LT_REQ", sig["confluence_score"],
                {"required_margin_usd": req_margin_usd, "usable_margin_90pct_usd": usable_margin_usd},
            )
            return False

        lev_ok, lev_info = self.delta_adapter.set_isolated_leverage(pid, safe_lev)
        if not lev_ok:
            log.error(
                "Delta India SAFE LEVERAGE SET FAILED on %s (pid=%d, target=%dx): %s — aborting order fail-closed!",
                sym, pid, safe_lev, lev_info,
            )
            self.db.record_audit(
                "LIVE_DELTA_LEVERAGE_SET_FAILED", sym, "DELTA_INDIA", "LEVERAGE_SET_FAIL",
                sig["confluence_score"], {"target_lev": safe_lev, "resp": lev_info},
            )
            return False

        # 2. Price passive `post_only` maker limit from live BBO & submit atomic GTC bracket (v2.3 Blocker #4)
        is_resting_shelf = (not bool(sig.get("is_live_market_trigger", True))) or str(sig.get("trigger_mode") or "") == "ARMED_SWEEP_BOS_LIMIT"
        bbo_lookup_key = str(dspec.get("delta_symbol") or pid)

        def _build_passive_maker_bracket(attempt_idx: int) -> Dict[str, Any]:
            b_bid, b_ask, _ = self.delta_adapter.fetch_bbo_quote(bbo_lookup_key)
            px_cand = ref_entry
            extra_ticks = float(1 + attempt_idx) * tick
            if is_buy:
                if b_ask > tick:
                    px_cand = min(px_cand, b_ask - extra_ticks)
                if b_bid > 0 and attempt_idx == 0 and not is_resting_shelf:
                    px_cand = min(max(px_cand, b_bid - 2.0 * tick), b_ask - tick if b_ask > tick else px_cand)
            else:
                if b_bid > 0:
                    px_cand = max(px_cand, b_bid + extra_ticks)
                if b_ask > 0 and attempt_idx == 0 and not is_resting_shelf:
                    px_cand = max(min(px_cand, b_ask + 2.0 * tick), b_bid + tick if b_bid > 0 else px_cand)
            m_px = round_tick_price(max(tick, px_cand), tick)
            b_sl = round_tick_price(m_px - dr * r_dist, tick)
            if is_buy:
                b_tp1 = round_tick_price(m_px + 2.25 * r_dist, tick)
                b_tp2 = round_tick_price(m_px + 3.80 * r_dist, tick)
                b_tp3 = round_tick_price(m_px + 5.50 * r_dist, tick)
            else:
                b_tp1 = round_tick_price(max(m_px * 0.025, m_px - 2.25 * r_dist), tick)
                b_tp2 = round_tick_price(max(m_px * 0.022, m_px - 3.80 * r_dist), tick)
                b_tp3 = round_tick_price(max(m_px * 0.021, m_px - 5.50 * r_dist), tick)
            return {"maker_px": m_px, "sl_px": b_sl, "tp1_px": b_tp1, "tp2_px": b_tp2, "tp3_px": b_tp3}

        try:
            resp: Dict[str, Any] = {}
            lvls = _build_passive_maker_bracket(0)
            for attempt in (0, 1):
                if attempt > 0:
                    lvls = _build_passive_maker_bracket(attempt)
                resp = self.delta_adapter._signed_request(
                    "POST",
                    "/v2/orders",
                    payload={
                        "product_id": pid,
                        "size": req_c,
                        "side": side,
                        "order_type": "limit_order",
                        "limit_price": str(lvls["maker_px"]),
                        "time_in_force": "gtc",
                        "post_only": True,
                        "bracket_stop_loss_price": str(lvls["sl_px"]),
                        "bracket_take_profit_price": str(lvls["tp1_px"]),
                        "bracket_stop_trigger_method": "mark_price",
                    },
                )
                if resp.get("success"):
                    break
                err_code, _ = self.delta_adapter._extract_error_info(resp)
                if attempt == 0 and ("post_only" in err_code.lower() or "immediate_execution" in err_code.lower()):
                    log.info("Delta India post_only BBO race on %s (%s) — stepping 1 tick passive & retrying once.", sym, err_code)
                    continue
                break

            res_obj = resp.get("result") or {}
            entry_oid = int(res_obj.get("id") or 0)
            ord_state = str(res_obj.get("state") or "").lower()
            if (not resp.get("success")) or entry_oid <= 0 or ord_state in ("cancelled", "rejected"):
                log.warning("Delta Exchange India atomic post_only bracket NOT accepted on %s (%s) — keeping slot free.", sym, resp)
                self.db.record_audit(
                    "LIVE_DELTA_MAKER_REJECTED", sym, "DELTA_INDIA", "MAKER_BRACKET_REJECTED",
                    sig["confluence_score"], {"resp": str(resp)},
                )
                return False

            # Emergency Safety Net: if order filled immediately without bracket SL confirmation, attach SL or emergency close!
            unfilled = int(res_obj.get("unfilled_size") if res_obj.get("unfilled_size") is not None else req_c)
            filled_now = max(0, req_c - unfilled)
            has_bracket_sl = bool(res_obj.get("bracket_stop_loss_price"))
            sl_oid_ref: Optional[int] = entry_oid
            if filled_now > 0 and not has_bracket_sl:
                sl_oid_ref = self.delta_adapter.replace_sl_trigger_atomic(
                    pid, close_side, filled_now, float(lvls["sl_px"]), tick, None
                )
                if sl_oid_ref is None:
                    log.critical(
                        "EMERGENCY CLOSE %s on Delta India: filled %d contracts without bracket SL and standalone SL failed!",
                        sym, filled_now,
                    )
                    self.delta_adapter.close_position_market(pid, close_side, filled_now)
                    self.db.record_audit(
                        "EMERGENCY_GUARD", sym, "DELTA_INDIA", "EMERGENCY_CLOSE_SL_FAILED",
                        sig["confluence_score"], {"filled_contracts": filled_now},
                    )
                    return False

            actual_risk_usd = round(req_c * cv * r_dist, 4)
            self.db.upsert_position({
                "sym": sym, "venue": "DELTA_INDIA", "direction": sig["direction"],
                "engine": sig["engine"], "score": sig["confluence_score"],
                "entry_px": float(lvls["maker_px"]),
                "sl_px": float(lvls["sl_px"]),
                "tp1_px": float(lvls["tp1_px"]),
                "tp2_px": float(lvls["tp2_px"]),
                "tp3_px": float(lvls["tp3_px"]),
                "risk_dist": r_dist, "risk_usd": actual_risk_usd,
                "initial_units": float(req_c), "size_units": float(req_c), "ratchet_stage": 0,
                "hl_sl_oid": sl_oid_ref, "hl_tp1_oid": entry_oid, "hl_tp2_oid": None, "hl_tp3_oid": None,
                "opened_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "status": "OPEN",
            })
            log.info(
                "Delta India ATOMIC POST_ONLY BRACKET %s %s (%s): oid=%d state=%s | lev=%dx | contracts=%d @ %s | SL=%s (mark) | TP1=%s | ReqMargin=$%.4f",
                sig["direction"], sym, dspec["delta_symbol"], entry_oid, ord_state or "open",
                safe_lev, req_c, lvls["maker_px"], lvls["sl_px"], lvls["tp1_px"], req_margin_usd,
            )
            return True
        except Exception as e:
            log.error("Delta Exchange India live order dispatch error on %s: %s", sym, e)
            return False

    def _dispatch_live_hyperliquid_order(self, sig: Dict[str, Any]) -> bool:
        """
        Blocker #4:
          1. Submits Hyperliquid IOC entry and verifies exact `filled.totalSz > 0` before marking `OPEN`.
          2. Recomputes exact bracket levels off actual `avgPx` (clamping short TPs > `0.02 * avgPx`).
          3. Places server-side Stop-Loss trigger + 3 reduce-only GTC limit orders (`TP1 50%`, `TP2 30%`, `TP3 20%`).
        """
        exch = self._get_hl_exchange()
        tspec = sig["trade_spec"]
        sym = sig["sym"]
        if exch is None:
            log.warning("HL_PRIVATE_KEY not set — failing closed safely for %s %s.", sig["direction"], sym)
            return False

        sz_dec = int(tspec["sz_decimals"])
        req_sz = round_hl_size(float(tspec["hl_size_units"]), sz_dec)
        if req_sz <= 0:
            return False

        try:
            is_buy = sig["direction"] == "LONG"
            slip_px = round_hl_price(tspec["entry_px"] * (1.0015 if is_buy else 0.9985), sz_dec)
            resp = exch.order(sym, is_buy, req_sz, slip_px, {"limit": {"tif": "Ioc"}})
            ok, filled_sz, avg_px, _, msg = self._extract_hl_oid_or_fill(resp)

            if (not ok) or filled_sz <= 0.0:
                log.warning("Hyperliquid IOC NOT filled on %s (%s) — aborting bracket & keeping slot free.", sym, msg)
                self.db.record_audit("LIVE_HL_IOC_UNFILLED", sym, "HYPERLIQUID", "IOC_NO_FILL", sig["confluence_score"], {"resp": str(resp)})
                return False

            fill_px = avg_px if avg_px > 0 else float(tspec["entry_px"])
            r_dist = float(tspec["risk_dist"])
            dr = 1.0 if is_buy else -1.0
            sl_px = round_hl_price(fill_px - dr * r_dist, sz_dec)
            if is_buy:
                tp1_px = round_hl_price(fill_px + 2.25 * r_dist, sz_dec)
                tp2_px = round_hl_price(fill_px + 3.80 * r_dist, sz_dec)
                tp3_px = round_hl_price(fill_px + 5.50 * r_dist, sz_dec)
            else:
                tp1_px = round_hl_price(max(fill_px * 0.025, fill_px - 2.25 * r_dist), sz_dec)
                tp2_px = round_hl_price(max(fill_px * 0.022, fill_px - 3.80 * r_dist), sz_dec)
                tp3_px = round_hl_price(max(fill_px * 0.021, fill_px - 5.50 * r_dist), sz_dec)

            sz_tp1 = round_hl_size(filled_sz * 0.50, sz_dec)
            sz_tp2 = round_hl_size(filled_sz * 0.30, sz_dec)
            sz_tp3 = round_hl_size(max(0.0, filled_sz - sz_tp1 - sz_tp2), sz_dec)
            if sz_tp1 <= 0:
                sz_tp1 = filled_sz
                sz_tp2 = 0.0
                sz_tp3 = 0.0

            r_sl = exch.order(
                sym, not is_buy, filled_sz, sl_px,
                {"trigger": {"triggerPx": sl_px, "isMarket": True, "tpsl": "sl"}},
                reduce_only=True,
            )
            _, _, _, sl_oid, _ = self._extract_hl_oid_or_fill(r_sl)

            tp1_oid = tp2_oid = tp3_oid = None
            if sz_tp1 > 0:
                r1 = exch.order(sym, not is_buy, sz_tp1, tp1_px, {"limit": {"tif": "Gtc"}}, reduce_only=True)
                _, _, _, tp1_oid, _ = self._extract_hl_oid_or_fill(r1)
            if sz_tp2 > 0:
                r2 = exch.order(sym, not is_buy, sz_tp2, tp2_px, {"limit": {"tif": "Gtc"}}, reduce_only=True)
                _, _, _, tp2_oid, _ = self._extract_hl_oid_or_fill(r2)
            if sz_tp3 > 0:
                r3 = exch.order(sym, not is_buy, sz_tp3, tp3_px, {"limit": {"tif": "Gtc"}}, reduce_only=True)
                _, _, _, tp3_oid, _ = self._extract_hl_oid_or_fill(r3)

            actual_risk_usd = round(filled_sz * r_dist, 2)
            self.db.upsert_position({
                "sym": sym, "venue": "HYPERLIQUID", "direction": sig["direction"],
                "engine": sig["engine"], "score": sig["confluence_score"],
                "entry_px": fill_px, "sl_px": sl_px, "tp1_px": tp1_px, "tp2_px": tp2_px, "tp3_px": tp3_px,
                "risk_dist": r_dist, "risk_usd": actual_risk_usd,
                "initial_units": filled_sz, "size_units": filled_sz, "ratchet_stage": 0,
                "hl_sl_oid": sl_oid, "hl_tp1_oid": tp1_oid, "hl_tp2_oid": tp2_oid, "hl_tp3_oid": tp3_oid,
                "opened_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "status": "OPEN",
            })
            log.info(
                "Hyperliquid LIVE OPEN %s %s: filled=%s @ %s | SL=%s | TP1=%s (%s) TP2=%s (%s) TP3=%s (%s)",
                sig["direction"], sym, filled_sz, fill_px, sl_px, tp1_px, sz_tp1, tp2_px, sz_tp2, tp3_px, sz_tp3,
            )
            return True
        except Exception as e:
            log.error("Hyperliquid live order dispatch error on %s: %s", sym, e)
            return False

    def execute_cycle(self, live_orders: bool = False) -> Dict[str, Any]:
        # Step 1: Reconcile Segregated Live Venue Equities, Clock Offset, Rollover State, & -3.0R Breakers
        portfolio_state = self.reconcile_live_portfolio_state()
        active_clob = str(portfolio_state.get("active_clob_venue") or self._resolve_active_clob_venue())

        if portfolio_state.get("delta_india_auth_error"):
            log.error(
                "DELTA EXCHANGE INDIA AUTHENTICATION ALERT: code=%s | context=%s (Delta sizing failed closed to $0.00)",
                portfolio_state["delta_india_auth_error"],
                portfolio_state.get("delta_india_auth_error_context") or {},
            )

        # Step 2: Scan 40-Asset Universe (Closed-Bar AUTO-PUNCH + Real-Time Armed Queue + Swap-Guarded MT5 Proposals)
        scan = self.scan_universe_360(portfolio_state)

        # Step 3: Run Active Open-Position BE / Atomic Ratchet / 44h Time-Stop Loop
        trail_actions = self.reconcile_and_trail_open_positions(portfolio_state, live_orders=live_orders)
        scan["trail_reconciliation_actions"] = trail_actions

        open_syms = set(portfolio_state["open_symbols"])
        used_risk = float(portfolio_state["committed_open_risk_usd"])
        max_cap = float(portfolio_state["max_portfolio_risk_usd"])
        rem_delta_avail_usd = float(portfolio_state.get("delta_available_balance_usd", portfolio_state["equity_usd"]))
        cb = portfolio_state["circuit_breaker"]
        mode_tag = f"LIVE_{active_clob}_EXEC" if live_orders else "DRY_RUN_SIM"

        log.info(
            "PORTFOLIO [%s | CLOB=%s]: CLOB_Eq=$%.2f (Avail=$%.2f, OrdMgn=$%.2f, MaxCap=$%.4f, TargetSlot=$%.4f, Used=$%.4f, Free=$%.4f, Slots=%d/%d, PnL=%+.2fR, DeltaSkew=%+.2fs) | "
            "MT5_Eq=$%.2f (1%%Cap=$%.2f, Slot=$%.2f, Free=$%.2f, Srv=%s, Rollover=%s)",
            portfolio_state["portfolio_source"],
            active_clob,
            portfolio_state["equity_usd"],
            rem_delta_avail_usd if active_clob == "DELTA_INDIA" else float(portfolio_state["equity_usd"]),
            float(portfolio_state.get("delta_order_margin_usd", 0.0)),
            max_cap,
            portfolio_state["max_slot_risk_usd"],
            used_risk,
            portfolio_state["remaining_risk_headroom_usd"],
            len(open_syms),
            self.max_slots,
            cb["daily_pnl_r"],
            float(portfolio_state.get("delta_server_time_offset_sec") or 0.0),
            float(portfolio_state.get("mt5_equity_usd") or 0.0),
            float(portfolio_state.get("mt5_max_portfolio_risk_usd") or 0.0),
            float(portfolio_state.get("mt5_slot_risk_usd") or 0.0),
            float(portfolio_state.get("mt5_remaining_headroom_usd") or 0.0),
            portfolio_state.get("mt5_server_time", "N/A"),
            portfolio_state.get("mt5_in_rollover_window", False),
        )

        if cb["tripped"]:
            log.warning("ACTIVE CLOB DAILY CIRCUIT BREAKER TRIPPED (%s) — halting new %s entries!", cb["reason"], active_clob)
            self.db.record_audit("CIRCUIT_BREAKER", "PORTFOLIO", active_clob, "HALT_NEW_ENTRIES", 0.0, cb)
            return scan

        # Step 4: Dispatch Closed-Bar Confirmed High-Confluence Signals to Active CLOB (HL or Delta India)
        for sig in scan["auto_punch_market_now"]:
            sym = sig["sym"]
            if sym in open_syms:
                continue
            if len(open_syms) >= self.max_slots:
                break
            tspec = sig["trade_spec"]
            req_margin_usd = 0.0
            if active_clob == "DELTA_INDIA":
                d_cnt = int(tspec["delta_india"].get("size_contracts", 0))
                req_margin_usd = float(tspec["delta_india"].get("required_margin_usd", 0.0))
                if d_cnt <= 0 or req_margin_usd > rem_delta_avail_usd * 0.90 + 1e-9:
                    continue
                order_risk_usd = d_cnt * float(tspec["delta_india"].get("one_contract_stop_usd", 0.0))
            else:
                hl_u = float(tspec.get("hl_size_units", 0.0))
                if hl_u <= 0.0:
                    continue
                order_risk_usd = hl_u * float(tspec["risk_dist"])

            if order_risk_usd <= 0.0 or (used_risk + order_risk_usd > max_cap + 1e-6):
                continue

            if live_orders:
                if active_clob == "DELTA_INDIA":
                    filled_ok = self._dispatch_live_delta_india_order(sig, available_balance_usd=rem_delta_avail_usd)
                else:
                    filled_ok = self._dispatch_live_hyperliquid_order(sig)
                if not filled_ok:
                    continue
            else:
                log.info(
                    "[%s] AUTO-PUNCH %s %s (%s) | Score=%.1f | Entry=%s SL=%s TP1=%s (%.2fR net) | P_MC=%.1f%% | OrderRisk=$%.4f | ReqMgn=$%.4f | SafeLev=%dx | Route=%s",
                    mode_tag, sig["direction"], sym, sig["engine"], sig["confluence_score"],
                    tspec["entry_px"], tspec["sl_px"], tspec["tp1_px"], tspec["tp1_eff_r_net"],
                    tspec["p_mc_zeromean_pct"], order_risk_usd, req_margin_usd,
                    int(tspec["delta_india"].get("safe_isolated_leverage", 1)),
                    tspec["venue_route"],
                )
            self.db.record_audit(mode_tag, sym, tspec["venue_route"], f"PUNCH_{sig['direction']}", sig["confluence_score"], sig)
            open_syms.add(sym)
            used_risk += order_risk_usd
            if active_clob == "DELTA_INDIA":
                rem_delta_avail_usd = max(0.0, rem_delta_avail_usd - req_margin_usd)

        # Step 5: Export Shared Armed Trigger Feed (`quant360_armed_triggers.json`), Audit Rows, & Optional Passive Limit Staging
        armed_export_rows: List[Dict[str, Any]] = []
        for arm in scan["armed_sniper_limit_stop_queue"][:8]:
            sym = arm["sym"]
            tspec = arm["trade_spec"]
            d_meta = tspec.get("delta_india") or {}
            armed_row = {
                "source": "QUANT360_ARMED_SWEEP_BOS",
                "generated_utc": scan["generated_utc"],
                "sym": sym,
                "delta_symbol": d_meta.get("delta_symbol") or f"{sym}USD",
                "mt5_symbol": tspec.get("mt5_symbol") or f"{sym}USD",
                "direction": arm["direction"],
                "engine": arm["engine"],
                "trigger_mode": arm["trigger_mode"],
                "confluence_score": arm["confluence_score"],
                "sweep_level": tspec["entry_px"],
                "entry_px": tspec["entry_px"],
                "sl_px": tspec["sl_px"],
                "tp1_px": tspec["tp1_px"],
                "tp2_px": tspec["tp2_px"],
                "tp3_px": tspec["tp3_px"],
                "tp1_eff_r_net": tspec["tp1_eff_r_net"],
                "p_mc_zeromean_pct": tspec["p_mc_zeromean_pct"],
                "slot_risk_usd": tspec["slot_risk_usd"],
                "mt5_slot_risk_usd": tspec["mt5_slot_risk_usd"],
                "mt5_lots": tspec["mt5_lots"],
                "mt5_sl_px": tspec["mt5_sl_px"],
                "mt5_proposal_eligible": tspec["mt5_proposal_eligible"],
                "venue_route": tspec["venue_route"],
                "delta_india": d_meta,
            }
            armed_export_rows.append(armed_row)
            log.info(
                "[%s] ARMED %s %s (%s) | Score=%.1f | Trig=%s SL=%s TP1=%s (%.2fR net) | P_MC=%.1f%% | CLOB_Slot=$%.4f | MT5_Slot=$%.2f (%s lots, MT5_SL=%s) | Route=%s",
                mode_tag, arm["direction"], sym, arm["trigger_mode"], arm["confluence_score"],
                tspec["entry_px"], tspec["sl_px"], tspec["tp1_px"], tspec["tp1_eff_r_net"],
                tspec["p_mc_zeromean_pct"], tspec["slot_risk_usd"],
                tspec["mt5_slot_risk_usd"], tspec["mt5_lots"], tspec["mt5_sl_px"], tspec["venue_route"],
            )

            staged_resting = False
            if (
                self.stage_armed_limits
                and (sym not in open_syms)
                and (len(open_syms) < self.max_slots)
                and bool(tspec.get("tc09_pass"))
                and bool(tspec.get("pit18_pass"))
            ):
                if active_clob == "DELTA_INDIA":
                    d_cnt = int(d_meta.get("size_contracts", 0))
                    req_margin_usd = float(d_meta.get("required_margin_usd", 0.0))
                    order_risk_usd = d_cnt * float(d_meta.get("one_contract_stop_usd", 0.0))
                    if (
                        d_cnt >= 1
                        and order_risk_usd > 0.0
                        and (used_risk + order_risk_usd <= max_cap + 1e-6)
                        and (req_margin_usd <= rem_delta_avail_usd * 0.90 + 1e-9)
                    ):
                        if live_orders:
                            staged_resting = self._dispatch_live_delta_india_order(arm, available_balance_usd=rem_delta_avail_usd)
                        else:
                            staged_resting = True
                        if staged_resting:
                            open_syms.add(sym)
                            used_risk += order_risk_usd
                            rem_delta_avail_usd = max(0.0, rem_delta_avail_usd - req_margin_usd)
                            self.db.record_audit(
                                mode_tag, sym, tspec["venue_route"],
                                f"STAGE_RESTING_LIMIT_{arm['direction']}", arm["confluence_score"], armed_row,
                            )

            if not staged_resting:
                self.db.record_audit(
                    mode_tag, sym, tspec["venue_route"],
                    f"STAGE_ARMED_SWEEP_BOS_LIMIT_{arm['direction']}", arm["confluence_score"], armed_row,
                )

        self.armed_triggers_path.write_text(
            json.dumps(
                {
                    "schema": "quant360.armed_triggers.v1",
                    "generated_utc": scan["generated_utc"],
                    "active_clob_venue": active_clob,
                    "stage_armed_limits_enabled": self.stage_armed_limits,
                    "count": len(armed_export_rows),
                    "setups": armed_export_rows,
                },
                indent=2,
                default=_json_safe,
            ),
            encoding="utf-8",
        )

        if scan["antigravity_mt5_proposals"]:
            log.info(
                "Exported %d swap & basis-padded MT5 #11808165 proposal(s) for Antigravity -> %s",
                len(scan["antigravity_mt5_proposals"]), self.mt5_proposals_path,
            )

        return scan

    def export_master_artifact(self, scan_result: Dict[str, Any]) -> Path:
        backtest_data = {}
        if self.backtest_path.exists():
            backtest_data = json.loads(self.backtest_path.read_text(encoding="utf-8"))

        master = {
            "cycle": 27,
            "version": "2.3-production-maker-bracket-safe-lev-margin-mt5pad",
            "system_name": "Quant-360° Universal Spot + Perpetual Futures CVD Autonomous Trading Engine",
            "generated_utc": scan_result["generated_utc"],
            "live_scan": scan_result,
            "walk_forward_backtest": backtest_data,
        }
        self.master_out_path.write_text(json.dumps(master, indent=2, default=_json_safe), encoding="utf-8")
        log.info("Exported unified master JSON -> %s", self.master_out_path)
        return self.master_out_path


def main() -> None:
    load_workspace_dotenv(log_loaded=False)
    parser = argparse.ArgumentParser(description="Quant-360° Universal Spot + Perp CVD Auto-Bot (v2.3 Production)")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ.get("QUANT360_DATA_DIR", "./data")),
        help="Directory for SQLite state, backtest JSON, & MT5 proposals (default: ./data)",
    )
    parser.add_argument(
        "--perp-source",
        choices=["auto", "binance", "okx"],
        default=os.environ.get("QUANT360_PERP_SOURCE", "auto"),
        help="Perp/OI/LS provider: auto (tries Binance FAPI then paginated OKX), binance, or okx",
    )
    parser.add_argument(
        "--exec-venue",
        choices=["auto", "hyperliquid", "delta_india"],
        default=os.environ.get("QUANT360_EXEC_VENUE", "auto"),
        help="Live CLOB venue: auto (Hyperliquid if HL_PRIVATE_KEY set, else Delta Exchange India if DELTA_API_KEY set)",
    )
    parser.add_argument(
        "--fallback-equity",
        type=float,
        default=float(os.environ.get("QUANT360_FALLBACK_EQUITY", str(DEFAULT_FALLBACK_EQUITY_USD))),
        help="Fallback account equity USD when running offline without live MT5/HL/Delta credentials (default: 4711.40)",
    )
    parser.add_argument(
        "--clob-fixed-risk-usd",
        type=float,
        default=float(os.environ.get("QUANT360_CLOB_FIXED_RISK_USD", "0.0")),
        help="Fixed USD risk per CLOB slot (default: 0.0 = use 1%%/max_slots; e.g. 0.31 for Rs 25-30 INR on Delta micro accounts)",
    )
    parser.add_argument(
        "--maker-ttl-hours",
        type=float,
        default=float(os.environ.get("QUANT360_MAKER_TTL_HOURS", str(DEFAULT_MAKER_TTL_HOURS))),
        help="Auto-cancel TTL in hours for unfilled Delta post_only maker entry orders (default: 6.0h)",
    )
    parser.add_argument(
        "--reset-circuit-breaker",
        action="store_true",
        help="Clear latched SQLite daily circuit-breaker entries before starting cycle",
    )
    parser.add_argument("--scan", action="store_true", help="Run one full 40-asset live 360° CVD scan")
    parser.add_argument("--dry-run", action="store_true", help="Run simulated auto-execution cycle with SQLite audit")
    parser.add_argument("--daemon-live", action="store_true", help="Continuous 24/7 autonomous daemon loop")
    parser.add_argument("--live-keys", action="store_true", help="Enable live CLOB execution (Hyperliquid or Delta Exchange India)")
    parser.add_argument("--export-master", action="store_true", help="Export master JSON for live monitoring terminal")
    parser.add_argument("--min-score", type=float, default=82.0, help="Minimum 360° Confluence Score to auto-punch (default: 82.0)")
    parser.add_argument("--max-slots", type=int, default=4, help="Maximum simultaneous open positions per venue (default: 4)")
    parser.add_argument(
        "--interval-sec",
        type=int,
        default=300,
        help="Intrabar open-position trail check cadence (or legacy poll interval when --no-align-1h-close) (default: 300s)",
    )
    parser.add_argument(
        "--align-1h-close",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Align daemon full-scan cycles to :00:05 UTC hourly candle closes to eliminate 15m poll-delay drag (default: True)",
    )
    parser.add_argument(
        "--close-offset-sec",
        type=float,
        default=DEFAULT_CLOSE_ALIGN_OFFSET_SEC,
        help="Seconds after :00:00 UTC hourly close to trigger daemon scan (default: 5.0s -> :00:05 UTC)",
    )
    parser.add_argument(
        "--mt5-rollover-window",
        type=str,
        default=os.environ.get("QUANT360_MT5_ROLLOVER_WINDOW", DEFAULT_MT5_ROLLOVER_WINDOW),
        help="MT5 server-time rollover blackout window for crypto proposals (default: 23:30-00:30)",
    )
    parser.add_argument(
        "--mt5-max-swap-r",
        type=float,
        default=float(os.environ.get("QUANT360_MT5_MAX_SWAP_R", str(DEFAULT_MT5_MAX_OVERNIGHT_SWAP_R))),
        help="Max negative single-rollover MT5 swap drag in R before vetoing crypto proposal (default: 0.20)",
    )
    parser.add_argument(
        "--allow-mt5-crypto-overnight",
        action=argparse.BooleanOptionalAction,
        default=os.environ.get("QUANT360_ALLOW_MT5_CRYPTO_OVERNIGHT", "1").strip().lower() not in ("0", "false", "no"),
        help="Allow MT5 crypto proposals after 20:00 server time when expected overnight swap passes (default: True)",
    )
    parser.add_argument(
        "--stage-armed-limits",
        action=argparse.BooleanOptionalAction,
        default=os.environ.get("QUANT360_STAGE_ARMED_LIMITS", "0").strip().lower() in ("1", "true", "yes"),
        help="Stage top ARMED_SWEEP_BOS_LIMIT setups directly as passive post_only GTC brackets on Delta India within slot/margin caps (default: False; always exports quant360_armed_triggers.json for m15_bos_executor.py)",
    )
    args = parser.parse_args()

    load_workspace_dotenv([args.data_dir], log_loaded=True)

    bot = Quant360SpotPerpAutoBot(
        data_dir=args.data_dir,
        min_score=args.min_score,
        max_slots=args.max_slots,
        perp_source=args.perp_source,
        exec_venue=args.exec_venue,
        fallback_equity=args.fallback_equity,
        clob_fixed_risk_usd=args.clob_fixed_risk_usd,
        maker_ttl_hours=args.maker_ttl_hours,
        mt5_rollover_window=args.mt5_rollover_window,
        mt5_max_swap_r=args.mt5_max_swap_r,
        allow_mt5_crypto_overnight=args.allow_mt5_crypto_overnight,
        stage_armed_limits=args.stage_armed_limits,
    )
    if args.reset_circuit_breaker:
        cleared = bot.db.reset_circuit_breakers()
        log.info("Reset %d SQLite circuit-breaker record(s) via --reset-circuit-breaker.", cleared)

    if args.daemon_live:
        log.info(
            "Starting 24/7 Quant-360° v2.3 Daemon (align_1h_close=%s @ +%.1fs UTC, trail_poll=%ds, min_score=%.1f, clob_fixed_risk=$%.2f, data_dir=%s)...",
            args.align_1h_close, args.close_offset_sec, args.interval_sec, args.min_score, args.clob_fixed_risk_usd, args.data_dir,
        )
        while True:
            try:
                scan = bot.execute_cycle(live_orders=args.live_keys)
                if args.export_master:
                    bot.export_master_artifact(scan)
            except Exception as exc:
                log.error("Daemon cycle exception: %s", exc)

            if args.align_1h_close:
                sleep_sec, next_close_utc = compute_next_1h_close_sleep_sec(close_offset_sec=args.close_offset_sec)
                target_epoch = time.time() + sleep_sec
                log.info(
                    "Close-aligned scheduler: sleeping %.1fs until next 1H candle close @ %s...",
                    sleep_sec, next_close_utc,
                )
                poll_step = float(max(30, args.interval_sec))
                while True:
                    rem = target_epoch - time.time()
                    if rem <= 0:
                        break
                    chunk = min(rem, poll_step)
                    time.sleep(max(0.05, chunk))
                    rem_after = target_epoch - time.time()
                    # Lightweight intrabar SL-ratchet / 44h time-stop guard when open CLOB positions exist
                    if rem_after > 15.0 and len(bot.db.get_open_positions()) > 0:
                        try:
                            st = bot.reconcile_live_portfolio_state()
                            bot.reconcile_and_trail_open_positions(st, live_orders=args.live_keys)
                        except Exception as trail_exc:
                            log.warning("Intrabar open-position trail check warning: %s", trail_exc)
            else:
                time.sleep(max(30, args.interval_sec))
    else:
        scan = bot.execute_cycle(live_orders=args.live_keys if args.live_keys else False)
        if args.export_master or args.scan:
            bot.export_master_artifact(scan)


if __name__ == "__main__":
    main()

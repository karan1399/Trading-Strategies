"""Live FundedNext MT5 (#12198074) execution & monotonic runner trailing-SL bridge for 30M Z2+BOS."""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
import hashlib
import logging
import math
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from liquidation_terminal.server.inhouse_fx_engine import _MT5_CALL_LOCK  # noqa: E402
from mt5_order_risk import ACCOUNT_LOGIN, HARD_CAP_USD, size_order, validate_bracket  # noqa: E402

log = logging.getLogger(__name__)

ENGINE_MAGIC = 42010
Z2_LIVE_COMMENT = "z2_bos_30m"
Z2_LIVE_SETUP = "30M_DUAL_Z2_SQZ"
# Outcomes where the broker may have accepted the request although no usable result came back.
MT5_UNCERTAIN_RETCODES = frozenset({-1, 10012, 10031})
SYMBOL_EXPIRATION_SPECIFIED = 4
Z2_LIVE_PER_TRADE_MIN_RISK_USD = 15.0
Z2_LIVE_PER_TRADE_RISK_USD = 20.0
Z2_LIVE_ALLOW_MIN_LOT_FALLBACK = True
Z2_LIVE_MIN_LOT_MAX_RISK_USD = 45.0
Z2_LIVE_MAX_OPEN_POSITIONS = 4
Z2_LIVE_MAX_BOOK_RISK_USD = 120.0
Z2_LIVE_SIGNAL_MAX_AGE_SEC = 900
Z2_LIVE_DD_LIMIT_PCT = 3.5
Z2_LIVE_DAILY_LOSS_HALT_USD: float | None = None
Z2_LIVE_AUTO_DISARM_BREAKERS = False
Z2_LIVE_ADOPT_MANUAL_SLS = False
Z2_LIVE_MAX_SPREAD_SL_RATIO = 0.20
Z2_LIVE_MIN_EFF_R = 0.0
Z2_FACTOR_BUCKET_MAX_POS = 2
Z2_FACTOR_BUCKET_MAX_RISK_USD = 40.0
Z2_LIVE_GUI_FALLBACK = os.environ.get("Z2_LIVE_GUI_FALLBACK", "1") != "0"
Z2_LIVE_EXEC_MODE = os.environ.get("Z2_LIVE_EXEC_MODE", "auto").strip().lower()
Z2_LIVE_FX_SPREAD_CEILING_BPS = 5.0
Z2_LIVE_DEFAULT_SPREAD_CEILING_BPS = 20.0
Z2_LIVE_NON_SPREAD_COST_BPS: dict[str, float] = {
    "FX": 2.0,
    "CRYPTO": 2.5,
    "INDEX_ETF": 2.5,
    "COMMODITY": 3.0,
    "EQUITY": 4.5,
}
Z2_LIVE_SPREAD_CEILING_BPS: dict[str, float] = {
    "BTC": 10.0,
    "ETH": 20.0,
    "XLM": 20.0,
    "SOL": 20.0,
    "XRP": 20.0,
    "HYPE": 20.0,
    "DASH": 20.0,
    "YFI": 20.0,
    "AAVE": 20.0,
    "BCH": 20.0,
    "XMR": 20.0,
    "XAU": 8.0,
    "GAUUSD": 8.0,
    "XAG": 20.0,
    "CL": 15.0,
    "BZ": 15.0,
    "UKBRENT": 15.0,
    "COPPER": 20.0,
    "XPT": 20.0,
    "XPD": 20.0,
    "SPY": 8.0,
    "SP500": 8.0,
    "SPX500": 8.0,
    "QQQ": 8.0,
    "NAS100": 8.0,
    "NDX100": 8.0,
    "IWM": 10.0,
    "US2000": 10.0,
    "GER40": 8.0,
    "GER30": 8.0,
    "UK100": 8.0,
    "AU200": 8.0,
    "FR40": 8.0,
    "STOXX50": 10.0,
    "SWISS20": 10.0,
    "NETH25": 12.0,
    "CHINA50": 15.0,
    "DJ30": 8.0,
    "US30": 8.0,
    "HK50": 10.0,
    "JP225": 10.0,
    "USDCNH": 5.0,
}

# Equity-index ETFs, index CFDs, commodities & 1000x coins whose signals may execute on differently scaled MT5 CFDs (e.g. SPY/SPX ~$694 -> SPX500 ~6940, QQQ ~$634 -> NDX100 ~26000).
_SCALED_MT5_PROXY_SYMS = frozenset({
    "SPY", "SPX", "SP500", "SPX500",
    "QQQ", "NDX", "NAS100", "NDX100",
    "IWM", "US2000",
    "XAU", "GAUUSD", "XAG",
    "DJ30", "US30", "GER30", "GER40", "CL", "BZ", "UKBRENT",
    "BTC", "ETH", "XLM",
    "MC", "MBG", "ADS", "BAYN", "BMW", "VOW3", "NKE", "KO",
    "1000PEPE", "1000SHIB", "1000BONK", "1000FLOKI", "1000LUNC", "1000SATS",
})


def spread_ceiling_bps_for_symbol(
    sym: str,
    overrides: dict[str, float] | None = None,
    default_bps: float | None = None,
) -> float:
    """Return the auto-execution broker spread ceiling (bps) for `sym`."""
    clean = str(sym or "").upper().strip()
    if clean.endswith("USDT") and len(clean) > 4:
        clean = clean[:-4]
    if overrides and clean in overrides:
        return float(overrides[clean])
    if clean in Z2_LIVE_SPREAD_CEILING_BPS:
        return float(Z2_LIVE_SPREAD_CEILING_BPS[clean])
    if len(clean) == 6 and clean.isalpha():
        return float(Z2_LIVE_FX_SPREAD_CEILING_BPS)
    return float(Z2_LIVE_DEFAULT_SPREAD_CEILING_BPS if default_bps is None else default_bps)

_SPECIAL_MT5_CANDIDATES: dict[str, tuple[str, ...]] = {
    "DOGE": ("DOGUSD", "DOGUSD.p", "DOGUSD.pi", "DOGEUSD", "DOGEUSD.pi", "DOGEUSD.p"),
    "LINK": ("LNKUSD", "LNKUSD.p", "LNKUSD.pi", "LINKUSD", "LINKUSD.pi", "LINKUSD.p"),
    "DASH": ("DSHUSD.p", "DSHUSD.pi", "DASHUSD.p", "DASHUSD"),
    "YFI": ("YFIUSD.p", "YFIUSD.pi", "YFIUSD"),
    "AAVE": ("AVEUSD.p", "AVEUSD.pi", "AAVEUSD.p", "AAVEUSD"),
    "ATOM": ("ATMUSD.p", "ATMUSD.pi", "ATOMUSD.p", "ATOMUSD"),
    "NEAR": ("NERUSD.p", "NERUSD.pi", "NEARUSD.p", "NEARUSD"),
    "XAU": ("GAUUSD.pi", "GAUUSD.p", "XAUUSD.pi", "XAUUSD.p", "XAUUSD"),
    "GAUUSD": ("GAUUSD.pi", "GAUUSD.p", "GAUUSD"),
    "CL": ("USWTI.p", "USOUSD", "USOUSD.pi", "USOIL", "WTI"),
    "BZ": ("UKBRENT.p", "UKOUSD", "UKOIL", "BRENT"),
    "UKBRENT": ("UKBRENT.p", "UKOUSD", "UKOIL", "BRENT"),
    "COPPER": ("COPPER.p", "COPPER", "XCUUSD.p"),
    "XMR": ("XMRUSD.p", "XMRUSD.pi", "XMRUSD"),
    "ZEC": ("ZECUSD.p", "ZECUSD.pi", "ZECUSD"),
    "BCH": ("BCHUSD.p", "BCHUSD.pi", "BCHUSD"),
    "XLM": ("XLMUSD.p", "XLMUSD.pi", "XLMUSD"),
    "TRX": ("TRXUSD.p", "TRXUSD.pi", "TRXUSD"),
    "BNB": ("BNBUSD.p", "BNBUSD.pi", "BNBUSD"),
    "AVAX": ("AVXUSD.p", "AVAXUSD.p", "AVAXUSD.pi"),
    "UNI": ("UNIUSD.p", "UNIUSD.pi", "UNIUSD"),
    "XPT": ("XPTUSD.pi", "XPTUSD.p", "XPTUSD"),
    "XPD": ("XPDUSD.pi", "XPDUSD.p", "XPDUSD"),
    "SPX": ("SP500.p", "US500.p", "SPX500.p", "SPX500", "SP500", "US500"),
    "SP500": ("SP500.p", "US500.p", "SPX500.p", "SP500", "SPX500", "US500"),
    "SPX500": ("SP500.p", "SPX500.p", "US500.p", "SPX500"),
    "SPY": ("SP500.p", "US500.p", "SPX500.p", "US500", "SPX500", "SPY"),
    "NDX": ("NAS100.p", "NDX100.p", "USTEC.p", "NDX100", "NAS100"),
    "NAS100": ("NAS100.p", "NDX100.p", "USTEC.p", "NAS100", "NDX100"),
    "NDX100": ("NAS100.p", "NDX100.p", "USTEC.p", "NDX100"),
    "QQQ": ("NAS100.p", "NDX100.p", "USTEC.p", "NAS100", "USTEC", "NDX100", "QQQ"),
    "US2000": ("US2000.p", "US2000"),
    "IWM": ("US2000.p", "US2000", "IWM"),
    "GER40": ("GER40.p", "GER40", "GER30"),
    "GER30": ("GER30", "GER30.p", "GER40.p", "GER40"),
    "UK100": ("UK100.p", "UK100"),
    "AU200": ("AU200.p", "AU200", "AUS200"),
    "FR40": ("FR40.p", "FR40", "FRA40"),
    "STOXX50": ("STOXX50.p", "STOXX50", "EUSTX50"),
    "SWISS20": ("SWISS20.p", "SWISS20", "SWI20"),
    "NETH25": ("NETH25.p", "NETH25", "NTH25"),
    "CHINA50": ("CHINA50.p", "CHINA50"),
    "DJ30": ("DJ30.p", "US30.p", "DJ30", "US30"),
    "US30": ("US30", "US30.p", "DJ30.p", "DJ30"),
    "HK50": ("HK50.p", "HK50"),
    "JP225": ("JP225.p", "JP225"),
    "USDCNH": ("USDCNH.pi", "USDCNH.p", "USDCNH"),
    "GOOGL": ("GOOGL.p", "GOOGL", "GOOG"),
}


_FACTOR_BUCKETS: dict[str, tuple[str, ...]] = {
    "US_SEMI": ("NVDA", "AMD", "MU", "AVGO", "TSM", "INTC", "SNDK", "DRAM", "ASML", "ARM"),
    "US_TECH": ("AAPL", "MSFT", "GOOGL", "GOOG", "AMZN", "META", "TSLA", "NFLX", "ORCL", "PLTR", "QQQ", "NAS100", "NDX100", "NDX"),
    "US_CRYPTO_EQ": ("COIN", "MSTR", "CRCL", "HOOD"),
    "US_BROAD": ("SPY", "SPX", "SP500", "SPX500", "IWM", "US2000", "DJ30", "US30"),
    "EU_IDX": ("GER40", "GER30", "UK100", "FR40", "FRA40", "STOXX50", "EUSTX50", "SWISS20", "SWI20", "NETH25", "NTH25"),
    "ASIA_IDX": ("HK50", "JP225", "JPN225", "AU200", "AUS200", "CHINA50", "CN50"),
    "COMMODITY": ("XAU", "GAUUSD", "XAG", "CL", "BZ", "UKBRENT", "COPPER", "XPT", "XPD", "NATGAS", "PAXG", "XAUT"),
}


# Buckets that are one risk factor by construction: a semiconductor short and a Nasdaq short
# are the same US equity beta, so the per-bucket position cap is also enforced on the family.
_FACTOR_FAMILIES: dict[str, str] = {
    "US_SEMI": "US_EQUITY_BETA",
    "US_TECH": "US_EQUITY_BETA",
    "US_CRYPTO_EQ": "US_EQUITY_BETA",
    "US_BROAD": "US_EQUITY_BETA",
}


def _symbol_factor_bucket(sym: str) -> str:
    """Map canonical symbol onto correlated factor risk bucket for concentration caps."""
    clean = str(sym or "").upper().strip()
    if clean.endswith("USDT") and len(clean) > 4:
        clean = clean[:-4]
    for bucket, members in _FACTOR_BUCKETS.items():
        if clean in members:
            return bucket
    if len(clean) == 6 and clean.isalpha():
        if "CHF" in clean:
            return "CHF_CARRY"
        if "JPY" in clean:
            return "FX_JPY"
        if "USD" in clean:
            return "FX_USD"
        if "EUR" in clean or "GBP" in clean:
            return "FX_EUR_GBP"
        return "FX_OTHER"
    return "CRYPTO_BETA"


_FX_EXPLICIT_SYMS: frozenset[str] = frozenset({
    "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD",
    "EURGBP", "EURJPY", "GBPJPY", "AUDJPY", "EURCHF", "CADJPY", "NZDJPY", "EURAUD",
    "GBPCAD", "GBPAUD", "CHFJPY", "EURCAD", "GBPNZD", "GBPCHF", "EURNZD",
    "AUDCAD", "NZDCAD", "AUDNZD", "CADCHF", "AUDCHF", "NZDCHF",
    "USDCNH", "USDDKK", "EURHKD", "USDSGD", "EURSGD", "SGDJPY", "GBPSGD",
    "AUDSGD", "NZDSGD", "USDMXN", "USDZAR", "USDSEK", "EURNOK", "USDNOK", "USDHUF",
})
_COMMODITY_EXPLICIT_SYMS: frozenset[str] = frozenset({
    "XAU", "XAG", "XPT", "XPD", "CL", "BZ", "NATGAS", "COPPER", "GAUUSD", "UKBRENT", "PAXG", "XAUT",
})
_INDEX_EXPLICIT_SYMS: frozenset[str] = frozenset({
    "SPY", "QQQ", "IWM", "SOXL", "SOXS", "TQQQ", "SMH", "XLE", "GDX", "IBIT",
    "EWY", "EWJ", "KORU", "NAS100", "NDX100", "NDX",
    "SP500", "SPX", "SPX500", "US30", "DJ30", "GER30", "GER40", "JP225", "JPN225",
    "HK50", "US2000", "UK100", "AU200", "AUS200", "FR40", "FRA40",
    "STOXX50", "EUSTX50", "SWISS20", "SWI20", "NETH25", "NTH25", "CHINA50", "CN50",
})
_EQUITY_EXPLICIT_SYMS: frozenset[str] = frozenset({
    "NVDA", "AAPL", "MSFT", "GOOGL", "GOOG", "AMZN", "META", "TSLA", "AMD", "AVGO", "TSM",
    "INTC", "MU", "SNDK", "SKHY", "DRAM", "ARM", "ASML", "ORCL", "PLTR", "NFLX", "CRWD", "SMCI",
    "DELL", "MSTR", "COIN", "HOOD", "CRCL", "JPM", "GS", "XOM", "LLY", "BABA",
    "CRWV", "NBIS", "SPCX", "OPENAI", "ANTHROPIC", "ANT",
    "MC", "MBG", "ADS", "BAYN", "BMW", "VOW3", "NKE", "KO",
})


def _symbol_asset_class(sym: str) -> str:
    """Classify canonical symbol into FX / COMMODITY / EQUITY / INDEX_ETF / CRYPTO."""
    clean = str(sym or "").upper().strip()
    if clean.endswith("USDT") and len(clean) > 4:
        clean = clean[:-4]
    if clean in _FX_EXPLICIT_SYMS:
        return "FX"
    if clean in _COMMODITY_EXPLICIT_SYMS:
        return "COMMODITY"
    if clean in _INDEX_EXPLICIT_SYMS:
        return "INDEX_ETF"
    if clean in _EQUITY_EXPLICIT_SYMS:
        return "EQUITY"
    bkt = _symbol_factor_bucket(clean)
    if bkt in ("CHF_CARRY", "FX_JPY", "FX_USD", "FX_EUR_GBP", "FX_OTHER"):
        return "FX"
    if bkt == "COMMODITY":
        return "COMMODITY"
    if bkt in ("US_SEMI", "US_CRYPTO_EQ"):
        return "EQUITY"
    if bkt == "US_TECH" and clean not in ("QQQ", "NAS100", "NDX100", "NDX"):
        return "EQUITY"
    if bkt in ("US_BROAD", "US_TECH", "EU_IDX", "ASIA_IDX"):
        return "INDEX_ETF"
    return "CRYPTO"


def estimated_non_spread_cost_bps(sym: str) -> float:
    """Conservative round-trip commission + execution slippage floor (bps) by asset class."""
    return float(Z2_LIVE_NON_SPREAD_COST_BPS[_symbol_asset_class(sym)])


def estimate_daily_adverse_swap_usd(info: Any, lots: float, is_buy: bool, mid_px: float) -> float:
    """Estimate 1-day adverse overnight swap cost in USD from MT5 symbol_info (0.0 if favorable/unavailable)."""
    if info is None or lots <= 0.0:
        return 0.0
    mode = int(getattr(info, "swap_mode", 0) or 0)
    raw_swap = float(getattr(info, "swap_long" if is_buy else "swap_short", 0.0) or 0.0)
    if not math.isfinite(raw_swap) or raw_swap >= 0.0 or mode <= 0:
        return 0.0
    adv = abs(raw_swap)
    cs = float(getattr(info, "trade_contract_size", 0.0) or 0.0)
    point = float(getattr(info, "point", 0.0) or 0.0)
    tv = float(getattr(info, "trade_tick_value", 0.0) or 0.0)
    ts = float(getattr(info, "trade_tick_size", 0.0) or 0.0)
    cur_profit = str(getattr(info, "currency_profit", "") or "").upper().strip()
    has_tv = math.isfinite(tv) and tv > 0.0 and math.isfinite(ts) and ts > 0.0
    if mode == 1:  # SYMBOL_SWAP_MODE_POINTS (convert via tick_value/tick_size into deposit currency USD)
        if has_tv and point > 0.0:
            return round(adv * (tv / ts) * point * lots, 4)
        if cs > 0.0 and point > 0.0 and (not cur_profit or cur_profit == "USD"):
            return round(adv * point * cs * lots, 4)
        return 0.0
    if mode == 5:  # SYMBOL_SWAP_MODE_CURRENCY_DEPOSIT (direct USD/lot)
        return round(adv * lots, 4)
    if mode == 2 and mid_px > 0.0:  # SYMBOL_SWAP_MODE_CURRENCY_SYMBOL (convert quote->USD via tick_value)
        if has_tv and cs > 0.0:
            return round(adv * lots * mid_px * ((tv / ts) / cs), 4)
        if not cur_profit or cur_profit == "USD":
            return round(adv * lots * mid_px, 4)
        return 0.0
    if mode == 3 and cs > 0.0 and mid_px > 0.0:  # SYMBOL_SWAP_MODE_INTEREST_CURRENT (% per year)
        quote_usd_mult = ((tv / ts) / cs) if has_tv else (1.0 if (not cur_profit or cur_profit == "USD") else 0.0)
        return round((adv / 100.0) * (cs * lots * mid_px) * quote_usd_mult / 360.0, 4) if quote_usd_mult > 0.0 else 0.0
    return 0.0


def z2_live_trade_key(sym: str, setup_tag: str, side: str, confirm_bar_at: int) -> str:
    return f"LIVE:{sym}:30M:{Z2_LIVE_SETUP}:{setup_tag}:{side}:{int(confirm_bar_at)}"


def signal_trade_key(sig: dict[str, Any]) -> str | None:
    """Ledger key of a tracker signal, or None when the signal is malformed."""
    sym = str(sig.get("sym") or "").upper().strip()
    if sym.endswith("USDT") and len(sym) > 4:
        sym = sym[:-4]
    side = str(sig.get("side") or "").lower().strip()
    try:
        confirm_bar = int(sig.get("confirmBarAt") or 0)
    except (TypeError, ValueError):
        return None
    if not sym or side not in ("long", "short") or confirm_bar <= 0:
        return None
    return z2_live_trade_key(sym, str(sig.get("setupTag") or "Z2").upper().strip(), side, confirm_bar)


def idempotency_comment(trade_key: str) -> str:
    """Per-signal broker comment (19 chars, inside MT5's 31-char limit).

    Every route (API market, API limit, F9 GUI) stamps the same token, so a
    request whose outcome was lost can be found again on the broker book or in
    deal history instead of being sent twice.  Only lowercase letters, digits and
    `_` are used: the F9 route types the comment key by key, and that character
    set is the one already proven on the live dialog.
    """
    return f"{Z2_LIVE_COMMENT}_{hashlib.sha1(trade_key.encode('utf-8')).hexdigest()[:8]}"


def _is_engine_order(rec: dict[str, Any]) -> bool:
    return int(rec.get("magic") or 0) == ENGINE_MAGIC or str(rec.get("comment") or "").startswith(Z2_LIVE_COMMENT)


def _grid_price(value: float, digits: int, tick_size: float, rounding: str) -> float:
    d = max(0, int(digits or 0))
    if not tick_size or not math.isfinite(tick_size) or tick_size <= 0 or not math.isfinite(value):
        return round(float(value), d)
    tick = Decimal(str(tick_size))
    snapped = (Decimal(str(value)) / tick).to_integral_value(rounding=rounding) * tick
    return round(float(snapped), d)


def compute_spread_safe_server_sl(
    side: str | int,
    logical_sl: float,
    live_spread: float,
    sl_dist: float,
    digits: int,
    tick_size: float = 0.0,
) -> float:
    """Compute server-side catastrophic MT5 SL cushioned outside normal spread noise.

    Keeps a mandatory server-side bracket on MT5 at all times while preventing Ask/Bid spread
    spikes from prematurely kicking out positions whose actual chart price (Bid) never hit `logical_sl`.
    """
    is_buy = side == 1 or str(side).lower() in ("long", "buy")
    sp = max(0.0, float(live_spread or 0.0))
    dist = max(0.0, float(sl_dist or 0.0))
    shield = min(0.65 * dist, max(2.5 * sp, 0.10 * dist))
    srv = (float(logical_sl) - shield) if is_buy else (float(logical_sl) + shield)
    return _grid_price(srv, digits, tick_size, ROUND_FLOOR if is_buy else ROUND_CEILING)


def _detect_broker_clock_offset_sec(
    mt5_mod: Any,
    now_ts: int,
    sample_syms: tuple[str, ...] = (),
) -> int:
    """Infer integer-hour MT5 broker server clock offset (e.g. +7200s for EET UTC+2)."""
    probes: list[str] = [
        "BTCUSD.pi", "BTCUSD", "EURUSD.pi", "EURUSD",
        "ETHUSD.pi", "ETHUSD", "AUDUSD.pi", "NZDUSD.pi",
        "USDCHF.pi", "SP500.p", "SPX500", "NAS100.p",
        "XAUUSD.pi", "XAUUSD",
    ]
    for s in sample_syms:
        if s and s not in probes:
            probes.append(s)
    hour_votes: list[int] = []
    for cand in probes:
        try:
            tk = mt5_mod.symbol_info_tick(cand)
        except Exception:
            tk = None
        tk_ts = int(getattr(tk, "time", 0) or 0) if tk is not None else 0
        if tk_ts <= 0:
            continue
        diff = tk_ts - int(now_ts)
        hr_off = int(round(diff / 3600.0)) * 3600
        if -28800 <= hr_off <= 28800 and abs(diff - hr_off) <= 180:
            hour_votes.append(hr_off)
    if not hour_votes:
        return 0
    hour_votes.sort()
    return int(hour_votes[len(hour_votes) // 2])


def compute_z2_runner_trail_sl(
    side: str | int,
    entry: float,
    sl_orig: float,
    cur_sl: float,
    best_px: float,
    closed_atr: float,
    fav_px_for_mfe: float,
    max_r_seen: float = 0.0,
    *,
    be_trigger_r: float = 2.00,
    be_lock_r: float = 0.35,
    mid_trigger_r: float = float("inf"),
    mid_lock_r: float = 0.0,
    runner_trigger_r: float = 2.75,
    runner_floor_r: float = 1.50,
    runner_atr_mult: float = 1.50,
) -> tuple[float, float, float, str]:
    """Multi-stage monotonic trailing stop calibrated for Z2+BOS expectancy.

    Default thresholds lock +0.35R at +2.00R and runner Chandelier at +2.75R; when
    `mid_trigger_r` is configured (e.g. STEP3_PRO50: +1.50->-0.65 | +2.00->+0.35 | +3.00->+1.50),
    advances monotonically across all three profit-capture stages without choking runners.
    """
    is_buy = side == 1 or str(side).lower() in ("long", "buy")
    e = float(entry)
    s0 = float(sl_orig)
    risk = abs(e - s0)
    if risk <= 1e-12:
        return float(cur_sl), float(max_r_seen), float(best_px), "INVALID_RISK"

    fp = float(fav_px_for_mfe)
    new_best = max(float(best_px), fp) if is_buy else min(float(best_px), fp)
    mfe_r = (new_best - e) / risk if is_buy else (e - new_best) / risk
    max_r = max(float(max_r_seen), mfe_r)

    if max_r < float(be_trigger_r):
        phase = "BE_ARMED" if ((is_buy and cur_sl > e) or ((not is_buy) and cur_sl < e)) else "INITIAL"
        return float(cur_sl), max_r, new_best, phase

    cand = (e + float(be_lock_r) * risk) if is_buy else (e - float(be_lock_r) * risk)
    phase = f"CUSHION_{be_lock_r:+.2f}R" if float(be_lock_r) < 0.0 else f"BE_+{be_lock_r:.2f}R"
    if max_r >= float(mid_trigger_r):
        mid_sl = (e + float(mid_lock_r) * risk) if is_buy else (e - float(mid_lock_r) * risk)
        cand = max(cand, mid_sl) if is_buy else min(cand, mid_sl)
        phase = f"CUSHION_{mid_lock_r:+.2f}R" if float(mid_lock_r) < 0.0 else f"STEP2_+{mid_lock_r:.2f}R"
    if max_r >= float(runner_trigger_r):
        floor_sl = (e + float(runner_floor_r) * risk) if is_buy else (e - float(runner_floor_r) * risk)
        chand_dist = max(float(closed_atr) * float(runner_atr_mult), risk * 0.50)
        chand_sl = (new_best - chand_dist) if is_buy else (new_best + chand_dist)
        cand = max(cand, floor_sl, chand_sl) if is_buy else min(cand, floor_sl, chand_sl)
        phase = f"RUNNER_+{runner_floor_r:.2f}R"

    new_sl = max(float(cur_sl), cand) if is_buy else min(float(cur_sl), cand)
    return float(new_sl), max_r, new_best, phase


def _mt5_candidates(sym: str) -> list[str]:
    clean = str(sym or "").upper().strip()
    if clean.endswith("USDT") and len(clean) > 4:
        clean = clean[:-4]
    if clean in _SPECIAL_MT5_CANDIDATES:
        return list(_SPECIAL_MT5_CANDIDATES[clean])
    if len(clean) == 6 and clean.isalpha():
        return [f"{clean}.pi", f"{clean}.p", clean]
    return [f"{clean}USD.pi", f"{clean}USD.p", f"{clean}USD", clean]


def _resolve_mt5_symbol(mt5_mod: Any, sym: str) -> str:
    cands = _mt5_candidates(sym)
    first_found = ""
    for cand in cands:
        try:
            info = mt5_mod.symbol_info(cand)
            if info is None:
                continue
            mt5_mod.symbol_select(cand, True)
            if not first_found:
                first_found = cand
            tick = mt5_mod.symbol_info_tick(cand)
            if tick is not None and float(getattr(tick, "bid", 0.0) or 0.0) > 0.0:
                return cand
        except Exception:
            continue
    return first_found or cands[0]


def _pick_filling_mode(mt5_mod: Any, info: Any) -> int:
    fm = int(getattr(info, "filling_mode", 0) or 0)
    if fm & 2:
        return int(getattr(mt5_mod, "ORDER_FILLING_IOC", 1))
    if fm & 1:
        return int(getattr(mt5_mod, "ORDER_FILLING_FOK", 0))
    return int(getattr(mt5_mod, "ORDER_FILLING_RETURN", getattr(mt5_mod, "ORDER_FILLING_IOC", 1)))


def _canonical_sym_from_mt5(msym: str) -> str:
    base = str(msym or "").split(".")[0].upper()
    for sym_k, cands in _SPECIAL_MT5_CANDIDATES.items():
        if msym in cands or base in cands:
            return sym_k
    if len(base) == 6 and base.endswith("USD") and not any(
        base.startswith(fx) for fx in ("EUR", "GBP", "AUD", "NZD")
    ):
        return base[:-3]
    return base


class Z2LiveExecutor:
    """Manages MT5 #12198074 telemetry, $15-$20/trade auto-punching, spread gate, optional/uncapped position limits, and monotonic trailing SL."""

    def __init__(
        self,
        store: Any,
        *,
        mt5_mod: Any = None,
        min_trade_risk_usd: float | None = None,
        per_trade_risk_usd: float = Z2_LIVE_PER_TRADE_RISK_USD,
        max_book_risk_usd: float | None = Z2_LIVE_MAX_BOOK_RISK_USD,
        max_open_positions: int | None = Z2_LIVE_MAX_OPEN_POSITIONS,
        max_spread_bps_by_sym: dict[str, float] | None = None,
        default_max_spread_bps: float | None = None,
        signal_max_age_sec: int = Z2_LIVE_SIGNAL_MAX_AGE_SEC,
        dd_limit_pct: float = Z2_LIVE_DD_LIMIT_PCT,
        daily_loss_halt_usd: float | None = Z2_LIVE_DAILY_LOSS_HALT_USD,
        auto_disarm_breakers: bool = Z2_LIVE_AUTO_DISARM_BREAKERS,
        adopt_manual_sls: bool = Z2_LIVE_ADOPT_MANUAL_SLS,
        max_spread_sl_ratio: float = Z2_LIVE_MAX_SPREAD_SL_RATIO,
        min_eff_r: float = Z2_LIVE_MIN_EFF_R,
        factor_bucket_max_pos: int | None = None,
        factor_bucket_max_risk_usd: float | None = None,
        dedup_manual_legs: bool = False,
        gui_fallback: bool | None = None,
        gui_executor: Any = None,
        limit_on_drift: bool = False,
        allow_min_lot_fallback: bool = Z2_LIVE_ALLOW_MIN_LOT_FALLBACK,
        min_lot_max_risk_usd: float = Z2_LIVE_MIN_LOT_MAX_RISK_USD,
        short_exit_spread_risk: bool = False,
        hold_bracket: bool = False,
        corr_cap_rho: float = 0.0,
        corr_cluster_max_risk_usd: float = 0.0,
        corr_hard_rho: float = 0.94,
        corr_cluster_max_legs: int = 2,
        corr_split_mode: bool = False,
        corr_split_floor_usd: float = 6.0,
        max_total_cost_sl_ratio: float = 0.0,
        max_daily_swap_risk_ratio: float = 0.0,
        blocked_asset_classes: Iterable[str] | None = None,
        trail_kwargs: dict[str, float] | None = None,
        tp_r_mult: float = 3.5,
        max_atr_pct: float = 0.0,
        vol_regime_sizing: bool = False,
        require_markov_aligned: bool = False,
        block_oi_flush_exhausted: bool = False,
        max_ema233_atr: float = 0.0,
        max_ema233_pct: float = 0.0,
        core_quality_gate: bool = False,
        etf_5d_scaler: bool = False,
        vrp_scaler: bool = False,
        crypto_vpin_markov_gate: bool = False,
        dd_throttle_pct: float = 0.0,
        dd_throttle_scale: float = 0.65,
        per_asset_guardrails_enabled: bool = True,
        sl_guard_ttl_sec: float = 300.0,
    ) -> None:
        self.store = store
        # Hold the original stop to target (no break-even lock / runner trail).  Excursion
        # telemetry (max_r, best_px) keeps updating; only the stop stays where it was sized.
        self.hold_bracket = bool(hold_bracket)
        if self.hold_bracket:
            self._trail_kwargs: dict[str, float] = {"be_trigger_r": float("inf")}
        elif trail_kwargs:
            self._trail_kwargs = {str(k): float(v) for k, v in trail_kwargs.items()}
        else:
            self._trail_kwargs = {}
        self.blocked_asset_classes: frozenset[str] = frozenset(
            str(c).upper().strip() for c in (blocked_asset_classes or ()) if str(c).strip()
        )
        self.tp_r_mult = max(2.01, float(tp_r_mult))
        # Veto an entry whose signed 30m return correlation with any open/pending leg reaches
        # this ceiling (0 disables).  When corr_cluster_max_risk_usd > 0, up to 2 correlated legs
        # (rho < corr_hard_rho) can share the bounded cluster risk budget instead of 1-leg lockout.
        self.corr_cap_rho = max(0.0, float(corr_cap_rho))
        self.corr_cluster_max_risk_usd = max(0.0, float(corr_cluster_max_risk_usd))
        self.corr_hard_rho = max(self.corr_cap_rho, float(corr_hard_rho))
        self.corr_cluster_max_legs = max(1, int(corr_cluster_max_legs))
        self.corr_split_mode = bool(corr_split_mode)
        self.corr_split_floor_usd = max(1.0, float(corr_split_floor_usd))
        self._ret_cache: dict[tuple[str, int], dict[int, float]] = {}
        # Total round-trip friction (spread + commission/slippage floor) / SL distance cap (0 disables).
        self.max_total_cost_sl_ratio = max(0.0, float(max_total_cost_sl_ratio))
        # 1-day adverse swap / trade risk cap (0 disables); blocks YFI-class rollover traps.
        self.max_daily_swap_risk_ratio = max(0.0, float(max_daily_swap_risk_ratio))
        # OOS-verified regime gate: only enter when the prior-day Markov state favors the side.
        # reports/z2_6y_regime_upgrade_2026-12-17.md: MARKOV_ALIGN passes every acceptance gate.
        self.require_markov_aligned = bool(require_markov_aligned)
        # OOS-verified Beyond-Horizon gates (block exhausted OI flush <=-0.35%, >30 ATR chase, and low-VPIN non-Markov crypto chop).
        self.block_oi_flush_exhausted = bool(block_oi_flush_exhausted)
        self.max_ema233_atr = max(0.0, float(max_ema233_atr))
        self.max_ema233_pct = max(0.0, float(max_ema233_pct))
        self.core_quality_gate = bool(core_quality_gate)
        self.etf_5d_scaler = bool(etf_5d_scaler)
        self._etf_cache: tuple[float, float | None] = (0.0, None)
        self.vrp_scaler = bool(vrp_scaler)
        self._vrp_cache: tuple[float, float | None] = (0.0, None)
        self.crypto_vpin_markov_gate = bool(crypto_vpin_markov_gate)
        # 30m ATR/Close extreme blowoff cap (0 disables; OOS V6_CAP025_CONT uses 0.025).
        self.max_atr_pct = max(0.0, float(max_atr_pct))
        # Scale-invariant sd16/sd96 (volComp) smooth sizing ramp inside [min_trade_risk_usd, per_trade_risk_usd].
        self.vol_regime_sizing = bool(vol_regime_sizing)
        # A short is bought back at Ask: when the chart (Bid) price reaches the stop the
        # realized loss is stop distance + spread.  When enabled, shorts are sized on that
        # full distance and the F9 broker stop is spread-normalized to the chart level.
        self.short_exit_spread_risk = bool(short_exit_spread_risk)
        self._mt5_override = mt5_mod
        self.gui_fallback = (
            bool(gui_fallback)
            if gui_fallback is not None
            else (False if mt5_mod is not None else bool(Z2_LIVE_GUI_FALLBACK))
        )
        self._gui_executor = gui_executor
        self.limit_on_drift = bool(limit_on_drift)
        self.per_trade_risk_usd = min(float(per_trade_risk_usd), float(HARD_CAP_USD))
        if min_trade_risk_usd is None:
            raw_min = Z2_LIVE_PER_TRADE_MIN_RISK_USD if abs(self.per_trade_risk_usd - Z2_LIVE_PER_TRADE_RISK_USD) < 1e-9 else self.per_trade_risk_usd
        else:
            raw_min = float(min_trade_risk_usd)
        self.min_trade_risk_usd = max(1.0, min(raw_min, self.per_trade_risk_usd))
        self.allow_min_lot_fallback = bool(allow_min_lot_fallback)
        self.min_lot_max_risk_usd = max(self.per_trade_risk_usd, float(min_lot_max_risk_usd))
        self.max_open_positions = (
            0 if (max_open_positions is None or int(max_open_positions) <= 0)
            else int(max_open_positions)
        )
        self.max_book_risk_usd = (
            0.0 if (max_book_risk_usd is None or float(max_book_risk_usd) <= 0.0)
            else max(self.per_trade_risk_usd, float(max_book_risk_usd))
        )
        self.max_spread_bps_by_sym = dict(max_spread_bps_by_sym or {})
        self.default_max_spread_bps = (
            float(default_max_spread_bps) if default_max_spread_bps is not None else Z2_LIVE_DEFAULT_SPREAD_CEILING_BPS
        )
        self.signal_max_age_sec = max(60, int(signal_max_age_sec))
        self.dd_limit_pct = float(dd_limit_pct)
        self.dd_throttle_pct = max(0.0, float(dd_throttle_pct))
        self.dd_throttle_scale = min(1.0, max(0.25, float(dd_throttle_scale)))
        self.per_asset_guardrails_enabled = bool(per_asset_guardrails_enabled)
        self.sl_guard: Any = None
        if self.per_asset_guardrails_enabled:
            try:
                from .per_asset_sl_audit import PerAssetSlGuard
                self.sl_guard = PerAssetSlGuard(store, ttl_sec=sl_guard_ttl_sec, class_resolver=_symbol_asset_class)
            except Exception:
                self.sl_guard = None
        self.daily_loss_halt_usd = (
            float(daily_loss_halt_usd) if daily_loss_halt_usd is not None and float(daily_loss_halt_usd) > 0.0 else None
        )
        self.auto_disarm_breakers = bool(auto_disarm_breakers)
        self.adopt_manual_sls = bool(adopt_manual_sls)
        self.max_spread_sl_ratio = float(max_spread_sl_ratio)
        self.min_eff_r = float(min_eff_r)
        self.factor_bucket_max_pos = max(0, int(factor_bucket_max_pos)) if factor_bucket_max_pos is not None else 0
        self.factor_bucket_max_risk_usd = (
            float(factor_bucket_max_risk_usd)
            if factor_bucket_max_risk_usd is not None
            else (float(Z2_FACTOR_BUCKET_MAX_RISK_USD) if self.factor_bucket_max_pos > 0 else 0.0)
        )
        self.dedup_manual_legs = bool(dedup_manual_legs)
        self._last_interlock_msg = ""
        self._warned_vetoes: dict[str, int] = {}
        self._closing_tickets: dict[int, int] = {}
        self._exec_lock = _MT5_CALL_LOCK
        self._last_tick_msc: dict[int, int] = {}
        self._last_sl_monitor: dict[str, Any] = {
            "active": False,
            "interval_ms": 500,
            "checks_total": 0,
            "tracked_positions": 0,
            "hits_closed": 0,
            "last_check_ts": 0,
            "last_check_ms": 0.0,
            "last_hit": None,
            "last_error": None,
        }

    def get_sl_monitor_status(self) -> dict[str, Any]:
        with self._exec_lock:
            out = dict(self._last_sl_monitor)
            if isinstance(out.get("last_hit"), dict):
                out["last_hit"] = dict(out["last_hit"])
            return out

    def spread_ceiling_bps(self, sym: str) -> float:
        return spread_ceiling_bps_for_symbol(
            sym,
            overrides=self.max_spread_bps_by_sym,
            default_bps=self.default_max_spread_bps,
        )

    def _target_risk_usd(self, sig: dict[str, Any], headroom: float) -> float:
        lo = min(self.min_trade_risk_usd, self.per_trade_risk_usd)
        hi = self.per_trade_risk_usd
        r_mult = float(sig.get("riskMult") or 1.0)
        vol_comp: float | None = None
        vc_raw = sig.get("volComp")
        if vc_raw is not None:
            try:
                vc_f = float(vc_raw)
                if math.isfinite(vc_f) and vc_f > 0.0:
                    vol_comp = vc_f
            except (TypeError, ValueError):
                vol_comp = None
        if str(sig.get("setupTag") or "Z2").upper().strip() == "SQZ":
            raw_target = 0.5 * (lo + hi)
        elif self.vol_regime_sizing and vol_comp is not None:
            # Funded-account DD control (Round 2 C3+VC85): reward compressed vol_comp <= 0.85,
            # throttle expanded high-DD vol_comp >= 1.10; blend w/ VPIN (25%) + Hawkes/Markov (20%).
            vol_t = max(0.0, min(1.0, (1.10 - vol_comp) / 0.25))
            vp_raw = sig.get("vpinRank")
            hk_raw = sig.get("hawkesBurst")
            mk_raw = sig.get("markovAligned")
            if vp_raw is None and hk_raw is None and mk_raw is None:
                conv_t = vol_t
            else:
                try:
                    vp_f = float(vp_raw) if vp_raw is not None else float("nan")
                    vp_t = max(0.0, min(1.0, (vp_f - 0.25) / 0.50)) if math.isfinite(vp_f) else vol_t
                except (TypeError, ValueError):
                    vp_t = vol_t
                hk_ok = 1.0 if bool(hk_raw) else 0.0
                mk_ok = 1.0 if bool(mk_raw) else 0.0
                conv_t = 0.55 * vol_t + 0.25 * vp_t + 0.20 * max(hk_ok, mk_ok)
            raw_target = lo + conv_t * (hi - lo)
        elif r_mult > 1.05:
            # A+ Markov / Orderflow Crowding tier: scale decisively to top of risk band ($20.00).
            raw_target = hi
        else:
            z_abs = abs(float(sig.get("zScore") or 0.0))
            t = max(0.0, min(1.0, (z_abs - 2.0) / 1.5))
            raw_target = lo + t * (hi - lo)
        if 0.1 <= r_mult < 0.999:
            raw_target = max(lo, raw_target * r_mult)
        if self.etf_5d_scaler:
            etf_mult = self._etf_5d_risk_mult(str(sig.get("sym") or ""), str(sig.get("side") or ""))
            raw_target = max(lo, min(hi, raw_target * etf_mult))
        if self.vrp_scaler:
            vrp_mult = self._vrp_risk_mult(str(sig.get("sym") or ""), str(sig.get("side") or ""))
            raw_target = max(lo, min(hi, raw_target * vrp_mult))
        return round(min(raw_target, float(headroom), hi), 2)

    def _etf_5d_risk_mult(self, sym: str, side: str) -> float:
        """Soft T-1 lagged Crypto ETF 5D flow scaler (1.15x tailwind / 0.85x headwind; neutral on stale/non-crypto)."""
        try:
            cls_name = _symbol_asset_class(sym)
            if cls_name != "CRYPTO":
                return 1.0
            now_m = time.monotonic()
            cached_t, cached_v = self._etf_cache
            if now_m - cached_t > 600.0:
                import csv
                p = Path(__file__).resolve().parents[2] / "historical_data" / "coinglass_macro" / "crypto_etf_netflows_1d.csv"
                val: float | None = None
                if p.exists():
                    today_day = int(time.time() // 86400)
                    last_row = None
                    with p.open("r", encoding="utf-8") as fh:
                        for row in csv.DictReader(fh):
                            try:
                                d_i = int(float(row["day"]))
                                if d_i < today_day:  # strictly T-1 finalized day (zero lookahead!)
                                    last_row = (d_i, float(row["etf_5d"]))
                            except Exception:
                                continue
                    if last_row is not None and (today_day - last_row[0]) <= 7:
                        val = last_row[1]
                self._etf_cache = (now_m, val)
                cached_v = val
            if cached_v is None or not math.isfinite(cached_v):
                return 1.0
            is_short = side.lower().strip() == "short"
            if is_short:
                return 1.15 if cached_v < 0.0 else 0.85
            return 1.15 if cached_v > 0.0 else 0.85
        except Exception:
            return 1.0

    def _vrp_risk_mult(self, sym: str, side: str) -> float:
        """Causal closed-1H Deribit BTC VRP (DVOL - RV7d) soft scaler: 1.15x when VRP <= 0 (short-gamma squeeze), 0.90x else.

        Neutral 1.0x for non-crypto, non-short, or network failure. Verified on 43,509 dense 1H bars
        (2022-2026): ALL33 Cal 2.73->3.00, DD 87.1->79.1, t=+5.02->+5.11; D11c Cal 2.16->2.40, DD 30.8->27.5.
        """
        try:
            if side.lower().strip() != "short":
                return 1.0
            cls_name = _symbol_asset_class(sym)
            if cls_name != "CRYPTO":
                return 1.0
            now_m = time.monotonic()
            cached_t, cached_v = self._vrp_cache
            if now_m - cached_t > 1800.0:
                import json as _json
                import urllib.request as _ur

                val: float | None = None
                now_ms = int(time.time() * 1000)
                start_ms = now_ms - 6 * 3600 * 1000
                u_dv = (
                    "https://www.deribit.com/api/v2/public/get_volatility_index_data"
                    f"?currency=BTC&start_timestamp={start_ms}&end_timestamp={now_ms}&resolution=3600"
                )
                with _ur.urlopen(u_dv, timeout=6) as r:
                    dv_rows = (_json.loads(r.read()).get("result") or {}).get("data") or []
                with _ur.urlopen("https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=1h&limit=175", timeout=6) as r:
                    kl = _json.loads(r.read())
                # Drop forming tail bar on both feeds (strictly closed 1H bars)
                dv_closed = dv_rows[:-1] if len(dv_rows) >= 2 else dv_rows
                kl_closed = kl[:-1] if len(kl) >= 2 else kl
                if dv_closed and len(kl_closed) >= 49:
                    dvol_c = float(dv_closed[-1][4])
                    closes = [float(x[4]) for x in kl_closed[-169:]]
                    rets = [math.log(closes[i] / closes[i - 1]) * 100.0 for i in range(1, len(closes)) if closes[i - 1] > 0.0 and closes[i] > 0.0]
                    if len(rets) >= 48:
                        mu = sum(rets) / len(rets)
                        var = sum((x - mu) ** 2 for x in rets) / max(1, len(rets) - 1)
                        rv7d = math.sqrt(max(0.0, var)) * math.sqrt(8760.0)
                        if math.isfinite(dvol_c) and math.isfinite(rv7d):
                            val = round(dvol_c - rv7d, 4)
                self._vrp_cache = (now_m, val)
                cached_v = val
            if cached_v is None or not math.isfinite(cached_v):
                return 1.0
            return 1.15 if cached_v <= 0.0 else 0.90
        except Exception:
            return 1.0

    def _ensure_mt5(self) -> Any:
        if self._mt5_override is not None:
            return self._mt5_override
        import MetaTrader5 as mt5

        if not mt5.initialize():
            raise RuntimeError(f"MT5 init failed: {mt5.last_error()}")
        return mt5

    def probe_and_snapshot_book(self, now_ts: int) -> tuple[dict[str, Any], float, float, float, float, list[dict[str, Any]], list[dict[str, Any]], list[Any]]:
        status: dict[str, Any] = {
            "connected": False,
            "login": None,
            "server": "",
            "company": "",
            "equity": 0.0,
            "balance": 0.0,
            "margin_free": 0.0,
            "margin_level": 0.0,
            "trade_allowed": False,
            "gui_fallback": False,
            "account_match": False,
            "expected_login": ACCOUNT_LOGIN,
            "reason": "MT5_OFFLINE",
        }
        with self._exec_lock:
            try:
                mt5 = self._ensure_mt5()
                ai = mt5.account_info()
                ti = mt5.terminal_info()
                if ai is None:
                    status["reason"] = "MT5_NOT_LOGGED_IN"
                    return status, 0.0, 0.0, 0.0, 0.0, [], [], []
                login = int(getattr(ai, "login", 0) or 0)
                currency = str(getattr(ai, "currency", "") or "")
                if ti is None:
                    status["reason"] = "MT5_TERMINAL_INFO_UNAVAILABLE"
                    return status, 0.0, 0.0, 0.0, 0.0, [], [], []
                trade_allowed = bool(getattr(ti, "trade_allowed", False))
                expert_attr = getattr(ai, "trade_expert", None)
                expert_allowed = True if expert_attr is None else bool(expert_attr)
                api_trade_allowed = bool(trade_allowed and expert_allowed)
                acc_ok = (login == ACCOUNT_LOGIN) and (currency == "USD")
                force_gui = bool(acc_ok and Z2_LIVE_EXEC_MODE == "gui")
                gui_allowed = bool(self.gui_fallback and Z2_LIVE_EXEC_MODE != "api")
                gui_ready = bool(acc_ok and (((not api_trade_allowed) and gui_allowed) or force_gui))
                reason = (
                    "GUI_F9_READY"
                    if gui_ready
                    else (
                        "READY"
                        if (acc_ok and api_trade_allowed)
                        else (
                            ("SERVER_EXPERT_DISABLED" if (trade_allowed and not expert_allowed) else "ALGO_TRADING_OFF")
                            if acc_ok
                            else f"WRONG_ACCOUNT(#{login}!=#{ACCOUNT_LOGIN})"
                        )
                    )
                )
                raw_eq = float(getattr(ai, "equity", 0.0) or 0.0)
                raw_bal = float(getattr(ai, "balance", 0.0) or 0.0)
                raw_profit = float(getattr(ai, "profit", 0.0) or 0.0)
                margin_free = float(getattr(ai, "margin_free", 0.0) or 0.0)
                margin_lvl = float(getattr(ai, "margin_level", 0.0) or 0.0)
                eq = round(raw_eq, 2) if math.isfinite(raw_eq) and raw_eq > 0 else 0.0
                bal = round(raw_bal, 2) if math.isfinite(raw_bal) and raw_bal > 0 else 0.0
                acc_flt = round(raw_profit, 2) if math.isfinite(raw_profit) else 0.0
                mf = round(margin_free, 2) if math.isfinite(margin_free) else 0.0
                status.update({
                    "connected": True,
                    "login": login,
                    "server": str(getattr(ai, "server", "") or ""),
                    "company": str(getattr(ai, "company", "") or ""),
                    "equity": eq if acc_ok else 0.0,
                    "balance": bal if acc_ok else 0.0,
                    "reported_equity": eq,
                    "margin_free": mf if acc_ok else 0.0,
                    "margin_level": round(margin_lvl, 2) if math.isfinite(margin_lvl) else 0.0,
                    "trade_allowed": api_trade_allowed,
                    "terminal_trade_allowed": trade_allowed,
                    "trade_expert": expert_allowed,
                    "gui_fallback": gui_ready,
                    "account_match": acc_ok,
                    "reason": reason,
                })
                if not acc_ok:
                    return status, 0.0, 0.0, 0.0, 0.0, [], [], []

                pos_trail = dict(self.store.get_kv("pos_trail", {}) or {})
                tot_risk = 0.0
                book_risk_verified = True
                pos_out: list[dict[str, Any]] = []
                positions = mt5.positions_get()
                if positions is None:
                    raise RuntimeError("positions_get returned no snapshot")
                for p in positions:
                    sl = float(getattr(p, "sl", 0.0) or 0.0)
                    tk_p = int(p.ticket)
                    tr_meta = pos_trail.get(str(tk_p)) or {}
                    magic_v = int(getattr(p, "magic", 0) or 0)
                    comm_str = str(getattr(p, "comment", "") or "")
                    is_engine = (
                        (magic_v == ENGINE_MAGIC)
                        or (str(tr_meta.get("exec_method") or "") == "GUI_F9")
                        or comm_str.startswith(Z2_LIVE_COMMENT)
                    )
                    logical_v = float(tr_meta.get("logical_sl") or 0.0)
                    effective_sl = logical_v if logical_v > 0.0 else sl
                    loss = 0.0
                    if effective_sl > 0.0:
                        ot = mt5.ORDER_TYPE_SELL if int(p.type) == 1 else mt5.ORDER_TYPE_BUY
                        pnl = mt5.order_calc_profit(ot, p.symbol, float(p.volume), float(p.price_open), effective_sl)
                        if pnl is None or not math.isfinite(float(pnl)):
                            book_risk_verified = False
                            pnl = 0.0
                        loss = abs(min(0.0, float(pnl or 0.0)))
                        tot_risk += loss
                    p_scale_v = float(tr_meta.get("proxy_scale") or 1.0)
                    if not (0.01 <= p_scale_v <= 100.0):
                        p_scale_v = 1.0
                    canon_sym = str(tr_meta.get("sym") or _canonical_sym_from_mt5(str(p.symbol))).upper()
                    try:
                        tk_live = mt5.symbol_info_tick(p.symbol)
                    except Exception:
                        tk_live = None
                    live_bid = float(getattr(tk_live, "bid", 0.0) or 0.0) if tk_live is not None else 0.0
                    live_ask = float(getattr(tk_live, "ask", 0.0) or 0.0) if tk_live is not None else 0.0
                    sp_v = max(0.0, live_ask - live_bid) if (live_bid > 0.0 and live_ask >= live_bid) else 0.0
                    mid_v = 0.5 * (live_bid + live_ask) if (live_bid > 0.0 and live_ask > 0.0) else 0.0
                    sp_bps_v = round((sp_v / mid_v) * 10000.0, 2) if mid_v > 0.0 else 0.0
                    sl_mode = (
                        "BID_LOGICAL" if logical_v > 0.0
                        else ("MT5_SERVER" if sl > 0.0 else "NAKED")
                    )
                    opened_msc = int(getattr(p, "time_msc", 0) or 0) or (int(getattr(p, "time", 0) or 0) * 1000)
                    profit_v = float(getattr(p, "profit", 0.0) or 0.0)
                    swap_v = float(getattr(p, "swap", 0.0) or 0.0)
                    comm_v = float(getattr(p, "commission", 0.0) or 0.0)
                    net_pos_pnl = round(profit_v + swap_v + comm_v, 2)
                    r_now_v = round(net_pos_pnl / loss, 3) if loss > 0.0 else 0.0
                    pos_out.append({
                        "ticket": tk_p,
                        "identifier": int(getattr(p, "identifier", 0) or 0),
                        "identifier": int(getattr(p, "identifier", 0) or 0),
                        "symbol": str(p.symbol),
                        "sym": canon_sym,
                        "side": "short" if int(p.type) == 1 else "long",
                        "volume": float(p.volume),
                        "entry": float(p.price_open),
                        "sl": sl,
                        "server_sl": sl,
                        "logical_sl": logical_v,
                        "tp": float(getattr(p, "tp", 0.0) or 0.0),
                        "proxy_scale": p_scale_v,
                        "sl_mode": sl_mode,
                        "is_engine": is_engine,
                        "sl_phase": str(tr_meta.get("phase") or ("INITIAL" if is_engine else "MANUAL")),
                        "max_r": float(tr_meta.get("max_r") or 0.0),
                        "r_now": r_now_v,
                        "live_bid": live_bid,
                        "live_ask": live_ask,
                        "spread": round(sp_v, 6),
                        "spread_bps": sp_bps_v,
                        "opened_msc": opened_msc,
                        "risk_usd": round(loss, 2),
                        "swap": round(swap_v, 2),
                        "commission": round(comm_v, 2),
                        "pnl": net_pos_pnl,
                        "profit": round(profit_v, 2),
                        "magic": magic_v,
                        "comment": str(getattr(p, "comment", "") or ""),
                    })

                ord_out: list[dict[str, Any]] = []
                orders = mt5.orders_get()
                if orders is None:
                    raise RuntimeError("orders_get returned no snapshot")
                for o in orders:
                    sl = float(getattr(o, "sl", 0.0) or 0.0)
                    vol = float(getattr(o, "volume_current", 0.0) or getattr(o, "volume_initial", 0.0) or 0.0)
                    loss = 0.0
                    if sl > 0 and vol > 0:
                        ot = mt5.ORDER_TYPE_SELL if int(o.type) in (1, 3, 5, 7) else mt5.ORDER_TYPE_BUY
                        pnl = mt5.order_calc_profit(ot, o.symbol, vol, float(o.price_open), sl)
                        if pnl is None or not math.isfinite(float(pnl)):
                            book_risk_verified = False
                            pnl = 0.0
                        loss = abs(min(0.0, float(pnl or 0.0)))
                        tot_risk += loss
                    ord_out.append({
                        "ticket": int(o.ticket),
                        "symbol": str(o.symbol),
                        "side": "short" if int(o.type) in (1, 3, 5, 7) else "long",
                        "volume": vol,
                        "entry": float(o.price_open),
                        "sl": sl,
                        "tp": float(getattr(o, "tp", 0.0) or 0.0),
                        "risk_usd": round(loss, 2),
                        "magic": int(getattr(o, "magic", 0) or 0),
                        "comment": str(getattr(o, "comment", "") or ""),
                    })

                deals: list[Any] = []
                if hasattr(mt5, "history_deals_get"):
                    # Look 90d back and +24h ahead so EET (UTC+2/+3) broker timestamps are never truncated.
                    dt_from = datetime.fromtimestamp(max(0, now_ts - 90 * 86400), tz=timezone.utc)
                    dt_to = datetime.fromtimestamp(now_ts + 86400, tz=timezone.utc)
                    history = mt5.history_deals_get(dt_from, dt_to)
                    if history is None:
                        raise RuntimeError("history_deals_get returned no snapshot")
                    deals = list(history)
                pos_sum_flt = round(sum(float(x.get("pnl") or 0.0) for x in pos_out), 2)
                mt5_open_flt = acc_flt if (pos_out or abs(acc_flt) > 1e-9) else pos_sum_flt
                if pos_out and abs(acc_flt) <= 1e-9 and abs(pos_sum_flt) > 1e-9:
                    mt5_open_flt = pos_sum_flt
                def _is_trade_deal(d_obj: Any) -> bool:
                    t_val = getattr(d_obj, "type", None)
                    return getattr(d_obj, "entry", None) is not None and t_val is not None and int(t_val) in (0, 1)

                # Balance-realized trading P&L: commissions are charged on the OPENING deal, so
                # counting exit deals only would overstate the account by every entry commission.
                mt5_closed_net = round(
                    sum(
                        float(getattr(d, "profit", 0.0) or 0.0)
                        + float(getattr(d, "commission", 0.0) or 0.0)
                        + float(getattr(d, "swap", 0.0) or 0.0)
                        + float(getattr(d, "fee", 0.0) or 0.0)
                        for d in deals
                        if _is_trade_deal(d)
                    ),
                    2,
                )
                tz_probe = _detect_broker_clock_offset_sec(
                    mt5, now_ts, sample_syms=tuple(str(p.get("symbol") or "") for p in pos_out[:3]),
                )
                broker_day_start = ((int(now_ts) + int(tz_probe)) // 86400) * 86400
                today_closed_net = round(
                    sum(
                        float(getattr(d, "profit", 0.0) or 0.0)
                        + float(getattr(d, "commission", 0.0) or 0.0)
                        + float(getattr(d, "swap", 0.0) or 0.0)
                        for d in deals
                        if int(getattr(d, "time", 0) or 0) >= broker_day_start
                        and getattr(d, "type", None) is not None
                        and int(getattr(d, "type", -1)) in (0, 1)
                        and getattr(d, "entry", None) is not None
                        and int(getattr(d, "entry", -1)) in (0, 1)
                    ),
                    2,
                )
                implied_day_start_bal = round(bal - today_closed_net, 2) if bal > 0.0 else 0.0
                # First funding operation on this login = start of this account's own trade history.
                # Ledger rows opened before it belong to a previous account and must not feed
                # this account's statistics or loss cooldowns.
                funding_ts = [
                    int(getattr(d, "time", 0) or 0) for d in deals
                    if getattr(d, "type", None) is not None and int(getattr(d, "type")) not in (0, 1)
                    and float(getattr(d, "profit", 0.0) or 0.0) > 0.0 and int(getattr(d, "time", 0) or 0) > 0
                ]
                account_epoch = (min(funding_ts) - int(tz_probe)) if funding_ts else 0
                if account_epoch > 0 and hasattr(self.store, "get_kv"):
                    prev_epoch = self.store.get_kv("live_account_epoch", {}) or {}
                    same_login = int(prev_epoch.get("login") or 0) == login
                    if same_login and abs(int(prev_epoch.get("ts") or 0) - account_epoch) <= 6 * 3600:
                        account_epoch = int(prev_epoch.get("ts") or 0)  # broker-clock probe jitter
                    else:
                        self.store.set_kv("live_account_epoch", {"login": login, "ts": account_epoch})
                status.update({
                    "floating_profit": mt5_open_flt,
                    "closed_pnl": mt5_closed_net,
                    "today_closed_net": today_closed_net,
                    "implied_day_start_bal": implied_day_start_bal,
                    "total_net_pnl": round(mt5_closed_net + mt5_open_flt, 2),
                    "open_count": len(pos_out),
                    "account_epoch_ts": account_epoch,
                    "book_risk_verified": book_risk_verified,
                })
                return status, eq, round(tot_risk, 2), mf, round(margin_lvl, 2), pos_out, ord_out, deals
            except Exception as exc:
                status.update(connected=False, account_match=False, trade_allowed=False,
                              gui_fallback=False, reason=f"MT5_SNAPSHOT_UNAVAILABLE:{exc}")
                return status, 0.0, 0.0, 0.0, 0.0, [], [], []

    def _log_throttled(self, key: str, sym: str, msg: str, payload: dict[str, Any], now_ts: int, *, event_type: str = "RISK_VETO") -> None:
        if self._warned_vetoes.get(key) == now_ts // 1800:
            return
        self._warned_vetoes[key] = now_ts // 1800
        self.store.append_log("WARN", "LIVE", event_type, msg, sym=sym, tf="30M", setup_type="30M_DUAL_Z2_SQZ", payload=payload, ts=now_ts)

    def _adopt_server_sls_to_logical(
        self,
        mt5: Any,
        pos_out: list[dict[str, Any]],
        now_ts: int,
    ) -> bool:
        """Migrate any MT5 broker S/L onto terminal-tracked Bid-SL (`sl=0.0` on broker).

        Covers pre-existing manual MT5 positions (`magic=0`) and any legacy engine positions
        with broker-side stops, preserving broker `tp` while eliminating spread-spike stopouts.
        """
        pos_trail = dict(self.store.get_kv("pos_trail", {}) or {})
        changed = False
        done_rcs = (int(getattr(mt5, "TRADE_RETCODE_DONE", 10009)), int(getattr(mt5, "TRADE_RETCODE_PLACED", 10008)))
        # Positions of a submission still awaiting reconciliation get their logical stop from the
        # stored intent/ledger; adopting the cushioned broker stop here would widen their risk.
        awaiting_reconcile = {
            str(intent.get("token") or "")
            for kv_key in ("z2_api_submit_intents", "z2_gui_submit_intents")
            for intent in (self.store.get_kv(kv_key, {}) or {}).values()
            if isinstance(intent, dict) and now_ts - int(intent.get("confirmed_at") or 0) <= self.signal_max_age_sec
        } - {""}
        for p_rec in pos_out:
            tk = int(p_rec.get("ticket") or 0)
            srv_sl = float(p_rec.get("sl") or 0.0)
            if tk <= 0 or srv_sl <= 0.0 or str(p_rec.get("comment") or "") in awaiting_reconcile:
                continue
            cur_tp = float(p_rec.get("tp") or 0.0)
            msym = str(p_rec.get("symbol") or "")
            sym = str(p_rec.get("sym") or _canonical_sym_from_mt5(msym)).upper()
            magic_v = int(p_rec.get("magic") or 0)
            rec = dict(pos_trail.get(str(tk)) or {})
            existing_logical = float(rec.get("logical_sl") or 0.0)
            existing_server = float(rec.get("server_sl") or 0.0)
            is_engine = (
                (magic_v == ENGINE_MAGIC)
                or (str(rec.get("exec_method") or "") == "GUI_F9")
                or str(p_rec.get("comment") or "").startswith(Z2_LIVE_COMMENT)
            )
            # Preserve existing manual MT5 S/L unless manual Bid-SL adoption is explicitly enabled.
            if (not is_engine) and (not self.adopt_manual_sls):
                continue
            # Engine-managed positions already carry their own cushioned catastrophic
            # server SL (placed at entry and kept in sync by the trailing pass): never
            # strip it back to 0.0 — only foreign/manual positions get adopted here.
            if is_engine and existing_logical > 0.0:
                continue

            info = mt5.symbol_info(msym)
            tick = mt5.symbol_info_tick(msym)
            if info is not None and int(getattr(info, "trade_mode", 0) or 0) != 4:
                continue
            digits = int(getattr(info, "digits", 2) or 2) if info is not None else 2
            point = float(getattr(info, "point", 10 ** (-digits)) or 10 ** (-digits)) if info is not None else 10 ** (-digits)
            tick_size = float(getattr(info, "trade_tick_size", 0.0) or 0.0) if info is not None else 0.0
            if not math.isfinite(tick_size) or tick_size < 0.0:
                continue
            sl_tol = max(tick_size, point, 10 ** (-digits))
            # Already-adopted manual position: once `server_sl` matches MT5, never
            # re-cushion it again (otherwise every poll compounds compute_spread_safe_server_sl).
            if existing_logical > 0.0 and existing_server > 0.0 and abs(srv_sl - existing_server) <= sl_tol:
                continue

            trailing_flag = bool(rec.get("trailing")) if "trailing" in rec else is_engine
            target_logical = srv_sl if (existing_logical <= 0.0 or (not trailing_flag)) else existing_logical
            target_logical = round(target_logical, digits)
            live_bid = float(getattr(tick, "bid", 0.0) or p_rec.get("live_bid") or 0.0) if tick is not None else float(p_rec.get("live_bid") or 0.0)
            live_ask = float(getattr(tick, "ask", 0.0) or p_rec.get("live_ask") or 0.0) if tick is not None else float(p_rec.get("live_ask") or 0.0)
            live_sp = max(0.0, live_ask - live_bid) if (live_bid > 0.0 and live_ask >= live_bid) else float(p_rec.get("spread") or 0.0)
            mid_px = 0.5 * (live_bid + live_ask) if (live_bid > 0.0 and live_ask > 0.0) else float(p_rec.get("entry") or 0.0)
            sp_bps_v = ((live_sp / mid_px) * 10000.0) if mid_px > 0.0 else float(p_rec.get("spread_bps") or 0.0)
            sp_ceil_v = self.spread_ceiling_bps(sym)
            live_tick_msc = (int(getattr(tick, "time_msc", 0) or 0) or (int(getattr(tick, "time", 0) or 0) * 1000)) if tick is not None else 0
            armed_msc = max(int(p_rec.get("opened_msc") or 0), int(rec.get("sl_armed_tick_msc") or 0), live_tick_msc)
            if armed_msc > 0:
                self._last_tick_msc[tk] = max(self._last_tick_msc.get(tk, 0), armed_msc)

            # Foreign/manual positions are adopted onto terminal Bid-SL management but
            # keep a cushioned catastrophic broker SL (never sl=0.0 naked): the shield
            # (min(0.65R, max(2.5x spread, 0.10R))) stays outside normal spread noise so
            # the terminal logical SL still governs day-to-day exits.
            entry_px_a = float(p_rec.get("entry") or 0.0)
            adopt_dist = abs(entry_px_a - target_logical) if entry_px_a > 0.0 else 0.0
            adopt_srv_sl = compute_spread_safe_server_sl(
                str(p_rec.get("side") or "long"), target_logical, live_sp, adopt_dist, digits, tick_size
            )
            res = mt5.order_send({
                "action": int(getattr(mt5, "TRADE_ACTION_SLTP", 6)),
                "position": tk,
                "symbol": msym,
                "sl": float(adopt_srv_sl),
                "tp": float(cur_tp),
            })
            rc = int(getattr(res, "retcode", -1) or -1) if res is not None else -1
            if rc not in done_rcs:
                self._log_throttled(
                    f"ADOPT_SL:{tk}",
                    sym,
                    f"BID_SL_ADOPT_ERR rc={rc} {msym} tk={tk} srv_sl={srv_sl}",
                    {"ticket": tk, "retcode": rc, "msym": msym, "srv_sl": srv_sl},
                    now_ts,
                    event_type="ADOPT_SL_ERR",
                )
                continue

            entry_px = float(p_rec.get("entry") or 0.0)
            sl_dist_v = max(abs(entry_px - target_logical), 1e-9)
            pos_trail[str(tk)] = {
                **rec,
                "orig_sl": float(rec.get("orig_sl") or target_logical),
                "orig_logical_sl": float(rec.get("orig_logical_sl") or target_logical),
                "logical_sl": target_logical,
                "server_sl": float(adopt_srv_sl),
                "sl_armed_tick_msc": armed_msc,
                "entry_spread": round(live_sp, 6),
                "entry_sp_bps": round(sp_bps_v, 2),
                "sp_ceil_bps": round(sp_ceil_v, 2),
                "proxy_scale": float(rec.get("proxy_scale") or 1.0),
                "trailing": trailing_flag,
                "max_r": float(rec.get("max_r") or 0.0),
                "best_px": float(rec.get("best_px") or entry_px),
                "closed_atr": float(rec.get("closed_atr") or sl_dist_v / 2.25),
                "last_trail_cts": int(rec.get("last_trail_cts") or now_ts),
                "phase": str(rec.get("phase") or ("INITIAL" if is_engine else "MANUAL")),
                "symbol": msym,
                "sym": sym,
            }
            changed = True
            self.store.append_log(
                "INFO", "LIVE", "BID_SL_ADOPT",
                f"ADOPT BID-SL {msym} tk={tk} (magic={magic_v}) mt5SL {srv_sl:.6g}->{adopt_srv_sl:.6g} · terminalSL={target_logical:.6g} tp={cur_tp:.6g}",
                sym=sym, tf="30M", setup_type="30M_DUAL_Z2_SQZ",
                payload={"ticket": tk, "magic": magic_v, "msym": msym, "logical_sl": target_logical, "old_server_sl": srv_sl, "tp": cur_tp, "trailing": trailing_flag},
                ts=now_ts,
            )

        if changed:
            self.store.set_kv("pos_trail", pos_trail)
        return changed

    def _evaluate_bid_touch(
        self,
        is_short: bool,
        bid: float,
        ask: float,
        logical_sl: float,
        norm_ceil: float,
        entry_sp: float,
    ) -> bool:
        if bid <= 0.0 or ask <= 0.0 or ask < bid:
            return False
        if is_short:
            return bid >= logical_sl
        mid = 0.5 * (bid + ask)
        cur_sp_bps = ((ask - bid) / mid * 10000.0) if mid > 0.0 else 99999.0
        return (bid <= logical_sl) and (cur_sp_bps <= norm_ceil or ask <= logical_sl + entry_sp)

    def monitor_logical_stops(self, now_ts: int | None = None, *, mt5: Any = None, pos_out: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """Continuously enforce spread-immune logical SL checks: close SHORT on Bid>=logical_sl, LONG on verified Bid<=logical_sl."""
        t_start = time.perf_counter()
        now_i = int(time.time() if now_ts is None else now_ts)
        with self._exec_lock:
            self._last_sl_monitor["last_check_ts"] = now_i
            exec_enabled = bool(self.store.get_execution_enabled())
            try:
                mt5_m = mt5 or self._ensure_mt5()
                ai = mt5_m.account_info()
                ti = mt5_m.terminal_info()
                if ai is None or int(getattr(ai, "login", 0) or 0) != ACCOUNT_LOGIN or str(getattr(ai, "currency", "") or "") != "USD":
                    self._last_sl_monitor["active"] = False
                    return []
                expert_attr = getattr(ai, "trade_expert", None)
                if ti is None or not bool(getattr(ti, "trade_allowed", False)) or (expert_attr is not None and not bool(expert_attr)):
                    self._last_sl_monitor["active"] = False
                    return []
            except Exception as exc:
                self._last_sl_monitor["active"] = False
                self._last_sl_monitor["last_error"] = str(exc)
                return []

            pos_trail = dict(self.store.get_kv("pos_trail", {}) or {})
            broker_positions = mt5_m.positions_get() if pos_out is None else ()
            if broker_positions is None:
                self._last_sl_monitor["active"] = False
                self._last_sl_monitor["last_error"] = "MT5 positions_get returned no snapshot"
                return []
            raw_positions = pos_out if pos_out is not None else [
                {
                    "ticket": int(p.ticket),
                    "symbol": str(p.symbol),
                    "side": "short" if int(p.type) == 1 else "long",
                    "volume": float(p.volume),
                    "entry": float(p.price_open),
                    "sl": float(getattr(p, "sl", 0.0) or 0.0),
                    "magic": int(getattr(p, "magic", 0) or 0),
                    "opened_msc": int(getattr(p, "time_msc", 0) or 0) or (int(getattr(p, "time", 0) or 0) * 1000),
                }
                for p in broker_positions
            ]
            # Keep protective Bid-SL exits active for open positions even when new-entry execution is toggled OFF.
            if not exec_enabled and not raw_positions and not pos_trail:
                self._last_sl_monitor["active"] = False
                return []

            self._last_sl_monitor["active"] = True
            self._last_sl_monitor["last_error"] = None

            tracked_cnt = 0
            closed: list[dict[str, Any]] = []
            done_rcs = (int(getattr(mt5_m, "TRADE_RETCODE_DONE", 10009)), int(getattr(mt5_m, "TRADE_RETCODE_PLACED", 10008)))
            for p_rec in raw_positions:
                tk = int(p_rec["ticket"])
                if now_i - int(self._closing_tickets.get(tk, 0)) < 15:
                    continue
                rec = pos_trail.get(str(tk)) or {}
                logical_sl = float(rec.get("logical_sl") or 0.0)
                srv_sl = float(p_rec.get("sl") or rec.get("server_sl") or 0.0)
                if logical_sl <= 0.0:
                    continue
                msym = str(p_rec["symbol"])
                sym = str(rec.get("sym") or _canonical_sym_from_mt5(msym)).upper()
                side = str(p_rec["side"]).lower()
                is_short = side == "short"
                if is_short and srv_sl > 0.0 and logical_sl >= srv_sl:
                    continue
                if (not is_short) and srv_sl > 0.0 and logical_sl <= srv_sl:
                    continue

                tracked_cnt += 1
                info = mt5_m.symbol_info(msym)
                tick = mt5_m.symbol_info_tick(msym)
                if info is None or tick is None:
                    continue
                digits = int(getattr(info, "digits", 2) or 2)
                point = float(getattr(info, "point", 10 ** (-digits)) or 10 ** (-digits))
                bid = float(getattr(tick, "bid", 0.0) or 0.0)
                ask = float(getattr(tick, "ask", 0.0) or 0.0)
                if bid <= 0.0 or ask <= 0.0:
                    continue

                sp_ceil_val = float(rec.get("sp_ceil_bps") or 0.0) or self.spread_ceiling_bps(sym)
                norm_ceil = max(sp_ceil_val * 1.25, float(rec.get("entry_sp_bps") or 0.0) * 1.5, 1.0)
                entry_sp = float(rec.get("entry_spread") or 0.0)

                hit = self._evaluate_bid_touch(is_short, bid, ask, logical_sl, norm_ceil, entry_sp)
                trigger_src = "LIVE_TICK"
                trigger_bid, trigger_ask = bid, ask

                live_msc = int(getattr(tick, "time_msc", 0) or 0) or (int(getattr(tick, "time", 0) or 0) * 1000)
                armed_msc = max(
                    int(p_rec.get("opened_msc") or 0),
                    int(rec.get("sl_armed_tick_msc") or 0),
                    int(self._last_tick_msc.get(tk, 0) or 0),
                )
                if (not hit) and armed_msc > 0 and hasattr(mt5_m, "copy_ticks_from"):
                    try:
                        since_sec = max(0, (armed_msc // 1000) - 1)
                        flags_t = int(getattr(mt5_m, "COPY_TICKS_ALL", 0) or getattr(mt5_m, "COPY_TICKS_INFO", 1))
                        raw_ticks = mt5_m.copy_ticks_from(msym, since_sec, 512, flags_t)
                    except Exception:
                        raw_ticks = None
                    if raw_ticks is not None:
                        max_seen = armed_msc
                        for t_row in raw_ticks:
                            try:
                                if isinstance(t_row, dict):
                                    t_msc = int(t_row.get("time_msc") or 0)
                                    t_bid = float(t_row.get("bid") or 0.0)
                                    t_ask = float(t_row.get("ask") or 0.0)
                                else:
                                    try:
                                        t_msc = int(t_row["time_msc"])
                                        t_bid = float(t_row["bid"])
                                        t_ask = float(t_row["ask"])
                                    except (TypeError, KeyError, IndexError, ValueError):
                                        t_msc = int(getattr(t_row, "time_msc", 0) or t_row[5])
                                        t_bid = float(getattr(t_row, "bid", 0.0) or t_row[1])
                                        t_ask = float(getattr(t_row, "ask", 0.0) or t_row[2])
                            except Exception:
                                continue
                            if t_msc <= armed_msc:
                                continue
                            if t_msc > max_seen:
                                max_seen = t_msc
                            if self._evaluate_bid_touch(is_short, t_bid, t_ask, logical_sl, norm_ceil, entry_sp):
                                hit = True
                                trigger_src = "INTRABAR_TICK"
                                trigger_bid, trigger_ask = t_bid, t_ask
                                break
                        self._last_tick_msc[tk] = max(self._last_tick_msc.get(tk, 0), max_seen)
                if live_msc > 0:
                    self._last_tick_msc[tk] = max(self._last_tick_msc.get(tk, 0), live_msc)

                if not hit:
                    continue

                close_otype = int(getattr(mt5_m, "ORDER_TYPE_BUY", 0) if is_short else getattr(mt5_m, "ORDER_TYPE_SELL", 1))
                close_px = ask if is_short else bid
                dev_pts = min(2500, max(50, int(round(4.0 * max(ask - bid, 0.0) / max(point, 1e-9)))))
                res = mt5_m.order_send({
                    "action": int(getattr(mt5_m, "TRADE_ACTION_DEAL", 1)),
                    "position": tk,
                    "symbol": msym,
                    "volume": float(p_rec["volume"]),
                    "type": close_otype,
                    "price": float(close_px),
                    "deviation": dev_pts,
                    "magic": ENGINE_MAGIC,
                    "comment": f"{Z2_LIVE_COMMENT}:logical_sl",
                    "type_time": int(getattr(mt5_m, "ORDER_TIME_GTC", 0)),
                    "type_filling": _pick_filling_mode(mt5_m, info),
                })
                rc = int(getattr(res, "retcode", -1) or -1) if res is not None else -1
                if rc in done_rcs:
                    self._closing_tickets[tk] = now_i
                    ev = {
                        "ticket": tk,
                        "symbol": msym,
                        "sym": sym,
                        "side": side,
                        "logical_sl": logical_sl,
                        "server_sl": srv_sl,
                        "bid": trigger_bid,
                        "ask": trigger_ask,
                        "live_bid": bid,
                        "live_ask": ask,
                        "spread_at_hit": round(max(0.0, ask - bid), digits),
                        "trigger_source": trigger_src,
                        "close_price": float(getattr(res, "price", 0.0) or close_px),
                    }
                    closed.append(ev)
                    self._last_sl_monitor["hits_closed"] = int(self._last_sl_monitor.get("hits_closed", 0)) + 1
                    self._last_sl_monitor["last_hit"] = dict(ev)
                    self.store.append_log(
                        "TRADE", "LIVE", "LOGICAL_SL_CLOSE",
                        f"LIVE BID SL HIT ({trigger_src}) {msym} {side.upper()} tk={tk} bid={trigger_bid:.6g} logical_sl={logical_sl:.6g} close~={ev['close_price']:.6g} (srv_sl={srv_sl:.6g})",
                        sym=ev["sym"], tf="30M", setup_type="30M_DUAL_Z2_SQZ", payload=ev, ts=now_i,
                    )
                else:
                    self._log_throttled(
                        f"LSL_ERR:{tk}", sym,
                        f"LOGICAL_SL_CLOSE_ERR rc={rc} {msym} tk={tk} bid={trigger_bid:.6g}",
                        {"ticket": tk, "retcode": rc, "bid": trigger_bid, "logical_sl": logical_sl},
                        now_i,
                        event_type="LOGICAL_SL_CLOSE_ERR",
                    )
            self._last_sl_monitor["checks_total"] = int(self._last_sl_monitor.get("checks_total", 0)) + 1
            self._last_sl_monitor["tracked_positions"] = tracked_cnt
            self._last_sl_monitor["last_check_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
            return closed

    def _manage_trailing_stops(
        self,
        mt5: Any,
        closed_bars_by_sym: dict[str, dict[str, Any]],
        pos_out: list[dict[str, Any]],
        now_ts: int,
    ) -> list[dict[str, Any]]:
        pos_trail = dict(self.store.get_kv("pos_trail", {}) or {})
        edits: list[dict[str, Any]] = []
        changed_trail = False

        for p_rec in pos_out:
            rec = dict(pos_trail.get(str(int(p_rec["ticket"]))) or {})
            is_eng = (
                bool(p_rec.get("is_engine"))
                or int(p_rec.get("magic", 0) or 0) == ENGINE_MAGIC
                or str(rec.get("exec_method") or "") == "GUI_F9"
            )
            if not is_eng:
                continue
            tk = int(p_rec["ticket"])
            if rec.get("trailing") is False:
                continue
            msym = str(p_rec["symbol"])
            sym = str(rec.get("sym") or _canonical_sym_from_mt5(msym)).upper()
            side = str(p_rec["side"]).lower()
            is_short = side == "short"
            entry = float(p_rec["entry"])
            cur_sl = float(p_rec.get("sl") or 0.0)
            cur_tp = float(p_rec.get("tp") or 0.0)
            has_logical = float(rec.get("logical_sl") or 0.0) > 0.0
            cur_logical_sl = float(rec.get("logical_sl") or cur_sl)
            if cur_logical_sl <= 0.0:
                continue

            info = mt5.symbol_info(msym)
            tick = mt5.symbol_info_tick(msym)
            if info is None or tick is None:
                continue
            digits = int(getattr(info, "digits", 2) or 2)
            point = float(getattr(info, "point", 10 ** (-digits)) or 10 ** (-digits))
            bid_px = float(tick.bid)
            ask_px = float(tick.ask)
            cur_px = ask_px if is_short else bid_px
            if cur_px <= 0.0:
                continue

            orig_logical_sl = float(rec.get("orig_logical_sl") or rec.get("orig_sl") or cur_logical_sl)
            prev_max_r = float(rec.get("max_r") or 0.0)
            best_px = float(rec.get("best_px") or entry)
            p_scale = float(rec.get("proxy_scale") or 1.0)
            if not (0.01 <= p_scale <= 100.0):
                p_scale = 1.0
            closed_atr = float(rec.get("closed_atr") or abs(entry - orig_logical_sl) / 2.25)
            last_cts = int(rec.get("last_trail_cts") or 0)

            bar = closed_bars_by_sym.get(sym)
            if bar is None:
                continue
            cts = int(bar.get("bar_close_ts") or 0)
            if float(bar.get("atr") or 0.0) > 0.0:
                closed_atr = float(bar["atr"]) * p_scale
            stops_lvl = float(getattr(info, "trade_stops_level", 0) or 0) * point
            live_sp = max(0.0, ask_px - bid_px)
            tick_size = float(getattr(info, "trade_tick_size", 0.0) or 0.0)
            if not math.isfinite(tick_size) or tick_size < 0.0:
                continue
            srv_expected_cur = (
                compute_spread_safe_server_sl(side, cur_logical_sl, live_sp, abs(entry - orig_logical_sl), digits, tick_size)
                if (has_logical and cur_sl > 0.0) else cur_logical_sl
            )
            srv_sync_needed = (
                ((cur_sl > srv_expected_cur + 0.5 * point) if is_short else (cur_sl < srv_expected_cur - 0.5 * point))
                and ((srv_expected_cur > cur_px + stops_lvl) if is_short else (srv_expected_cur < cur_px - stops_lvl))
            ) if (cur_sl > 0.0 and cts > 0 and cts <= last_cts) else False
            if cts > 0 and cts <= last_cts and (not srv_sync_needed):
                continue
            if cts > last_cts or cts <= 0:
                if cts > 0:
                    last_cts = cts
                    fav_px = float(bar["low"] if is_short else bar["high"]) * p_scale
                    if abs(p_scale - 1.0) > 0.25 and hasattr(mt5, "copy_rates_from_pos"):
                        try:
                            m_bars = mt5.copy_rates_from_pos(msym, int(getattr(mt5, "TIMEFRAME_M30", 30)), 0, 4)
                        except Exception:
                            m_bars = None
                        if m_bars is not None and len(m_bars) >= 2:
                            m_prev = m_bars[-2]
                            fav_px = float(m_prev["low"] if is_short else m_prev["high"])
                else:
                    fav_px = cur_px

                new_logical_raw, max_r, new_best, phase = compute_z2_runner_trail_sl(
                    side, entry, orig_logical_sl, cur_logical_sl, best_px, closed_atr, fav_px, max_r_seen=prev_max_r,
                    **self._trail_kwargs,
                )
                new_logical_sl = (
                    cur_logical_sl
                    if abs(new_logical_raw - cur_logical_sl) <= 1e-12
                    else _grid_price(new_logical_raw, digits, tick_size, ROUND_FLOOR if is_short else ROUND_CEILING)
                )
            else:
                new_logical_sl, max_r, new_best, phase = cur_logical_sl, prev_max_r, best_px, str(rec.get("phase") or "TRAIL")
            logical_tightened = (
                (new_logical_sl < cur_logical_sl - 0.5 * point) if is_short else (new_logical_sl > cur_logical_sl + 0.5 * point)
            )
            live_tick_msc = int(getattr(tick, "time_msc", 0) or 0) or (int(getattr(tick, "time", 0) or 0) * 1000)
            sl_armed_msc = live_tick_msc if (logical_tightened and live_tick_msc > 0) else int(rec.get("sl_armed_tick_msc") or 0)
            if logical_tightened and live_tick_msc > 0:
                self._last_tick_msc[tk] = max(self._last_tick_msc.get(tk, 0), live_tick_msc)

            pos_trail[str(tk)] = {
                **rec,
                "orig_sl": float(rec.get("orig_sl") or cur_logical_sl),
                "orig_logical_sl": orig_logical_sl,
                "logical_sl": new_logical_sl,
                "server_sl": 0.0 if cur_sl <= 0.0 else float(cur_sl),
                "sl_armed_tick_msc": sl_armed_msc,
                "trailing": True,
                "max_r": round(max_r, 4),
                "best_px": round(new_best, digits),
                "closed_atr": closed_atr,
                "last_trail_cts": last_cts,
                "phase": phase,
                "symbol": msym,
                "sym": sym,
            }
            changed_trail = True

            if cur_sl <= 0.0:
                # Never leave a live engine position without a broker-side catastrophic SL:
                # restore the cushioned server stop whenever MT5 reports sl=0 (broker
                # cleared it, restart orphan, or a legacy pure-Bid-SL position).
                srv_restore = compute_spread_safe_server_sl(
                    side, new_logical_sl, live_sp, abs(entry - orig_logical_sl), digits, tick_size
                )
                restore_valid = (srv_restore > cur_px + stops_lvl) if is_short else (srv_restore < cur_px - stops_lvl)
                if restore_valid:
                    res_restore = mt5.order_send({
                        "action": int(getattr(mt5, "TRADE_ACTION_SLTP", 6)),
                        "position": tk,
                        "symbol": msym,
                        "sl": float(srv_restore),
                        "tp": float(cur_tp),
                    })
                    rc_restore = int(getattr(res_restore, "retcode", -1) or -1) if res_restore is not None else -1
                    if rc_restore in (int(getattr(mt5, "TRADE_RETCODE_DONE", 10009)), int(getattr(mt5, "TRADE_RETCODE_PLACED", 10008))):
                        pos_trail[str(tk)]["server_sl"] = float(srv_restore)
                        self._log_throttled(
                            f"SLRESTORE:{tk}:{last_cts}", sym,
                            f"CATASTROPHIC_SL_RESTORE {msym} ticket={tk} srvSL={srv_restore:.6g} (logical={new_logical_sl:.6g})",
                            {"ticket": tk, "server_sl": float(srv_restore), "logical_sl": float(new_logical_sl)},
                            now_ts,
                            event_type="SL_RESTORE",
                        )
                if not logical_tightened:
                    continue
                edit_obj = {
                    "ticket": tk,
                    "symbol": msym,
                    "sym": sym,
                    "old_sl": cur_logical_sl,
                    "new_sl": 0.0,
                    "logical_sl": new_logical_sl,
                    "max_r": round(max_r, 2),
                    "phase": phase,
                }
                edits.append(edit_obj)
                self.store.append_log(
                    "INFO", "LIVE", "TRAIL",
                    f"TRAIL BID-SL {msym} ticket={tk} {cur_logical_sl}->{new_logical_sl} (mt5SL=0 · {max_r:+.2f}R {phase})",
                    sym=sym, tf="30M", setup_type="30M_DUAL_Z2_SQZ", payload=edit_obj, ts=now_ts,
                )
                with self.store._lock:
                    self.store._conn.execute(
                        "UPDATE trades SET trail_sl=?, trail_phase=?, max_r=?, best_px=? WHERE mode='LIVE' AND (ticket=? OR position_id=?)",
                        (new_logical_sl, phase, round(max_r, 4), round(new_best, digits), tk, tk),
                    )
                    self.store._conn.commit()
                continue

            if has_logical:
                srv_sl_raw = compute_spread_safe_server_sl(side, new_logical_sl, live_sp, abs(entry - orig_logical_sl), digits, tick_size)
                new_sl = min(cur_sl, srv_sl_raw) if is_short else max(cur_sl, srv_sl_raw)
            else:
                new_sl = _grid_price(new_logical_sl, digits, tick_size, ROUND_CEILING if is_short else ROUND_FLOOR)
            valid_side = (new_sl > cur_px + stops_lvl) if is_short else (new_sl < cur_px - stops_lvl)
            tightens = (new_sl < cur_sl - 0.5 * point) if is_short else (new_sl > cur_sl + 0.5 * point)

            if not (tightens and valid_side):
                if logical_tightened:
                    with self.store._lock:
                        self.store._conn.execute(
                            "UPDATE trades SET trail_sl=?, trail_phase=?, max_r=?, best_px=? WHERE mode='LIVE' AND (ticket=? OR position_id=?)",
                            (new_logical_sl, phase, round(max_r, 4), round(new_best, digits), tk, tk),
                        )
                        self.store._conn.commit()
                continue

            res = mt5.order_send({
                "action": mt5.TRADE_ACTION_SLTP,
                "position": tk,
                "symbol": msym,
                "sl": float(new_sl),
                "tp": float(cur_tp),
            })
            rc = int(getattr(res, "retcode", -1) or -1) if res is not None else -1
            done_rcs = (int(getattr(mt5, "TRADE_RETCODE_DONE", 10009)), int(getattr(mt5, "TRADE_RETCODE_PLACED", 10008)))
            if rc in done_rcs:
                pos_trail[str(tk)]["server_sl"] = new_sl
                changed_trail = True
                edit_obj = {
                    "ticket": tk,
                    "symbol": msym,
                    "sym": sym,
                    "old_sl": cur_sl,
                    "new_sl": new_sl,
                    "logical_sl": new_logical_sl,
                    "max_r": round(max_r, 2),
                    "phase": phase,
                }
                edits.append(edit_obj)
                self.store.append_log(
                    "INFO", "LIVE", "TRAIL",
                    f"TRAIL SL {msym} ticket={tk} {cur_sl}->{new_sl} (logical={new_logical_sl} · {max_r:+.2f}R {phase})",
                    sym=sym, tf="30M", setup_type="30M_DUAL_Z2_SQZ", payload=edit_obj, ts=now_ts,
                )
                with self.store._lock:
                    self.store._conn.execute(
                        "UPDATE trades SET trail_sl=?, trail_phase=?, max_r=?, best_px=? WHERE mode='LIVE' AND (ticket=? OR position_id=?)",
                        (new_logical_sl, phase, round(max_r, 4), round(new_best, digits), tk, tk),
                    )
                    self.store._conn.commit()
            else:
                self._log_throttled(f"TRAIL_ERR:{tk}:{last_cts}", sym, f"TRAIL_SL_ERR rc={rc} {msym} ticket={tk}", {"ticket": tk, "retcode": rc}, now_ts)

        if changed_trail:
            self.store.set_kv("pos_trail", pos_trail)
        return edits

    def _track_gui_position_states(
        self,
        mt5: Any,
        closed_bars_by_sym: dict[str, dict[str, Any]],
        pos_out: list[dict[str, Any]],
        now_ts: int,
    ) -> list[dict[str, Any]]:
        """Update MFE, phase, and advisory alerts in GUI_F9_MODE where API SLTP/DEAL is disabled."""
        pos_trail = dict(self.store.get_kv("pos_trail", {}) or {})
        advisories: list[dict[str, Any]] = []
        changed = False
        for p_rec in pos_out:
            tk = int(p_rec["ticket"])
            rec = dict(pos_trail.get(str(tk)) or {})
            is_eng = (
                bool(p_rec.get("is_engine"))
                or int(p_rec.get("magic", 0) or 0) == ENGINE_MAGIC
                or str(rec.get("exec_method") or "") == "GUI_F9"
            )
            if not is_eng or rec.get("trailing") is False:
                continue
            msym = str(p_rec["symbol"])
            sym = str(rec.get("sym") or _canonical_sym_from_mt5(msym)).upper()
            side = str(p_rec["side"]).lower()
            is_short = side == "short"
            entry = float(p_rec["entry"])
            cur_sl = float(p_rec.get("sl") or 0.0)
            cur_logical_sl = float(rec.get("logical_sl") or cur_sl)
            if cur_logical_sl <= 0.0:
                continue
            info = mt5.symbol_info(msym)
            tick = mt5.symbol_info_tick(msym)
            if info is None or tick is None:
                continue
            digits = int(getattr(info, "digits", 2) or 2)
            bid = float(getattr(tick, "bid", 0.0) or 0.0)
            ask = float(getattr(tick, "ask", 0.0) or 0.0)
            if bid <= 0.0 or ask <= 0.0:
                continue
            orig_logical_sl = float(rec.get("orig_logical_sl") or rec.get("orig_sl") or cur_logical_sl)
            prev_max_r = float(rec.get("max_r") or 0.0)
            best_px = float(rec.get("best_px") or entry)
            p_scale = float(rec.get("proxy_scale") or 1.0)
            if not (0.01 <= p_scale <= 100.0):
                p_scale = 1.0
            closed_atr = float(rec.get("closed_atr") or abs(entry - orig_logical_sl) / 2.25)
            last_cts = int(rec.get("last_trail_cts") or 0)

            # Executable close price: a short covers at Ask; a long liquidates at Bid.
            fav_live = ask if is_short else bid
            live_sp = max(0.0, ask - bid)
            bar = closed_bars_by_sym.get(sym)
            cts = int(bar.get("bar_close_ts") or 0) if bar else 0
            if bar and float(bar.get("atr") or 0.0) > 0.0:
                closed_atr = float(bar["atr"]) * p_scale
            if bar and cts > last_cts:
                last_cts = cts
                bar_fav = (float(bar["low"]) * p_scale + live_sp) if is_short else (float(bar["high"]) * p_scale)
                fav_px = (min if is_short else max)(fav_live, bar_fav)
            else:
                fav_px = fav_live

            new_logical_raw, max_r, new_best, phase = compute_z2_runner_trail_sl(
                side, entry, orig_logical_sl, cur_logical_sl, best_px, closed_atr, fav_px, max_r_seen=prev_max_r,
                    **self._trail_kwargs,
            )
            gui_tick = float(getattr(info, "trade_tick_size", 0.0) or 0.0)
            new_logical_sl = (
                cur_logical_sl
                if abs(new_logical_raw - cur_logical_sl) <= 1e-12
                else _grid_price(
                    new_logical_raw, digits, gui_tick if math.isfinite(gui_tick) else 0.0,
                    ROUND_FLOOR if is_short else ROUND_CEILING,
                )
            )
            if (
                abs(new_logical_sl - cur_logical_sl) > 1e-12
                or max_r > prev_max_r + 1e-4
                or str(rec.get("phase") or "") != phase
                or last_cts > int(rec.get("last_trail_cts") or 0)
            ):
                pos_trail[str(tk)] = {
                    **rec,
                    "orig_sl": float(rec.get("orig_sl") or cur_logical_sl),
                    "orig_logical_sl": orig_logical_sl,
                    "logical_sl": new_logical_sl,
                    "server_sl": cur_sl,
                    "trailing": True,
                    "max_r": round(max_r, 4),
                    "best_px": round(new_best, digits),
                    "closed_atr": closed_atr,
                    "last_trail_cts": last_cts,
                    "phase": phase,
                    "symbol": msym,
                    "sym": sym,
                }
                changed = True
                with self.store._lock:
                    self.store._conn.execute(
                        "UPDATE trades SET trail_sl=?, trail_phase=?, max_r=?, best_px=? WHERE mode='LIVE' AND (ticket=? OR position_id=?)",
                        (new_logical_sl, phase, round(max_r, 4), round(new_best, digits), tk, tk),
                    )
                    self.store._conn.commit()
                if str(rec.get("phase") or "INITIAL") != phase:
                    adv = {
                        "ticket": tk, "symbol": msym, "sym": sym,
                        "logical_sl": new_logical_sl, "max_r": round(max_r, 2),
                        "phase": phase, "advisory_only": True,
                    }
                    advisories.append(adv)
                    self._log_throttled(
                        f"GUI_ADV:{tk}:{phase}", sym,
                        f"GUI_TRAIL_ADVISORY {msym} tk={tk} reached {max_r:+.2f}R ({phase}) -> move SL to {new_logical_sl:.6g}",
                        adv, now_ts, event_type="GUI_TRAIL_ADVISORY",
                    )

            sp_ceil_val = float(rec.get("sp_ceil_bps") or 0.0) or self.spread_ceiling_bps(sym)
            norm_ceil = max(sp_ceil_val * 1.25, float(rec.get("entry_sp_bps") or 0.0) * 1.5, 1.0)
            if self._evaluate_bid_touch(is_short, bid, ask, new_logical_sl, norm_ceil, float(rec.get("entry_spread") or 0.0)):
                self._log_throttled(
                    f"GUI_BIDSL:{tk}", sym,
                    f"GUI_BID_SL_ALERT {msym} tk={tk} bid={bid:.6g} touched logical_sl={new_logical_sl:.6g} (srv_sl={cur_sl:.6g})",
                    {"ticket": tk, "symbol": msym, "bid": bid, "logical_sl": new_logical_sl, "server_sl": cur_sl},
                    now_ts, event_type="GUI_BID_SL_ALERT",
                )
        if changed:
            self.store.set_kv("pos_trail", pos_trail)
        return advisories

    def _m30_log_returns(self, mt5: Any, msym: str, now_ts: int) -> dict[int, float]:
        """Closed-bar 30m log returns of a broker symbol keyed by bar time (cached per bar)."""
        key = (msym, int(now_ts) // 1800)
        cached = self._ret_cache.get(key)
        if cached is not None:
            return cached
        out: dict[int, float] = {}
        if hasattr(mt5, "copy_rates_from_pos"):
            try:
                rates = mt5.copy_rates_from_pos(msym, int(getattr(mt5, "TIMEFRAME_M30", 30)), 1, 241)
            except Exception:
                rates = None
            prev_t, prev_c = 0, 0.0
            for row in (rates if rates is not None else ()):
                bar_t, bar_c = int(row["time"]), float(row["close"])
                if prev_c > 0.0 and bar_c > 0.0 and bar_t - prev_t == 1800:
                    out[bar_t] = math.log(bar_c / prev_c)
                prev_t, prev_c = bar_t, bar_c
        if len(self._ret_cache) > 256:
            self._ret_cache.clear()
        self._ret_cache[key] = out
        return out

    def _signed_return_corr(self, mt5: Any, msym_a: str, side_a: str, msym_b: str, side_b: str, now_ts: int) -> float | None:
        """Return correlation of two legs as held: +1 means they win and lose together."""
        ret_a, ret_b = self._m30_log_returns(mt5, msym_a, now_ts), self._m30_log_returns(mt5, msym_b, now_ts)
        common = sorted(set(ret_a) & set(ret_b))
        if len(common) < 60:
            return None
        xs, ys = [ret_a[t] for t in common], [ret_b[t] for t in common]
        mean_x, mean_y = sum(xs) / len(xs), sum(ys) / len(ys)
        var_x = sum((x - mean_x) ** 2 for x in xs)
        var_y = sum((y - mean_y) ** 2 for y in ys)
        if var_x <= 0.0 or var_y <= 0.0:
            return None
        rho = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / math.sqrt(var_x * var_y)
        return rho if side_a == side_b else -rho

    def _broker_confirm_bar_close(self, mt5: Any, msym: str, confirm_bar_at: int, broker_tz_off: int, now_ts: int) -> float:
        """Close of the broker's own 30m bar matching the signal's confirm bar, or 0.0 if unknown."""
        if not hasattr(mt5, "copy_rates_from_pos"):
            return 0.0
        try:
            m_rates = mt5.copy_rates_from_pos(msym, int(getattr(mt5, "TIMEFRAME_M30", 30)), 0, 8)
        except Exception:
            m_rates = None
        if m_rates is None or len(m_rates) < 2:
            return 0.0
        target_bar_ts = int(confirm_bar_at) + int(broker_tz_off)
        last_r_t = int(m_rates[-1]["time"])
        closed_rates = list(m_rates) if last_r_t + 1800 <= now_ts + broker_tz_off else list(m_rates[:-1])
        m_match = next((float(r["close"]) for r in closed_rates if int(r["time"]) == target_bar_ts), None)
        # Allow 1-bar quiet-tick lag on continuous CFDs (last_r_t == target_bar_ts - 1800),
        # while keeping >1-bar stale feeds or DST jumps (>= target_bar_ts + 1800) rejected.
        if m_match is None and closed_rates and 0 < (target_bar_ts - last_r_t) <= 1800:
            m_match = float(closed_rates[-1]["close"])
        return float(m_match) if (m_match and m_match > 0.0 and math.isfinite(m_match)) else 0.0

    def _book_reconciled_submission(self, t_key: str, intent: dict[str, Any], hit: dict[str, Any], now_ts: int) -> None:
        """Write the ledger row for a request whose result was lost but which the broker holds."""
        is_pos = hit.get("kind") == "position"
        ticket = int(hit.get("ticket") or 0)
        lots_i = float(intent.get("lots") or 0.0)
        lots_b = float(hit.get("volume") or lots_i)
        risk = float(intent.get("risk_usd") or 0.0) * ((lots_b / lots_i) if lots_i > 0.0 else 1.0)
        self.store.record_trade_entry(
            trade_key=t_key, mode="LIVE", sym=str(intent.get("sym") or ""),
            mt5_symbol=str(hit.get("symbol") or intent.get("msym") or ""),
            tf="30M", setup_type=Z2_LIVE_SETUP, side=str(intent.get("side") or ""), lots=lots_b,
            entry_price=float(hit.get("entry") or intent.get("entry") or 0.0), sl_price=float(intent["logical_sl"]),
            tp_price=float(intent.get("tp") or 0.0), risk_usd=risk, expected_r=float(intent.get("tp_r") or 0.0),
            opened_ts=now_ts, ticket=ticket, position_id=ticket if is_pos else None,
            order_type="MARKET" if is_pos else "LIMIT", trail_rule=f"Z2_RUNNER_{intent.get('setup_tag') or 'Z2'}",
            closed_atr=float(intent.get("closed_atr") or 0.0), opened_bar_cts=int(intent.get("confirmed_at") or 0),
            confirm_bar_at=int(intent.get("confirm_bar_at") or 0),
            notes=f"reconciled after unconfirmed submission ps={float(intent.get('proxy_scale') or 1.0):.6f}",
        )
        self.store.append_log(
            "WARN", "LIVE", "SUBMISSION_RECONCILED",
            f"RECONCILED {intent.get('sym')} {str(intent.get('side') or '').upper()} ticket={ticket} ({hit.get('kind')}) via token {intent.get('token')}",
            sym=str(intent.get("sym") or ""), tf="30M", setup_type=Z2_LIVE_SETUP,
            payload={"trade_key": t_key, "ticket": ticket, "kind": hit.get("kind")}, ts=now_ts,
        )

    def _seed_trails_from_ledger(self, pos_out: list[dict[str, Any]], now_ts: int) -> bool:
        """Restore the logical stop of engine positions that have a ledger row but no trail state.

        A filled pending order (or a restart that lost `pos_trail`) leaves the position with only
        its cushioned broker stop.  Adopting that stop as the logical level would silently widen
        the trade's risk, so the ledger's stop is reinstated instead.
        """
        pos_trail = dict(self.store.get_kv("pos_trail", {}) or {})
        seeded = False
        for p_rec in pos_out:
            tk = int(p_rec.get("ticket") or 0)
            if tk <= 0 or str(tk) in pos_trail or not p_rec.get("is_engine"):
                continue
            ident = int(p_rec.get("identifier") or 0) or tk
            with self.store._lock:
                row = self.store._conn.execute(
                    """
                    SELECT * FROM trades WHERE mode='LIVE' AND status IN ('PENDING', 'OPEN')
                      AND (ticket IN (?, ?) OR position_id IN (?, ?)) ORDER BY id DESC LIMIT 1
                    """,
                    (tk, ident, tk, ident),
                ).fetchone()
            if row is None or str(row["side"]).lower() != str(p_rec.get("side") or "").lower():
                continue
            is_short = str(p_rec.get("side")).lower() == "short"
            orig = float(row["orig_sl_price"] or row["sl_price"] or 0.0)
            trailed = float(row["trail_sl"] or 0.0)
            # `trail_sl` mirrors the broker stop while no trail state exists, so only a value
            # tighter than the original stop is a genuine trailed level.
            logical = trailed if (trailed > 0.0 and ((trailed < orig) if is_short else (trailed > orig))) else orig
            entry = float(p_rec.get("entry") or 0.0)
            srv_sl = float(p_rec.get("sl") or 0.0)
            if logical <= 0.0 or orig <= 0.0 or entry <= 0.0:
                continue
            if srv_sl > 0.0 and ((logical > srv_sl) if is_short else (logical < srv_sl)):
                continue  # Ledger stop beyond the broker stop: inconsistent, leave for manual review.
            note = str(row["notes"] or "")
            scale = 0.0
            if "ps=" in note:
                try:
                    scale = float(note.rsplit("ps=", 1)[1].split()[0])
                except (ValueError, IndexError):
                    scale = 0.0
            sym = str(row["sym"]).upper()
            scale_known = 0.01 <= scale <= 100.0
            needs_scale = sym in _SCALED_MT5_PROXY_SYMS or sym.startswith("1000")
            pos_trail[str(tk)] = {
                "orig_sl": orig, "orig_logical_sl": orig, "logical_sl": logical, "server_sl": srv_sl,
                "sl_armed_tick_msc": int(p_rec.get("opened_msc") or 0),
                "entry_spread": float(p_rec.get("spread") or 0.0),
                "entry_sp_bps": float(p_rec.get("spread_bps") or 0.0),
                "sp_ceil_bps": round(self.spread_ceiling_bps(sym), 2),
                "proxy_scale": round(scale, 6) if scale_known else 1.0,
                # Without a recorded venue scale, feed bars cannot be mapped onto broker prices:
                # keep the stop static rather than trail on a mis-scaled excursion.
                "trailing": bool(scale_known or not needs_scale),
                "max_r": float(row["max_r"] or 0.0), "best_px": float(row["best_px"] or entry),
                "closed_atr": float(row["closed_atr"] or abs(entry - orig) / 2.25),
                "last_trail_cts": int(row["last_tf_cts"] or now_ts), "phase": "INITIAL",
                "exec_method": "MT5_API" if int(p_rec.get("magic") or 0) == ENGINE_MAGIC else "GUI_F9",
                "symbol": str(p_rec.get("symbol") or ""), "sym": sym,
            }
            seeded = True
            self.store.append_log(
                "INFO", "LIVE", "TRAIL_SEED",
                f"SEED BID-SL {p_rec.get('symbol')} tk={tk} logical={logical:.6g} (ledger) srvSL={srv_sl:.6g}",
                sym=sym, tf="30M", setup_type=Z2_LIVE_SETUP,
                payload={"ticket": tk, "logical_sl": logical, "server_sl": srv_sl, "trade_id": int(row["id"])}, ts=now_ts,
            )
        if seeded:
            self.store.set_kv("pos_trail", pos_trail)
        return seeded

    def _cancel_invalid_pending_orders(
        self,
        mt5: Any,
        signals: list[dict[str, Any]],
        ord_out: list[dict[str, Any]],
        now_ts: int,
        *,
        exec_enabled: bool,
        dd_halted: bool,
        can_cancel: bool = True,
    ) -> list[dict[str, Any]]:
        """Remove engine pending orders whose backing signal no longer authorizes an entry.

        Broker-side expiry is only a backstop: it cannot see a flipped narrative, a lost 4H trend
        gate, a tripped breaker or the kill switch.  The tracker drops such signals from the live
        set, so a resting order without a live RUNNING signal inside its window is cancelled.
        """
        engine_orders = [o for o in ord_out if _is_engine_order(o) and int(o.get("ticket") or 0) > 0]
        if not engine_orders:
            return []
        live_keys: set[str] = set()
        for sig in signals:
            if str(sig.get("tradeStatus") or "RUNNING").upper() != "RUNNING":
                continue
            conf_at = int(sig.get("confirmedAt") or (int(sig.get("confirmBarAt") or 0) + 1800))
            key = signal_trade_key(sig)
            if key and 0 <= now_ts - conf_at <= self.signal_max_age_sec:
                live_keys.add(key)
        quarantined = {
            str(intent.get("token") or "")
            for kv_key in ("z2_api_submit_intents", "z2_gui_submit_intents")
            for intent in (self.store.get_kv(kv_key, {}) or {}).values()
            if isinstance(intent, dict) and now_ts - int(intent.get("confirmed_at") or 0) <= self.signal_max_age_sec
        }
        done_rcs = (int(getattr(mt5, "TRADE_RETCODE_DONE", 10009)), int(getattr(mt5, "TRADE_RETCODE_PLACED", 10008)))
        cancelled: list[dict[str, Any]] = []
        for order in engine_orders:
            ticket = int(order["ticket"])
            msym = str(order.get("symbol") or "")
            with self.store._lock:
                row = self.store._conn.execute(
                    "SELECT id, trade_key, sym, last_tf_cts FROM trades WHERE mode='LIVE' AND ticket=? ORDER BY id DESC LIMIT 1",
                    (ticket,),
                ).fetchone()
            if row is None:
                if str(order.get("comment") or "") in quarantined:
                    continue
                reason = "ORPHAN_NO_LEDGER"
            elif not exec_enabled:
                reason = "EXECUTION_DISABLED"
            elif dd_halted:
                reason = "DAILY_DD_HALT"
            elif now_ts >= int(row["last_tf_cts"] or 0) + self.signal_max_age_sec:
                reason = "SIGNAL_WINDOW_EXPIRED"
            elif str(row["trade_key"]) not in live_keys:
                reason = "SIGNAL_INVALIDATED"
            else:
                continue
            sym = str(row["sym"]) if row is not None else _canonical_sym_from_mt5(msym)
            if not can_cancel:
                self._log_throttled(
                    f"PCANCEL_NA:{ticket}", sym,
                    f"PENDING_CANCEL_UNAVAILABLE {msym} ticket={ticket} reason={reason}: API trading disabled, cancel manually",
                    {"ticket": ticket, "reason": reason}, now_ts, event_type="PENDING_CANCEL_UNAVAILABLE",
                )
                continue
            res = mt5.order_send({"action": int(getattr(mt5, "TRADE_ACTION_REMOVE", 8)), "order": ticket})
            rc = int(getattr(res, "retcode", -1) or -1) if res is not None else -1
            if rc not in done_rcs:
                self._log_throttled(
                    f"PCANCEL_ERR:{ticket}", sym, f"PENDING_CANCEL_ERR rc={rc} {msym} ticket={ticket} reason={reason}",
                    {"ticket": ticket, "retcode": rc, "reason": reason}, now_ts, event_type="PENDING_CANCEL_ERR",
                )
                continue
            if row is not None:
                with self.store._lock:
                    self.store._conn.execute(
                        """
                        UPDATE trades SET status='CANCELLED', closed_ts=?, unrealized_pnl_usd=0.0,
                            trail_phase='CANCELLED', exit_reason=? WHERE id=? AND status='PENDING'
                        """,
                        (now_ts, f"PENDING_{reason}", int(row["id"])),
                    )
                    self.store._bump_ledger_revision_locked(now_ts)
                    self.store._conn.commit()
            event = {"ticket": ticket, "symbol": msym, "sym": sym, "reason": reason}
            cancelled.append(event)
            self.store.append_log(
                "TRADE", "LIVE", "PENDING_CANCEL", f"LIVE PENDING CANCELLED {msym} ticket={ticket} reason={reason}",
                sym=sym, tf="30M", setup_type=Z2_LIVE_SETUP, payload=event, ts=now_ts,
            )
        return cancelled

    def _execute_fresh_signals(
        self,
        mt5: Any,
        signals: list[dict[str, Any]],
        pos_out: list[dict[str, Any]],
        book_risk: float,
        margin_free: float,
        now_ts: int,
        *,
        use_gui: bool = False,
        ord_out: list[dict[str, Any]] | None = None,
        equity_usd: float = 0.0,
        deals: list[Any] | None = None,
        daily_drop_usd: float = 0.0,
        dd_pct: float = 0.0,
    ) -> tuple[list[dict[str, Any]], float]:
        actions: list[dict[str, Any]] = []
        # Worst-case daily budget: equity already carries floating P&L, so what each open leg can
        # still lose is its loss-at-stop plus its floating P&L (a pending order risks its full stop).
        open_remaining_risk = round(
            sum(max(0.0, float(p.get("risk_usd") or 0.0) + float(p.get("pnl") or 0.0)) for p in pos_out)
            + sum(float(o.get("risk_usd") or 0.0) for o in (ord_out or [])),
            2,
        )
        placed_risk = 0.0
        placed_legs: list[dict[str, Any]] = []
        committed = float(book_risk)
        avail_margin = float(margin_free)
        pos_trail = dict(self.store.get_kv("pos_trail", {}) or {})
        trail_dirty = False

        dedup_book = (
            list(pos_out) + list(ord_out or [])
            if self.dedup_manual_legs
            else [p for p in pos_out if p.get("is_engine")] + list(ord_out or [])
        )
        open_all_legs = {
            (str(p.get("symbol") or ""), str(p.get("side") or "").lower())
            for p in dedup_book
        }
        open_canon_legs = {
            (str(p.get("sym") or _canonical_sym_from_mt5(str(p.get("symbol") or ""))).upper(), str(p.get("side") or "").lower())
            for p in dedup_book
        }
        factor_counts: dict[str, int] = {}
        factor_risk: dict[str, float] = {}
        for p in (list(pos_out) + list(ord_out or [])):
            # Profit/BE-locked legs (defined stop and <= $0.50 residual downside) no longer consume bucket slots.
            p_risk = float(p.get("risk_usd") or 0.0)
            p_mode = str(p.get("sl_mode") or "")
            if p_mode not in ("", "NAKED") and p_risk <= 0.50:
                continue
            bkt = _symbol_factor_bucket(str(p.get("sym") or _canonical_sym_from_mt5(str(p.get("symbol") or ""))))
            factor_counts[bkt] = factor_counts.get(bkt, 0) + 1
            factor_risk[bkt] = round(factor_risk.get(bkt, 0.0) + p_risk, 2)
        pre_pos_tks = {int(p.get("ticket") or 0) for p in pos_out if p.get("ticket")}
        pre_ord_tks = {int(o.get("ticket") or 0) for o in (ord_out or []) if o.get("ticket")}
        live_open_count = len(pos_out) + len(ord_out or [])

        fresh = [
            s for s in signals
            if str(s.get("tradeStatus") or "RUNNING").upper() == "RUNNING"
            and int(s.get("confirmBarAt") or 0) > 0
            and 0 <= (now_ts - int(s.get("confirmedAt") or (int(s["confirmBarAt"]) + 1800))) <= self.signal_max_age_sec
        ]
        # Punch priority: Z2 first (never rank SQZ pseudo-z above Z2), causal 4H EMA233 aligned,
        # then strongest |zScore| and liquidation notional (never let noisy metaProb beat ETH z=3.84 below BTC z=2.47),
        # then tie-break on Legend/Crowding/Physics alignment.
        fresh.sort(key=lambda s: (
            0 if str(s.get("setupTag") or "Z2").upper().strip() == "Z2" else 1,
            0 if bool(s.get("ema233Aligned", True)) else 1,
            -abs(float(s.get("zScore") or 0.0)),
            -float(s.get("liquidationUsd") or 0.0),
            0 if bool(s.get("m1MagnetAligned", False)) else 1,
            0 if bool(s.get("legendAligned", False)) else 1,
            0 if bool(s.get("crowdingAligned", False)) else 1,
            0 if bool(s.get("hfAligned", False)) else 1,
            str(s.get("sym") or ""),
        ))
        punched_per_bar: dict[int, int] = (
            dict(self.store.get_punched_cluster_counts_live())
            if hasattr(self.store, "get_punched_cluster_counts_live")
            else {}
        )
        gui_intents = {
            key: intent for key, intent in (self.store.get_kv("z2_gui_submit_intents", {}) or {}).items()
            if now_ts - int(intent["confirmed_at"]) <= self.signal_max_age_sec
        }
        api_intents = {
            key: intent for key, intent in (self.store.get_kv("z2_api_submit_intents", {}) or {}).items()
            if now_ts - int(intent.get("confirmed_at") or 0) <= self.signal_max_age_sec
        }
        # Broker-side idempotency: tokens already resting/open on the book or seen in opening deals.
        token_prefix = f"{Z2_LIVE_COMMENT}_"
        token_live: dict[str, dict[str, Any]] = {}
        for kind, rows in (("position", pos_out), ("order", ord_out or [])):
            for rec in rows:
                rec_comment = str(rec.get("comment") or "")
                if rec_comment.startswith(token_prefix):
                    token_live.setdefault(rec_comment, {**rec, "kind": kind})
        token_deals = {
            str(getattr(d, "comment", "") or "") for d in (deals or [])
            if getattr(d, "entry", None) is not None and int(getattr(d, "entry", -1)) == 0
            and str(getattr(d, "comment", "") or "").startswith(token_prefix)
        }
        broker_tz_off = _detect_broker_clock_offset_sec(
            mt5, now_ts, sample_syms=tuple(str(p.get("symbol") or "") for p in pos_out[:3]),
        ) if fresh else 0

        for sig in fresh:
            sym = str(sig.get("sym") or "").upper().strip()
            if sym.endswith("USDT") and len(sym) > 4:
                sym = sym[:-4]
            side = str(sig.get("side") or "").lower().strip()
            if side not in ("long", "short"):
                continue
            is_buy = side == "long"
            cb = int(sig["confirmBarAt"])
            if punched_per_bar.get(cb, 0) >= 3:
                actions.append({"sym": sym, "side": side, "status": "CLUSTER_CAP_3_REACHED"})
                continue
            sig_tag = str(sig.get("setupTag") or "Z2").upper().strip()
            t_key = z2_live_trade_key(sym, sig_tag, side, cb)
            idem = idempotency_comment(t_key)
            with self.store._lock:
                exists = self.store._conn.execute("SELECT 1 FROM trades WHERE trade_key = ?", (t_key,)).fetchone()
            if exists:
                continue
            cls_name = _symbol_asset_class(sym)
            if self.blocked_asset_classes and cls_name in self.blocked_asset_classes:
                self._log_throttled(
                    f"BLKCLS:{cb}:{sym}", sym,
                    f"LIVE_SKIP_BLOCKED_CLASS {sym} {side}: class={cls_name}",
                    {"sym": sym, "side": side, "asset_class": cls_name},
                    now_ts, event_type="BLOCKED_CLASS",
                )
                actions.append({"sym": sym, "side": side, "status": f"BLOCKED_CLASS({cls_name})"})
                continue
            if self.block_oi_flush_exhausted and bool(sig.get("oiFlushExhausted", False)):
                self._log_throttled(
                    f"OIFLUSH:{cb}:{sym}", sym,
                    f"LIVE_VETO {sym} {side}: OI_FLUSH_EXHAUSTED spkOiChg1b={sig.get('spkOiChg1b')}",
                    {"sym": sym, "side": side, "spkOiChg1b": sig.get("spkOiChg1b")},
                    now_ts, event_type="OI_FLUSH_VETO",
                )
                actions.append({"sym": sym, "side": side, "status": f"OI_FLUSH_EXHAUSTED_VETO({sym})"})
                continue
            if self.max_ema233_pct > 0.0 and not bool(sig.get("rescue1h", False)) and sig.get("dEma233Pct") is not None:
                dpct_v = abs(float(sig["dEma233Pct"])) / 100.0
                if math.isfinite(dpct_v) and dpct_v > self.max_ema233_pct:
                    self._log_throttled(
                        f"DPCT:{cb}:{sym}", sym,
                        f"LIVE_VETO {sym} {side}: EMA233_PCT_CHASE {dpct_v*100:.1f}% > {self.max_ema233_pct*100:.1f}%",
                        {"sym": sym, "side": side, "dEma233Pct": dpct_v * 100.0, "max_ema233_pct": self.max_ema233_pct * 100.0},
                        now_ts, event_type="EMA233_PCT_VETO",
                    )
                    actions.append({"sym": sym, "side": side, "status": f"EMA233_PCT_VETO({dpct_v*100:.1f}%)"})
                    continue
            if self.core_quality_gate and side == "short" and not bool(sig.get("rescue1h", False)) and str(sig.get("setupTag") or "Z2").upper() == "Z2":
                cu_raw = sig.get("cusumUp")
                vc_raw = sig.get("volComp")
                cu_v = float(cu_raw) if cu_raw is not None else 0.0
                vc_v = float(vc_raw) if vc_raw is not None else 9.9
                if not ((math.isfinite(cu_v) and cu_v >= 2.5) or (math.isfinite(vc_v) and vc_v <= 0.85)):
                    self._log_throttled(
                        f"CQG:{cb}:{sym}", sym,
                        f"LIVE_VETO {sym} {side}: CORE_QUALITY cusum={cu_v:.2f}<2.5 & volComp={vc_v:.2f}>0.85",
                        {"sym": sym, "side": side, "cusumUp": cu_v, "volComp": vc_v},
                        now_ts, event_type="CORE_QUALITY_VETO",
                    )
                    actions.append({"sym": sym, "side": side, "status": f"CORE_QUALITY_VETO(cus={cu_v:.2f},vc={vc_v:.2f})"})
                    continue
            if self.max_ema233_atr > 0.0 and sig.get("dEma233Atr") is not None:
                d233_v = abs(float(sig["dEma233Atr"]))
                if math.isfinite(d233_v) and d233_v > self.max_ema233_atr:
                    self._log_throttled(
                        f"D233:{cb}:{sym}", sym,
                        f"LIVE_VETO {sym} {side}: EMA233_CHASE {d233_v:.1f} > {self.max_ema233_atr:.1f} ATR",
                        {"sym": sym, "side": side, "dEma233Atr": d233_v, "max_ema233_atr": self.max_ema233_atr},
                        now_ts, event_type="EMA233_CHASE_VETO",
                    )
                    actions.append({"sym": sym, "side": side, "status": f"EMA233_CHASE_VETO({d233_v:.1f}A)"})
                    continue
            if self.crypto_vpin_markov_gate and cls_name == "CRYPTO" and sig.get("vpinMarkovOk") is False:
                self._log_throttled(
                    f"VPMK:{cb}:{sym}", sym,
                    f"LIVE_VETO {sym} {side}: CRYPTO_VPIN_CHOP vpinRank={sig.get('vpinRank')} markovAligned={sig.get('markovAligned')}",
                    {"sym": sym, "side": side, "vpinRank": sig.get("vpinRank"), "markovAligned": sig.get("markovAligned")},
                    now_ts, event_type="CRYPTO_VPIN_CHOP_VETO",
                )
                actions.append({"sym": sym, "side": side, "status": f"CRYPTO_VPIN_CHOP_VETO({sym})"})
                continue
            try:
                from liquidation_terminal.engine.macro_narrative import get_asset_narrative
                _narr_v2 = get_asset_narrative(sym)
                if _narr_v2.get("eventBlackout"):
                    _blk_rsn = str(_narr_v2.get("eventBlackoutReason") or "Tier-1 release")
                    self._log_throttled(
                        f"EVBLK:{cb}:{sym}", sym,
                        f"LIVE_VETO {sym} {side}: EVENT_BLACKOUT {_blk_rsn}",
                        {"sym": sym, "side": side, "eventBlackoutReason": _blk_rsn, "narrativeScore": _narr_v2.get("narrativeScore")},
                        now_ts, event_type="EVENT_BLACKOUT_VETO",
                    )
                    actions.append({"sym": sym, "side": side, "status": f"EVENT_BLACKOUT_VETO({_blk_rsn})"})
                    continue
            except Exception as exc:
                self._log_throttled(
                    f"EVBLKERR:{cb}:{sym}", sym,
                    f"LIVE_VETO {sym} {side}: EVENT_BLACKOUT_CHECK_ERROR {exc}",
                    {"sym": sym, "side": side, "error": str(exc)},
                    now_ts, event_type="EVENT_BLACKOUT_CHECK_ERROR",
                )
                actions.append({"sym": sym, "side": side, "status": f"EVENT_BLACKOUT_CHECK_ERROR({exc})"})
                continue
            intent = api_intents.get(t_key) or gui_intents.get(t_key)
            live_hit = token_live.get(idem)
            if intent is not None or live_hit is not None or idem in token_deals:
                # Never resend a request the broker may already hold.  A found position/order is
                # booked from the stored intent; an unfound one stays quarantined for the window.
                if intent is not None and live_hit is not None and float(intent.get("logical_sl") or 0.0) > 0.0:
                    self._book_reconciled_submission(t_key, intent, live_hit, now_ts)
                    for intents_map, kv_key in ((api_intents, "z2_api_submit_intents"), (gui_intents, "z2_gui_submit_intents")):
                        if intents_map.pop(t_key, None) is not None:
                            self.store.set_kv(kv_key, intents_map)
                    status = "RECONCILED_SUBMISSION"
                elif t_key in gui_intents:
                    status = "GUI_SUBMISSION_UNCONFIRMED"
                elif t_key in api_intents:
                    status = "API_SUBMISSION_UNCONFIRMED"
                else:
                    status = "DUPLICATE_TOKEN_ON_BROKER"
                    self._log_throttled(
                        f"DUPTOKEN:{t_key}", sym, f"LIVE_SKIP_DUPLICATE_TOKEN {sym} {side}: {idem} already on broker",
                        {"trade_key": t_key, "token": idem}, now_ts, event_type="IDEMPOTENCY_SKIP",
                    )
                actions.append({"sym": sym, "side": side, "status": status})
                continue

            if self.max_open_positions > 0 and live_open_count >= self.max_open_positions:
                self._log_throttled(
                    f"MAXPOS:{cb}:{sym}",
                    sym,
                    f"LIVE_SKIP_MAX_POS {sym} {side}: open={live_open_count} >= max={self.max_open_positions}",
                    {"open_positions": live_open_count, "max_open_positions": self.max_open_positions},
                    now_ts,
                    event_type="MAX_POS",
                )
                actions.append({
                    "sym": sym,
                    "side": side,
                    "status": f"MAX_OPEN_POSITIONS_REACHED({live_open_count}/{self.max_open_positions})",
                })
                continue

            if self.max_book_risk_usd > 0.0:
                headroom = round(max(0.0, self.max_book_risk_usd - committed), 2)
                if headroom < 1.0:
                    self._log_throttled(f"CAP:{cb}:{sym}", sym, f"LIVE_SKIP_CAP {sym} {side}: committed=${committed:.2f} >= cap=${self.max_book_risk_usd:.2f}", {"committed": committed, "cap": self.max_book_risk_usd}, now_ts)
                    actions.append({"sym": sym, "side": side, "status": "BOOK_RISK_CAP_REACHED"})
                    continue
                min_lot_headroom = headroom
            else:
                headroom = round(self.per_trade_risk_usd, 2)
                min_lot_headroom = self.min_lot_max_risk_usd

            if self.daily_loss_halt_usd:
                day_room = round(
                    float(self.daily_loss_halt_usd) - max(0.0, float(daily_drop_usd)) - open_remaining_risk - placed_risk, 2
                )
                if day_room < min(self.min_trade_risk_usd, self.per_trade_risk_usd):
                    self._log_throttled(
                        f"DAYROOM:{cb}:{sym}", sym,
                        f"LIVE_SKIP_DAILY_RISK_BUDGET {sym} {side}: worst-case room ${day_room:.2f} "
                        f"(halt ${self.daily_loss_halt_usd:.0f} - day loss ${max(0.0, daily_drop_usd):.2f} - open risk ${open_remaining_risk + placed_risk:.2f})",
                        {"day_room": day_room, "daily_drop_usd": round(float(daily_drop_usd), 2),
                         "open_remaining_risk": round(open_remaining_risk + placed_risk, 2)},
                        now_ts, event_type="DAILY_RISK_BUDGET",
                    )
                    actions.append({"sym": sym, "side": side, "status": "DAILY_RISK_BUDGET_EXHAUSTED"})
                    continue
                headroom = min(headroom, day_room)
                min_lot_headroom = min(min_lot_headroom, day_room)

            msym = _resolve_mt5_symbol(mt5, sym)
            if (msym, side) in open_all_legs or (sym, side) in open_canon_legs:
                continue

            if self.corr_cap_rho > 0.0:
                clash: tuple[str, float] | None = None
                corr_risk = 0.0
                corr_cnt = 0
                for leg in list(pos_out) + list(ord_out or []) + placed_legs:
                    leg_sym = str(leg.get("symbol") or "")
                    if not leg_sym or leg_sym == msym:
                        continue
                    leg_risk = float(leg.get("risk_usd") or 0.0)
                    leg_mode = str(leg.get("sl_mode") or "")
                    if leg_mode not in ("", "NAKED") and leg_risk <= 0.50:
                        continue
                    rho = self._signed_return_corr(mt5, msym, side, leg_sym, str(leg.get("side") or "").lower(), now_ts)
                    if rho is not None and rho >= self.corr_cap_rho:
                        corr_cnt += 1
                        corr_risk = round(corr_risk + max(0.0, leg_risk), 2)
                        if clash is None or rho > clash[1]:
                            clash = (leg_sym, rho)
                if clash is not None:
                    max_legs = self.corr_cluster_max_legs if self.corr_cluster_max_risk_usd > 0.0 else 1
                    min_needed = (
                        min(self.corr_split_floor_usd, self.min_trade_risk_usd, self.per_trade_risk_usd)
                        if self.corr_split_mode
                        else min(self.min_trade_risk_usd, self.per_trade_risk_usd)
                    )
                    cluster_ok = (
                        self.corr_cluster_max_risk_usd > 0.0
                        and clash[1] < self.corr_hard_rho
                        and corr_cnt < max_legs
                        and (corr_risk + min_needed) <= self.corr_cluster_max_risk_usd + 1e-6
                    )
                    if not cluster_ok:
                        self._log_throttled(
                            f"CORR:{cb}:{sym}", sym,
                            f"LIVE_SKIP_CORRELATION_CAP {sym} {side}: rho={clash[1]:+.2f} vs open {clash[0]} >= {self.corr_cap_rho:.2f} (legs={corr_cnt}/{max_legs} cluster=${corr_risk:.2f}/${self.corr_cluster_max_risk_usd:.0f})",
                            {"sym": sym, "against": clash[0], "rho": round(clash[1], 3), "cap": self.corr_cap_rho, "cluster_risk": corr_risk, "legs": corr_cnt, "max_legs": max_legs},
                            now_ts, event_type="CORRELATION_CAP",
                        )
                        actions.append({"sym": sym, "side": side, "status": f"CORRELATION_CAP({clash[0]} rho={clash[1]:+.2f})"})
                        continue
                    corr_room = round(max(0.0, self.corr_cluster_max_risk_usd - corr_risk), 2)
                    if self.corr_split_mode and (max_legs - corr_cnt) >= 2 and corr_room >= 2.0 * min_needed:
                        # Reserve at least min_needed for the remaining correlated slot when splitting across 3+ legs.
                        split_cap = round(max(min_needed, corr_room - min_needed), 2)
                        corr_room = min(corr_room, split_cap)
                    headroom = min(headroom, corr_room)
                    min_lot_headroom = min(min_lot_headroom, corr_room)

            bkt = _symbol_factor_bucket(sym)
            family = _FACTOR_FAMILIES.get(bkt)
            if family and self.max_book_risk_usd > 0.0 and self.factor_bucket_max_pos > 0:
                fam_cnt = sum(n for b, n in factor_counts.items() if _FACTOR_FAMILIES.get(b) == family and b != bkt)
                if fam_cnt >= self.factor_bucket_max_pos:
                    self._log_throttled(
                        f"FAMILY:{family}:{cb}:{sym}", sym,
                        f"LIVE_SKIP_FACTOR_FAMILY_CAP {sym} {side}: {family} already holds {fam_cnt} leg(s) in sibling buckets",
                        {"sym": sym, "bucket": bkt, "family": family, "family_pos": fam_cnt}, now_ts, event_type="FACTOR_CAP",
                    )
                    actions.append({"sym": sym, "side": side, "status": f"FACTOR_FAMILY_CAP({family})"})
                    continue
            if self.max_book_risk_usd > 0.0 and self.factor_bucket_max_pos > 0:
                bkt_cnt = factor_counts.get(bkt, 0)
                bkt_risk = factor_risk.get(bkt, 0.0)
                bkt_cap_usd = round(0.50 * self.max_book_risk_usd, 2)
                if self.factor_bucket_max_risk_usd > 0.0:
                    bkt_cap_usd = min(self.factor_bucket_max_risk_usd, bkt_cap_usd)
                if bkt_cnt >= self.factor_bucket_max_pos or bkt_risk + 1.0 > bkt_cap_usd:
                    self._log_throttled(
                        f"FACTOR:{bkt}:{cb}:{sym}", sym,
                        f"LIVE_SKIP_FACTOR_CAP {sym} {side}: bucket={bkt} pos={bkt_cnt}/{self.factor_bucket_max_pos} risk=${bkt_risk:.2f}/${bkt_cap_usd:.2f}",
                        {"sym": sym, "bucket": bkt, "bucket_pos": bkt_cnt, "bucket_risk": bkt_risk, "bucket_cap": bkt_cap_usd},
                        now_ts, event_type="FACTOR_CAP",
                    )
                    actions.append({"sym": sym, "side": side, "status": f"FACTOR_BUCKET_CAP({bkt})"})
                    continue
                bkt_room = round(max(0.0, bkt_cap_usd - bkt_risk), 2)
                headroom = min(headroom, bkt_room)
                min_lot_headroom = min(min_lot_headroom, bkt_room)

            cooldown_fn = getattr(self.store, "has_symbol_loss_cooldown", None)
            if callable(cooldown_fn) and cooldown_fn(sym, now_ts):
                self._log_throttled(
                    f"COOLDOWN:{cb}:{sym}",
                    sym,
                    f"LIVE_SKIP_SYMBOL_COOLDOWN {sym} {side}: 3 consecutive LIVE losses within 24h (Q-8)",
                    {"sym": sym, "side": side, "confirm_bar_at": cb},
                    now_ts,
                    event_type="SYMBOL_COOLDOWN",
                )
                actions.append({"sym": sym, "side": side, "status": "SYMBOL_LOSS_COOLDOWN"})
                continue

            asset_risk_scale = 1.0
            if self.per_asset_guardrails_enabled and self.sl_guard is not None:
                sl_ts_fn = getattr(self.store, "last_symbol_sl_ts", None)
                recent_sl_ts = sl_ts_fn(sym, cooldown_sec=12 * 3600, now_ts=now_ts) if callable(sl_ts_fn) else None
                ok_sl, reason_sl, r_scale, _sl_prof = self.sl_guard.evaluate_signal(
                    sym, side, sig.get("zScore"), now_ts, recent_sl_ts=recent_sl_ts
                )
                if not ok_sl:
                    self._log_throttled(
                        f"SLG:{cb}:{sym}:{reason_sl}",
                        sym,
                        f"LIVE_SKIP_ASSET_SL_GUARD {sym} {side}: {reason_sl}",
                        {"sym": sym, "side": side, "confirm_bar_at": cb, "reason": reason_sl},
                        now_ts,
                        event_type="ASSET_SL_GUARD",
                    )
                    actions.append({"sym": sym, "side": side, "status": reason_sl})
                    continue
                asset_risk_scale = max(0.25, min(1.0, float(r_scale or 1.0)))

            info = mt5.symbol_info(msym)
            tick = mt5.symbol_info_tick(msym)
            bid_px = float(getattr(tick, "bid", 0.0) or 0.0)
            ask_px = float(getattr(tick, "ask", 0.0) or 0.0)
            if info is None or not (math.isfinite(bid_px) and math.isfinite(ask_px) and 0.0 < bid_px <= ask_px):
                self._log_throttled(f"NOQ:{msym}:{cb}", sym, f"LIVE_SKIP_NO_QUOTE {msym}", {"msym": msym}, now_ts)
                actions.append({"sym": sym, "side": side, "status": f"NO_QUOTE_{msym}"})
                continue
            if int(getattr(info, "trade_mode", 0) or 0) != 4:
                self._log_throttled(f"MODE:{msym}:{cb}", sym, f"LIVE_SKIP_TRADE_MODE {msym} mode={info.trade_mode}", {"msym": msym}, now_ts)
                continue
            tk_ts = int(getattr(tick, "time", 0) or 0)
            tick_age = abs((now_ts + broker_tz_off) - tk_ts) if tk_ts > 0 else 0
            if tk_ts > 0 and tick_age > 120:
                self._log_throttled(
                    f"STALE:{msym}:{cb}",
                    sym,
                    f"LIVE_SKIP_STALE_TICK {msym} age={tick_age}s (tz=+{broker_tz_off // 3600}h)",
                    {"msym": msym, "age_s": tick_age, "broker_tz_off_s": broker_tz_off},
                    now_ts,
                )
                continue

            digits = int(getattr(info, "digits", 2))
            point = float(getattr(info, "point", 10 ** (-digits)) or 10 ** (-digits))
            tick_size = float(getattr(info, "trade_tick_size", 0.0) or 0.0)
            if not math.isfinite(tick_size) or tick_size < 0.0:
                actions.append({"sym": sym, "side": side, "status": "INVALID_PRICE_GRID"})
                continue
            live_entry = _grid_price(float(tick.ask if is_buy else tick.bid), digits, tick_size, ROUND_HALF_UP)
            confirm_close = float(sig.get("confirmClose") or live_entry)
            sig_sl = float(sig.get("sl") or 0.0)
            sl_dist = abs(confirm_close - sig_sl)
            if not math.isfinite(sl_dist) or sl_dist <= 0 or confirm_close <= 0 or sig_sl <= 0:
                continue
            proxy_scale = 1.0
            drift_ref = confirm_close
            if (sym in _SCALED_MT5_PROXY_SYMS or sym.startswith("1000")) and confirm_close > 0.0:
                ratio = live_entry / confirm_close
                if abs(ratio - 1.0) > 0.25:
                    if not (0.0005 <= ratio <= 100.0):
                        continue
                    proxy_scale = ratio
                    sl_dist = sl_dist * proxy_scale
                    drift_ref = self._broker_confirm_bar_close(mt5, msym, cb, broker_tz_off, now_ts)
                    if drift_ref <= 0.0:
                        self._log_throttled(
                            f"DRIFT_UNK:{msym}:{cb}",
                            sym,
                            f"LIVE_SKIP_PROXY_DRIFT_UNKNOWN {msym} ratio={ratio:.4f}",
                            {"msym": msym, "ratio": round(ratio, 4)},
                            now_ts,
                        )
                        actions.append({"sym": sym, "side": side, "status": "PROXY_DRIFT_UNKNOWN"})
                        continue
                elif abs(ratio - 1.0) > 0.01:
                    # Minor cross-venue gap (1-25%).  live/feed mixes venue basis with the move since
                    # confirmation, so it cannot serve as its own drift reference: anchor both the
                    # scale and the drift check on the broker's confirm-bar close, else fail closed.
                    broker_close = self._broker_confirm_bar_close(mt5, msym, cb, broker_tz_off, now_ts)
                    if broker_close <= 0.0:
                        self._log_throttled(
                            f"DRIFT_UNK:{msym}:{cb}",
                            sym,
                            f"LIVE_SKIP_PROXY_DRIFT_UNKNOWN {msym} ratio={ratio:.4f}",
                            {"msym": msym, "ratio": round(ratio, 4)},
                            now_ts,
                        )
                        actions.append({"sym": sym, "side": side, "status": "PROXY_DRIFT_UNKNOWN"})
                        continue
                    proxy_scale = broker_close / confirm_close
                    sl_dist = sl_dist * proxy_scale
                    drift_ref = broker_close
            drift_abs = abs(live_entry - drift_ref)
            is_limit_entry = False
            order_entry = live_entry
            if drift_abs > 0.75 * sl_dist:
                fav_moved = (is_buy and live_entry > drift_ref) or ((not is_buy) and live_entry < drift_ref)
                lim_px = _grid_price(drift_ref, digits, tick_size, ROUND_FLOOR if is_buy else ROUND_CEILING)
                valid_lim_px = (is_buy and lim_px < bid_px) or ((not is_buy) and lim_px > ask_px)
                if self.limit_on_drift and fav_moved and drift_abs <= 2.0 * sl_dist and lim_px > 0.0 and valid_lim_px:
                    is_limit_entry = True
                    order_entry = lim_px
                else:
                    self._log_throttled(f"DRIFT:{msym}:{cb}", sym, f"LIVE_SKIP_DRIFT {msym} live={live_entry} close={drift_ref:.{digits}f}", {"msym": msym}, now_ts)
                    actions.append({"sym": sym, "side": side, "status": "ENTRY_DRIFT_VETO"})
                    continue

            expires_at = int(sig.get("confirmedAt") or (cb + 1800)) + self.signal_max_age_sec
            if is_limit_entry and (use_gui or not tk_ts or expires_at <= now_ts or
                                   not (int(getattr(info, "expiration_mode", 0) or 0) & SYMBOL_EXPIRATION_SPECIFIED)):
                self._log_throttled(f"LIMIT_EXPIRY:{msym}:{cb}", sym, f"LIVE_SKIP_LIMIT_EXPIRY_UNAVAILABLE {msym}",
                                    {"msym": msym, "gui": use_gui, "expires_at": expires_at}, now_ts,
                                    event_type="LIMIT_EXPIRY_UNAVAILABLE")
                actions.append({"sym": sym, "side": side, "status": "LIMIT_EXPIRY_UNAVAILABLE"})
                continue

            live_spread = max(0.0, ask_px - bid_px)
            mid_px = 0.5 * (bid_px + ask_px)
            sp_bps = ((ask_px - bid_px) / mid_px * 10000.0) if (mid_px > 0.0 and ask_px >= bid_px) else 99999.0
            sp_ceil = self.spread_ceiling_bps(sym)

            tp_r = max(2.01, float(sig.get("tpRMult") or self.tp_r_mult))
            outward = ROUND_FLOOR if is_buy else ROUND_CEILING
            logical_sl = _grid_price((order_entry - sl_dist) if is_buy else (order_entry + sl_dist), digits, tick_size, outward)
            sl_dist = abs(order_entry - logical_sl)

            # Model 1 (PIT-21) liquidation shelf clearance: snap SL outward (<=1.25x) to clear major active shelves or veto
            m1_shelf_cleared = True
            m1_sl_adjusted = False
            m1_walls = sig.get("m1Walls")
            if isinstance(m1_walls, list) and m1_walls:
                from liquidation_terminal.engine.liq_fp_live_engine import check_liq_shelf_clearance
                sig_atr_chk = float(sig.get("atr") or (sl_dist / 2.25 / max(proxy_scale, 1e-9))) * proxy_scale
                scaled_walls = [
                    {**w, "price": float(w.get("price") or 0.0) * proxy_scale}
                    for w in m1_walls
                    if float(w.get("price") or 0.0) > 0.0
                ]
                ok_sh, msg_sh = check_liq_shelf_clearance(
                    side, order_entry, logical_sl, sig_atr_chk, live_spread, walls=scaled_walls
                )
                if not ok_sh:
                    buf_px = max(0.25 * max(sig_atr_chk, 0.0), 3.0 * max(live_spread, 0.0))
                    if buf_px <= 0.0:
                        buf_px = sl_dist * 0.10
                    t_side = "long" if is_buy else "short"
                    near_sh = [
                        float(w["price"]) for w in scaled_walls
                        if str(w.get("side", "")).lower() == t_side
                        and str(w.get("status", "ACTIVE")).upper() == "ACTIVE"
                        and ((w.get("peak_usd") is not None) or ("norm" not in w) or (float(w.get("norm") or 0.0) >= 0.80))
                        and (
                            ((logical_sl - buf_px) <= float(w["price"]) < order_entry)
                            if is_buy
                            else (order_entry < float(w["price"]) <= (logical_sl + buf_px))
                        )
                    ]
                    widened = False
                    if near_sh:
                        cand_sl = (min(near_sh) - buf_px) if is_buy else (max(near_sh) + buf_px)
                        cand_sl = _grid_price(cand_sl, digits, tick_size, outward)
                        cand_dist = abs(order_entry - cand_sl)
                        if cand_dist > sl_dist and cand_dist <= 1.15 * sl_dist:
                            ok_re, _ = check_liq_shelf_clearance(
                                side, order_entry, cand_sl, sig_atr_chk, live_spread, walls=scaled_walls
                            )
                            if ok_re:
                                logical_sl = cand_sl
                                sl_dist = cand_dist
                                m1_sl_adjusted = True
                                widened = True
                    if not widened:
                        m1_shelf_cleared = False
                        self._log_throttled(
                            f"M1SHELF:{msym}:{cb}", sym,
                            f"LIVE_VETO {msym} {side}: {msg_sh}",
                            {"msym": msym, "side": side, "reason": msg_sh, "logical_sl": logical_sl},
                            now_ts, event_type="PIT21_MODEL1_SHELF",
                        )
                        actions.append({"sym": sym, "msym": msym, "side": side, "status": f"PIT21_M1_SHELF_VETO:{msym}"})
                        continue

            # In GUI_F9 mode the API Bid-SL watcher is inactive (server SL executes directly),
            # so anchor live_sl at exact logical_sl to preserve 3.5R payoff and $15-$20 risk.
            exit_sl = logical_sl
            if self.short_exit_spread_risk and not is_buy:
                exit_sl = _grid_price(logical_sl + live_spread, digits, tick_size, ROUND_CEILING)
            live_sl = (
                exit_sl
                if use_gui
                else compute_spread_safe_server_sl(side, logical_sl, live_spread, sl_dist, digits, tick_size)
            )
            live_tp = _grid_price((order_entry + tp_r * sl_dist) if is_buy else (order_entry - tp_r * sl_dist), digits, tick_size, outward)
            stops_lvl = float(getattr(info, "trade_stops_level", 0) or 0) * point
            lim_gap_ok = (not is_limit_entry) or (((bid_px - order_entry) if is_buy else (order_entry - ask_px)) > stops_lvl)
            if abs(order_entry - logical_sl) <= stops_lvl or abs(live_tp - order_entry) <= stops_lvl or not lim_gap_ok:
                self._log_throttled(f"STOPS:{msym}:{cb}", sym, f"LIVE_SKIP_STOPS_LEVEL {msym}", {"msym": msym}, now_ts)
                continue

            sizing_sl = live_sl if use_gui else exit_sl
            risk_sl_dist = abs(order_entry - sizing_sl)
            sp_sl_ratio = (live_spread / sl_dist) if sl_dist > 0.0 else 999.0
            non_spread_bps = estimated_non_spread_cost_bps(sym)
            est_total_cost_px = live_spread + (non_spread_bps * mid_px / 10000.0 if mid_px > 0.0 else 0.0)
            total_cost_sl_ratio = (est_total_cost_px / sl_dist) if sl_dist > 0.0 else 999.0
            # With spread-inclusive short sizing the stop distance already carries the exit spread.
            eff_stop_spread = 0.0 if (self.short_exit_spread_risk and not is_buy) else live_spread
            eff_r = max(0.0, abs(live_tp - order_entry) - live_spread) / max(risk_sl_dist + eff_stop_spread, 1e-12)
            atr_pct: float | None = None
            atr_pct_raw = sig.get("atrPct")
            if atr_pct_raw is not None:
                try:
                    ap_f = float(atr_pct_raw)
                    if math.isfinite(ap_f) and ap_f > 0.0:
                        atr_pct = ap_f
                except (TypeError, ValueError):
                    atr_pct = None
            if atr_pct is None:
                sig_atr_f = float(sig.get("atr") or 0.0)
                if math.isfinite(sig_atr_f) and sig_atr_f > 0.0 and confirm_close > 0.0:
                    atr_pct = sig_atr_f / confirm_close

            try:
                validate_bracket(
                    order_entry, sizing_sl, live_tp, is_buy, bid_px, ask_px,
                    tick_size=tick_size if tick_size > 0.0 else None,
                )
                if self.max_atr_pct > 0.0 and atr_pct is not None and atr_pct > self.max_atr_pct:
                    msg_vp = (
                        f"LIVE_VETO {msym} {side}: VOL_BLOWOFF {atr_pct*100:.2f}% > "
                        f"{self.max_atr_pct*100:.2f}%"
                    )
                    self._log_throttled(
                        f"VOLCAP:{msym}:{cb}", sym, msg_vp,
                        {"msym": msym, "atr_pct": round(atr_pct, 6), "max_atr_pct": self.max_atr_pct},
                        now_ts, event_type="VOL_BLOWOFF_VETO",
                    )
                    actions.append({"sym": sym, "msym": msym, "side": side, "status": f"VOL_BLOWOFF_VETO:{msym}({atr_pct*100:.2f}%)"})
                    continue
                if sp_bps > sp_ceil:
                    msg_sp = f"LIVE_VETO {msym} {side}: SPREAD_GATE {sp_bps:.1f}bps > {sp_ceil:.1f}bps"
                    self._log_throttled(
                        f"SPREAD:{msym}:{cb}",
                        sym,
                        msg_sp,
                        {"msym": msym, "spread_bps": round(sp_bps, 2), "ceiling_bps": sp_ceil},
                        now_ts,
                        event_type="SPREAD_VETO",
                    )
                    actions.append({"sym": sym, "msym": msym, "side": side, "status": f"SPREAD_GATE_VETO:{msym}({sp_bps:.1f}bps>{sp_ceil:.1f}bps)"})
                    continue
                if sp_sl_ratio > self.max_spread_sl_ratio:
                    msg_r = f"LIVE_VETO {msym} {side}: SPREAD_SL_RATIO {sp_sl_ratio*100:.1f}% > {self.max_spread_sl_ratio*100:.0f}%"
                    self._log_throttled(
                        f"SPRATIO:{msym}:{cb}", sym, msg_r,
                        {"msym": msym, "spread_sl_ratio": round(sp_sl_ratio, 4), "max_ratio": self.max_spread_sl_ratio},
                        now_ts, event_type="SPREAD_VETO",
                    )
                    actions.append({"sym": sym, "msym": msym, "side": side, "status": f"SPREAD_SL_RATIO_VETO:{msym}({sp_sl_ratio*100:.1f}%)"})
                    continue
                if self.max_total_cost_sl_ratio > 0.0 and total_cost_sl_ratio > self.max_total_cost_sl_ratio:
                    msg_tc = (
                        f"LIVE_VETO {msym} {side}: TOTAL_COST_SL_RATIO {total_cost_sl_ratio*100:.1f}% > "
                        f"{self.max_total_cost_sl_ratio*100:.0f}% (sp={sp_bps:.1f}bp + floor={non_spread_bps:.1f}bp)"
                    )
                    self._log_throttled(
                        f"TOTCOST:{msym}:{cb}", sym, msg_tc,
                        {"msym": msym, "total_cost_sl_ratio": round(total_cost_sl_ratio, 4),
                         "max_ratio": self.max_total_cost_sl_ratio, "spread_bps": round(sp_bps, 2),
                         "non_spread_bps": non_spread_bps},
                        now_ts, event_type="COST_SL_VETO",
                    )
                    actions.append({"sym": sym, "msym": msym, "side": side, "status": f"TOTAL_COST_SL_RATIO_VETO:{msym}({total_cost_sl_ratio*100:.1f}%)"})
                    continue
                if eff_r < self.min_eff_r:
                    msg_e = f"LIVE_VETO {msym} {side}: EFF_R {eff_r:.2f} < {self.min_eff_r:.2f}"
                    self._log_throttled(
                        f"EFFR:{msym}:{cb}", sym, msg_e,
                        {"msym": msym, "eff_r": round(eff_r, 3), "min_eff_r": self.min_eff_r},
                        now_ts, event_type="EFF_R_VETO",
                    )
                    actions.append({"sym": sym, "msym": msym, "side": side, "status": f"EFF_R_VETO:{msym}({eff_r:.2f}R)"})
                    continue
                target_usd = self._target_risk_usd(sig, headroom)
                trade_cap_usd = round(min(self.per_trade_risk_usd, headroom), 2)
                min_target_usd = round(min(self.min_trade_risk_usd, trade_cap_usd), 2)
                if asset_risk_scale < 1.0:
                    scaled_cap = max(5.0, round(self.per_trade_risk_usd * asset_risk_scale, 2))
                    trade_cap_usd = round(min(trade_cap_usd, scaled_cap), 2)
                    target_usd = round(min(max(5.0, target_usd * asset_risk_scale), trade_cap_usd), 2)
                    min_target_usd = round(min(max(5.0, self.min_trade_risk_usd * asset_risk_scale), trade_cap_usd), 2)
                    self._log_throttled(
                        f"ASLTHR:{cb}:{sym}", sym,
                        f"ASSET_SL_THROTTLE {sym}: risk_scale={asset_risk_scale:.2f} -> cap=${trade_cap_usd:.2f}",
                        {"sym": sym, "risk_scale": asset_risk_scale, "cap_usd": trade_cap_usd},
                        now_ts, event_type="ASSET_SL_THROTTLE",
                    )
                in_dd_throttle = bool(
                    self.dd_throttle_pct > 0.0
                    and (
                        dd_pct >= self.dd_throttle_pct
                        or (self.daily_loss_halt_usd and daily_drop_usd >= 0.50 * float(self.daily_loss_halt_usd))
                    )
                )
                if in_dd_throttle:
                    throttle_cap = max(5.0, round(self.per_trade_risk_usd * self.dd_throttle_scale, 2))
                    trade_cap_usd = round(min(trade_cap_usd, throttle_cap), 2)
                    target_usd = round(min(max(5.0, target_usd * self.dd_throttle_scale), trade_cap_usd), 2)
                    min_target_usd = round(min(max(5.0, self.min_trade_risk_usd * self.dd_throttle_scale), trade_cap_usd), 2)
                    self._log_throttled(
                        f"DDTHR:{cb}:{sym}", sym,
                        f"ADAPTIVE_DD_THROTTLE {sym}: dd={dd_pct:.2f}% drop=${daily_drop_usd:.2f} -> cap=${trade_cap_usd:.2f}",
                        {"dd_pct": dd_pct, "daily_drop_usd": daily_drop_usd, "cap_usd": trade_cap_usd},
                        now_ts, event_type="DD_THROTTLE",
                    )
                min_lot_cap_usd = float(trade_cap_usd)
                if self.allow_min_lot_fallback:
                    min_lot_cap_usd = min(float(self.min_lot_max_risk_usd), float(min_lot_headroom))
                    if float(equity_usd) > 0.0:
                        min_lot_cap_usd = min(min_lot_cap_usd, round(float(equity_usd) * 0.01, 2))
                    if self.daily_loss_halt_usd and float(self.daily_loss_halt_usd) > 0.0:
                        min_lot_cap_usd = min(min_lot_cap_usd, round(float(self.daily_loss_halt_usd) * 0.50, 2))
                    min_lot_cap_usd = round(max(0.01, min_lot_cap_usd), 2)
                lots, risk_usd = size_order(
                    mt5, info, order_entry, sizing_sl, is_buy,
                    target_usd=target_usd, cap_usd=trade_cap_usd,
                    stress=1.0,
                    min_target_usd=min_target_usd,
                    hard_cap_usd=self.per_trade_risk_usd,
                    allow_min_lot_fallback=self.allow_min_lot_fallback,
                    min_lot_cap_usd=min_lot_cap_usd,
                )
            except ValueError as exc:
                self._log_throttled(f"VETO:{msym}:{cb}", sym, f"LIVE_VETO {msym} {side}: {exc}", {"msym": msym, "err": str(exc)}, now_ts)
                actions.append({"sym": sym, "side": side, "status": f"VETO:{exc}"})
                continue

            daily_swap_usd = estimate_daily_adverse_swap_usd(info, float(lots), is_buy, mid_px)
            if self.max_daily_swap_risk_ratio > 0.0 and risk_usd > 0.0 and daily_swap_usd > self.max_daily_swap_risk_ratio * float(risk_usd):
                msg_sw = (
                    f"LIVE_VETO {msym} {side}: SWAP_COST ${daily_swap_usd:.2f}/day > "
                    f"{self.max_daily_swap_risk_ratio*100:.0f}% of ${risk_usd:.2f} risk"
                )
                self._log_throttled(
                    f"SWAP:{msym}:{cb}", sym, msg_sw,
                    {"msym": msym, "daily_swap_usd": round(daily_swap_usd, 2), "risk_usd": round(float(risk_usd), 2),
                     "max_ratio": self.max_daily_swap_risk_ratio},
                    now_ts, event_type="SWAP_VETO",
                )
                actions.append({"sym": sym, "msym": msym, "side": side, "status": f"SWAP_COST_VETO:{msym}(${daily_swap_usd:.2f}/d)"})
                continue

            otype = int(getattr(mt5, "ORDER_TYPE_BUY", 0) if is_buy else getattr(mt5, "ORDER_TYPE_SELL", 1))
            if hasattr(mt5, "order_calc_margin"):
                req_margin = float(mt5.order_calc_margin(otype, msym, float(lots), float(order_entry)) or 0.0)
                if not math.isfinite(req_margin) or req_margin <= 0.0:
                    self._log_throttled(f"MARG_UNKNOWN:{msym}:{cb}", sym, f"LIVE_SKIP_MARGIN_UNAVAILABLE {msym}",
                                        {"msym": msym}, now_ts, event_type="MARGIN_UNAVAILABLE")
                    actions.append({"sym": sym, "side": side, "status": "MARGIN_UNAVAILABLE"})
                    continue
                max_usable = max(0.0, avail_margin * 0.90)
                if req_margin > 0.0 and req_margin > max_usable:
                    vmin = float(info.volume_min)
                    unit_m = req_margin / max(float(lots), 1e-9)
                    d_min = Decimal(str(info.volume_min))
                    d_step = Decimal(str(info.volume_step))
                    d_raw = Decimal(str(max_usable)) / Decimal(str(max(unit_m, 1e-9)))
                    steps_n = int(((d_raw - d_min) / d_step).to_integral_value(rounding=ROUND_FLOOR)) if d_raw >= d_min else -1
                    max_lots = float(d_min + d_step * steps_n) if steps_n >= 0 else 0.0
                    if max_lots < vmin:
                        self._log_throttled(
                            f"MARG:{msym}:{cb}", sym,
                            f"LIVE_SKIP_MARGIN {msym}: need ${req_margin:.2f}, free ${avail_margin:.2f}",
                            {"msym": msym, "req_margin": round(req_margin, 2), "margin_free": round(avail_margin, 2)},
                            now_ts,
                        )
                        actions.append({"sym": sym, "side": side, "status": "INSUFFICIENT_FREE_MARGIN"})
                        continue
                    is_exact_vmin = bool(self.allow_min_lot_fallback and abs(max_lots - vmin) <= float(info.volume_step) * 1e-6)
                    try:
                        lots, risk_usd = size_order(
                            mt5, info, order_entry, sizing_sl, is_buy,
                            target_usd=target_usd, cap_usd=trade_cap_usd, lots=max_lots,
                            stress=1.0,
                            min_target_usd=None if is_exact_vmin else min_target_usd,
                            hard_cap_usd=self.per_trade_risk_usd,
                            allow_min_lot_fallback=is_exact_vmin,
                            min_lot_cap_usd=min_lot_cap_usd,
                        )
                    except ValueError as exc:
                        self._log_throttled(
                            f"MARG:{msym}:{cb}", sym,
                            f"LIVE_SKIP_MARGIN_MIN_RISK {msym}: {exc}",
                            {"msym": msym, "margin_free": round(avail_margin, 2), "err": str(exc)},
                            now_ts,
                        )
                        actions.append({"sym": sym, "side": side, "status": "MARGIN_BELOW_MIN_RISK"})
                        continue
                    req_margin = float(mt5.order_calc_margin(otype, msym, float(lots), float(order_entry)) or 0.0)
                    if not math.isfinite(req_margin) or not (0.0 < req_margin <= max_usable):
                        self._log_throttled(f"MARG_RECHECK:{msym}:{cb}", sym, f"LIVE_SKIP_MARGIN_RECHECK {msym}",
                                            {"msym": msym, "margin_free": avail_margin}, now_ts,
                                            event_type="MARGIN_UNAVAILABLE")
                        actions.append({"sym": sym, "side": side, "status": "MARGIN_RECHECK_FAILED"})
                        continue
            else:
                req_margin = 0.0

            # Final atomic check right before MT5 order_send under _exec_lock
            if not self.store.get_execution_enabled():
                actions.append({"sym": sym, "side": side, "status": "EXECUTION_DISABLED"})
                break
            if punched_per_bar.get(cb, 0) >= 3:
                actions.append({"sym": sym, "side": side, "status": "CLUSTER_CAP_3_REACHED"})
                continue

            # Scale entry slippage tolerance with the live spread: a fixed 35 points is
            # sub-tolerance on high-priced 2-digit symbols (BTCUSD.pi 1pt = $0.01).
            def _intent_payload() -> dict[str, Any]:
                return {
                    "confirmed_at": int(sig.get("confirmedAt") or (cb + 1800)),
                    "confirm_bar_at": cb, "token": idem, "sym": sym, "msym": msym, "side": side,
                    "setup_tag": sig_tag, "lots": float(lots), "entry": float(order_entry),
                    "logical_sl": float(logical_sl), "tp": float(live_tp), "tp_r": float(tp_r),
                    "risk_usd": float(risk_usd), "proxy_scale": round(proxy_scale, 6),
                    "closed_atr": float(sig.get("atr") or (sl_dist / 2.25 / proxy_scale)) * proxy_scale,
                    "m1_shelf_cleared": bool(m1_shelf_cleared),
                    "m1_sl_adjusted": bool(m1_sl_adjusted),
                }

            def _dispatch_gui() -> Any:
                gui_intents[t_key] = _intent_payload()
                self.store.set_kv("z2_gui_submit_intents", gui_intents)
                step_str = str(getattr(info, "volume_step", 0.01) or 0.01)
                vol_dec = len(step_str.rstrip("0").split(".")[1]) if "." in step_str and step_str.rstrip("0").split(".")[1] else 0
                gui_fn = self._gui_executor
                if gui_fn is None:
                    from .mt5_gui_executor import place_market_order_via_gui
                    gui_fn = place_market_order_via_gui
                return gui_fn(
                    symbol=msym,
                    side=side,
                    lots=float(lots),
                    sl=float(live_sl),
                    tp=float(live_tp),
                    comment=idem,
                    digits=int(digits),
                    vol_decimals=vol_dec,
                    expected_login=ACCOUNT_LOGIN,
                    mt5_mod=mt5,
                    pre_pos_tks=pre_pos_tks,
                )

            sent_via_gui = bool(use_gui)
            submit_ts_ms = int(time.time() * 1000)
            if sent_via_gui:
                res = _dispatch_gui()
            elif is_limit_entry:
                lim_otype = int(getattr(mt5, "ORDER_TYPE_BUY_LIMIT", 2) if is_buy else getattr(mt5, "ORDER_TYPE_SELL_LIMIT", 3))
                res = mt5.order_send({
                    "action": int(getattr(mt5, "TRADE_ACTION_PENDING", 5)),
                    "symbol": msym,
                    "volume": float(lots),
                    "type": lim_otype,
                    "price": float(order_entry),
                    "sl": float(live_sl),
                    "tp": float(live_tp),
                    "magic": ENGINE_MAGIC,
                    "comment": idem,
                    "type_time": int(getattr(mt5, "ORDER_TIME_SPECIFIED", 2)),
                    "expiration": expires_at + broker_tz_off,
                    "type_filling": int(getattr(mt5, "ORDER_FILLING_RETURN", 2)),
                })
            else:
                entry_dev_pts = min(2500, max(50, int(round(3.0 * live_spread / max(point, 1e-9)))))
                res = mt5.order_send({
                    "action": int(getattr(mt5, "TRADE_ACTION_DEAL", 1)),
                    "symbol": msym,
                    "volume": float(lots),
                    "type": otype,
                    "price": float(live_entry),
                    "sl": float(live_sl),
                    "tp": float(live_tp),
                    "deviation": int(entry_dev_pts),
                    "magic": ENGINE_MAGIC,
                    "comment": idem,
                    "type_time": int(getattr(mt5, "ORDER_TIME_GTC", 0)),
                    "type_filling": _pick_filling_mode(mt5, info),
                })
            rc_done = int(getattr(mt5, "TRADE_RETCODE_DONE", 10009))
            rc_placed = int(getattr(mt5, "TRADE_RETCODE_PLACED", 10008))
            api_rc = int(getattr(res, "retcode", -1) or -1) if res is not None else -1
            if (not sent_via_gui) and Z2_LIVE_EXEC_MODE != "api" and self.gui_fallback and (api_rc in (10026, 10027)):
                if is_limit_entry:
                    self._log_throttled(f"GUI_LIMIT_EXPIRY:{msym}:{cb}", sym, f"GUI_LIMIT_EXPIRY_UNAVAILABLE {msym}",
                                        {"msym": msym, "rc": api_rc}, now_ts, event_type="LIMIT_EXPIRY_UNAVAILABLE")
                    actions.append({"sym": sym, "side": side, "status": "LIMIT_EXPIRY_UNAVAILABLE"})
                    continue
                # The GUI cannot enforce the logical stop. Recheck the bracket and
                # size against the actual broker stop before changing execution route.
                try:
                    live_sl = exit_sl
                    sizing_sl = live_sl
                    gui_eff_r = max(0.0, abs(live_tp - order_entry) - live_spread) / max(abs(order_entry - live_sl) + eff_stop_spread, 1e-12)
                    if gui_eff_r < self.min_eff_r:
                        raise ValueError("broker-stop effective R below minimum")
                    gui_lots, gui_risk = size_order(
                        mt5, info, order_entry, live_sl, is_buy,
                        target_usd=target_usd, cap_usd=trade_cap_usd, stress=1.0,
                        min_target_usd=min_target_usd, hard_cap_usd=self.per_trade_risk_usd,
                        allow_min_lot_fallback=self.allow_min_lot_fallback, min_lot_cap_usd=min_lot_cap_usd,
                    )
                    if gui_lots > lots:
                        raise ValueError("broker-stop sizing exceeds lots approved for margin")
                    lots, risk_usd = gui_lots, gui_risk
                except ValueError as exc:
                    self._log_throttled(f"GUI_RISK:{msym}:{cb}", sym, f"GUI_FALLBACK_RISK_VETO {msym}: {exc}",
                                        {"msym": msym, "rc": api_rc}, now_ts, event_type="GUI_FALLBACK_RISK_VETO")
                    actions.append({"sym": sym, "side": side, "status": "GUI_FALLBACK_RISK_VETO"})
                    continue
                self._log_throttled(
                    f"GUIFB:{msym}:{cb}",
                    sym,
                    f"RUNTIME_GUI_F9_FALLBACK rc={api_rc} {msym}: dispatching via F9 GUI",
                    {"rc": api_rc, "msym": msym},
                    now_ts,
                    event_type="GUI_FALLBACK",
                )
                submit_ts_ms = int(time.time() * 1000)
                res = _dispatch_gui()
                sent_via_gui = True
            ack_ts_ms = int(getattr(res, "ack_ts_ms", 0) or 0) or int(time.time() * 1000)
            submit_ts_ms = int(getattr(res, "submit_ts_ms", 0) or 0) or submit_ts_ms
            submit_latency_ms = max(0, ack_ts_ms - submit_ts_ms)
            rc = int(getattr(res, "retcode", -1) or -1) if res is not None else -1
            if (not sent_via_gui) and rc in MT5_UNCERTAIN_RETCODES:
                # No usable broker answer (timeout / lost connection / no result): the order may
                # be live.  Quarantine the signal and reconcile by token instead of resending.
                api_intents[t_key] = _intent_payload()
                self.store.set_kv("z2_api_submit_intents", api_intents)
                self._log_throttled(f"API_UNKNOWN:{msym}:{cb}", sym, f"API_SUBMISSION_UNCONFIRMED rc={rc} {msym}",
                                    {"trade_key": t_key, "rc": rc, "token": idem}, now_ts,
                                    event_type="API_SUBMISSION_UNCONFIRMED")
                actions.append({"sym": sym, "side": side, "status": "API_SUBMISSION_UNCONFIRMED"})
                break
            rc_partial = int(getattr(mt5, "TRADE_RETCODE_DONE_PARTIAL", 10010))
            confirmed_id = int(getattr(res, "order", 0) or getattr(res, "position", 0) or getattr(res, "deal", 0) or 0)
            if sent_via_gui and (res is None or getattr(res, "submission_uncertain", False) or (rc in (rc_done, rc_placed) and confirmed_id <= 0)):
                self._log_throttled(f"GUI_UNKNOWN:{msym}:{cb}", sym, f"GUI_SUBMISSION_UNCONFIRMED {msym}",
                                    {"trade_key": t_key, "rc": rc}, now_ts, event_type="GUI_SUBMISSION_UNCONFIRMED")
                actions.append({"sym": sym, "side": side, "status": "GUI_SUBMISSION_UNCONFIRMED"})
                break
            if rc not in (rc_done, rc_placed, rc_partial):
                if sent_via_gui:
                    gui_intents.pop(t_key, None)
                    self.store.set_kv("z2_gui_submit_intents", gui_intents)
                self._log_throttled(f"SEND:{msym}:{cb}", sym, f"MT5_SEND_ERR rc={rc} {msym}: {getattr(res, 'comment', '')}", {"rc": rc, "msym": msym}, now_ts)
                actions.append({"sym": sym, "side": side, "status": f"MT5_SEND_ERR_{rc}"})
                continue

            filled_lots = float(getattr(res, "volume", 0.0) or 0.0)
            if rc == rc_partial and 0.0 < filled_lots < lots:
                risk_usd *= filled_lots / lots
                lots = filled_lots
            ord_tk = int(getattr(res, "order", 0) or 0)
            deal_tk = int(getattr(res, "deal", 0) or 0)
            is_placed_pending = (rc == rc_placed)
            pos_id = 0
            if not is_placed_pending:
                if deal_tk > 0 and hasattr(mt5, "history_deals_get"):
                    try:
                        dl_dt0 = datetime.fromtimestamp(max(0, now_ts - 600), tz=timezone.utc)
                        dl_dt1 = datetime.fromtimestamp(now_ts + 86400, tz=timezone.utc)
                        for hd in (mt5.history_deals_get(dl_dt0, dl_dt1) or []):
                            h_tk = int(getattr(hd, "ticket", 0) or 0)
                            if h_tk == deal_tk:
                                h_pid = int(getattr(hd, "position_id", 0) or 0)
                                if h_pid > 0:
                                    pos_id = h_pid
                                    break
                    except Exception:
                        pass
                if pos_id <= 0 and hasattr(mt5, "positions_get"):
                    for np in (mt5.positions_get() or []):
                        np_tk = int(getattr(np, "ticket", 0) or 0)
                        np_ident = int(getattr(np, "identifier", 0) or 0)
                        if (ord_tk > 0 and (np_ident == ord_tk or np_tk == ord_tk)) or (
                            np_tk > 0
                            and np_tk not in pre_pos_tks
                            and str(getattr(np, "symbol", "")) == msym
                            and int(getattr(np, "magic", 0) or 0) == (0 if sent_via_gui else ENGINE_MAGIC)
                            and int(getattr(np, "type", -1)) == int(otype)
                        ):
                            pos_id = np_tk
                            break
                if pos_id <= 0:
                    pos_id = ord_tk or deal_tk

            tk_id = pos_id if not is_placed_pending else ord_tk
            fill_px = float(getattr(res, "price", 0.0) or 0.0) or order_entry
            booked_risk_usd = float(risk_usd)
            if (not is_placed_pending) and abs(fill_px - order_entry) > 1e-12 and hasattr(mt5, "order_calc_profit"):
                try:
                    post_pnl = mt5.order_calc_profit(otype, msym, float(lots), float(fill_px), float(sizing_sl))
                    if post_pnl is not None and math.isfinite(float(post_pnl)) and float(post_pnl) < 0.0:
                        risk_usd = round(abs(float(post_pnl)), 2)
                except Exception:
                    pass
            fill_slippage_bps = round(
                (((fill_px - order_entry) if is_buy else (order_entry - fill_px)) / max(order_entry, 1e-12)) * 10000.0,
                2,
            )
            self.store.record_trade_entry(
                trade_key=t_key,
                mode="LIVE",
                sym=sym,
                mt5_symbol=msym,
                tf="30M",
                setup_type="30M_DUAL_Z2_SQZ",
                side=side,
                lots=float(lots),
                entry_price=fill_px,
                sl_price=logical_sl,
                tp_price=live_tp,
                risk_usd=float(risk_usd),
                expected_r=tp_r,
                opened_ts=now_ts,
                ticket=ord_tk or tk_id,
                position_id=None if is_placed_pending else pos_id,
                order_type="LIMIT" if is_placed_pending else "MARKET",
                trail_rule=f"Z2_RUNNER_{sig_tag}",
                closed_atr=float(sig.get("atr") or (sl_dist / 2.25 / proxy_scale)) * proxy_scale,
                opened_bar_cts=int(sig.get("confirmedAt") or (cb + 1800)),
                confirm_bar_at=cb,
                spike_at=int(sig.get("spikeAt") or 0) or None,
                z_score=float(sig["zScore"]) if sig.get("zScore") is not None else None,
                liq_usd=float(sig["liquidationUsd"]) if sig.get("liquidationUsd") is not None else None,
                fr_bps=float(sig["frBps"]) if sig.get("frBps") is not None else None,
                notes=f"z={sig.get('zScore')} liq=${float(sig.get('liquidationUsd') or 0):.0f} ps={proxy_scale:.6f}",
            )
            if sent_via_gui:
                gui_intents.pop(t_key, None)
                self.store.set_kv("z2_gui_submit_intents", gui_intents)
            if (not is_placed_pending) and pos_id > 0:
                pre_pos_tks.add(pos_id)
                entry_tick_msc = int(getattr(tick, "time_msc", 0) or 0) or (int(getattr(tick, "time", 0) or 0) * 1000)
                if entry_tick_msc > 0:
                    self._last_tick_msc[pos_id] = entry_tick_msc
                pos_trail[str(pos_id)] = {
                    "orig_sl": logical_sl,
                    "orig_logical_sl": logical_sl,
                    "logical_sl": logical_sl,
                    "server_sl": float(live_sl),
                    "sl_armed_tick_msc": entry_tick_msc,
                    "entry_spread": live_spread,
                    "entry_sp_bps": round(sp_bps, 2),
                    "sp_ceil_bps": round(sp_ceil, 2),
                    "proxy_scale": round(proxy_scale, 6),
                    "trailing": True,
                    "max_r": 0.0,
                    "best_px": fill_px,
                    "closed_atr": float(sig.get("atr") or (sl_dist / 2.25 / proxy_scale)) * proxy_scale,
                    "last_trail_cts": int(sig.get("confirmedAt") or (cb + 1800)),
                    "phase": "INITIAL",
                    "exec_method": "GUI_F9" if sent_via_gui else "MT5_API",
                    "symbol": msym,
                    "sym": sym,
                }
                trail_dirty = True

            if is_placed_pending and ord_tk > 0:
                pre_ord_tks.add(ord_tk)
            committed = round(committed + float(risk_usd), 2)
            placed_risk = round(placed_risk + float(risk_usd), 2)
            placed_legs.append({"symbol": msym, "sym": sym, "side": side, "risk_usd": round(float(risk_usd), 2), "sl_mode": "BID_LOGICAL"})
            avail_margin = max(0.0, avail_margin - req_margin)
            open_all_legs.add((msym, side))
            open_canon_legs.add((sym, side))
            factor_counts[bkt] = factor_counts.get(bkt, 0) + 1
            factor_risk[bkt] = round(factor_risk.get(bkt, 0.0) + float(risk_usd), 2)
            live_open_count += 1
            punched_per_bar[cb] = punched_per_bar.get(cb, 0) + 1
            act_status = "PENDING_PLACED" if is_placed_pending else "PLACED"
            is_min_lot_fb = bool(
                abs(float(lots) - float(info.volume_min)) <= float(info.volume_step) * 1e-6
                and (float(risk_usd) < min_target_usd - 1e-6 or float(risk_usd) > trade_cap_usd + 1e-6)
            )
            sizing_mode = "MIN_LOT_FALLBACK" if is_min_lot_fb else "BAND_15_20"
            self.store.append_log(
                "TRADE", "LIVE", "ENTRY",
                f"LIVE {sym} ({msym}) {side.upper()} {lots} lots @ {fill_px:.6g} bidSL={logical_sl:.6g} mt5SL={live_sl:.6g} TP={live_tp:.6g} risk=${risk_usd:.2f} [{sizing_mode}] ord={ord_tk} pos={pos_id} st={act_status}",
                sym=sym, tf="30M", setup_type="30M_DUAL_Z2_SQZ",
                payload={
                    "ticket": tk_id, "order_ticket": ord_tk, "position_id": pos_id,
                    "lots": float(lots), "entry": fill_px, "quoted_entry": float(order_entry),
                    "logical_sl": logical_sl, "sl": float(live_sl), "tp": live_tp,
                    "risk_usd": float(risk_usd), "booked_risk_usd": round(booked_risk_usd, 2),
                    "sizing_mode": sizing_mode, "exec_method": "GUI_F9" if sent_via_gui else "MT5_API",
                    "signal_confirmed_at": int(sig.get("confirmedAt") or (cb + 1800)),
                    "submit_ts_ms": submit_ts_ms, "ack_ts_ms": ack_ts_ms,
                    "submit_latency_ms": submit_latency_ms,
                    "bid_at_submit": bid_px, "ask_at_submit": ask_px,
                    "spread_bps_at_submit": round(sp_bps, 2),
                    "total_cost_sl_ratio": round(total_cost_sl_ratio, 4),
                    "daily_swap_usd": round(daily_swap_usd, 2),
                    "fill_slippage_bps": fill_slippage_bps,
                    "liq_source": str(sig.get("liqSource") or ""),
                    "bos_delay_bars": sig.get("bosDelayBars"),
                },
                ts=now_ts,
            )
            actions.append({"sym": sym, "msym": msym, "side": side, "lots": float(lots), "ticket": tk_id, "order_ticket": ord_tk, "position_id": pos_id, "logical_sl": logical_sl, "sl": float(live_sl), "risk_usd": float(risk_usd), "sizing_mode": sizing_mode, "status": act_status})

        if trail_dirty:
            self.store.set_kv("pos_trail", pos_trail)
        return actions, committed

    def step(
        self,
        *,
        signals: list[dict[str, Any]],
        closed_bars_by_sym: dict[str, dict[str, Any]],
        now_ts: int,
    ) -> dict[str, Any]:
        with self._exec_lock:
            exec_enabled = bool(self.store.get_execution_enabled())
            mt5_status, raw_eq, book_risk, margin_free, _m_lvl, pos_out, ord_out, deals = self.probe_and_snapshot_book(now_ts)
            acc_match = bool(mt5_status.get("account_match"))
            trade_allowed = bool(mt5_status.get("trade_allowed"))
            verified_eq = raw_eq if acc_match and raw_eq > 0.0 else 0.0

            def refresh_book(*, reconcile: bool = False) -> bool:
                nonlocal mt5_status, raw_eq, book_risk, margin_free, pos_out, ord_out, deals, acc_match, verified_eq
                mt5_status, raw_eq, book_risk, margin_free, _, pos_out, ord_out, deals = self.probe_and_snapshot_book(now_ts)
                acc_match = bool(mt5_status.get("account_match"))
                verified_eq = raw_eq if acc_match and raw_eq > 0.0 else 0.0
                if not acc_match:
                    self._log_throttled("BOOK_REFRESH", "BOOK", str(mt5_status.get("reason")), mt5_status,
                                        now_ts, event_type="INTERLOCK")
                    return False
                if reconcile:
                    self.store.update_open_marks(mt5_positions=pos_out, mt5_orders=ord_out,
                                                 mt5_deals=deals, mt5_verified=True, now_ts=now_ts,
                                                 mt5_status=mt5_status)
                return True

            dd_halted = False
            daily_drop = 0.0
            brk_dd_pct = 0.0
            brk_advisory: str | None = None
            if hasattr(self.store, "check_and_enforce_breakers"):
                exec_enabled, _brk = self.store.check_and_enforce_breakers(
                    verified_eq,
                    now_ts=now_ts,
                    dd_limit_pct=self.dd_limit_pct,
                    auto_disarm=self.auto_disarm_breakers,
                    daily_loss_cap_usd=self.daily_loss_halt_usd,
                    day_start_eq_override=(mt5_status.get("implied_day_start_bal") if acc_match else None),
                )
                brk_st = (self.store.get_kv("breaker_state", {}) or {}) if hasattr(self.store, "get_kv") else {}
                daily_drop = float(brk_st.get("daily_drop_usd") or 0.0)
                brk_dd_pct = float(brk_st.get("dd_pct") or 0.0)
                brk_advisory = str(_brk or brk_st.get("advisory") or brk_st.get("tripped") or "") or None
                if bool(brk_st.get("daily_halted")) or (brk_advisory and brk_advisory.startswith("DAILY_LOSS_HALT")):
                    dd_halted = True
                    self._log_throttled(
                        f"DDHALT:{now_ts // 86400}", "BOOK",
                        f"LIVE_ENTRY_HALTED ({brk_advisory}): keeping stops monitored; pausing new entries.",
                        {"reason": brk_advisory, "equity": verified_eq},
                        now_ts, event_type="DAILY_DD_ENTRY_HALT",
                    )

            trail_edits: list[dict[str, Any]] = []
            actions: list[dict[str, Any]] = []

            if acc_match:
                self.store.update_open_marks(
                    mt5_positions=pos_out,
                    mt5_orders=ord_out,
                    mt5_deals=deals,
                    mt5_verified=True,
                    now_ts=now_ts,
                    mt5_status=mt5_status,
                )

            if acc_match and self._seed_trails_from_ledger(pos_out, now_ts):
                refresh_book()
            pending_cancels: list[dict[str, Any]] = []
            engine_pending = bool(acc_match and any(_is_engine_order(o) for o in ord_out))
            has_open_tracked = bool(pos_out or engine_pending or self.store.get_kv("pos_trail", {}))
            force_gui = bool(acc_match and Z2_LIVE_EXEC_MODE == "gui")
            gui_allowed = bool(self.gui_fallback and Z2_LIVE_EXEC_MODE != "api")
            gui_mode = bool(acc_match and (((not trade_allowed) and gui_allowed) or force_gui))
            if (exec_enabled or has_open_tracked) and (not acc_match or (not trade_allowed and not gui_allowed and not force_gui)):
                self._last_sl_monitor["active"] = False
                msg_lk = f"LIVE SAFE HALT: {mt5_status.get('reason')}"
                if msg_lk != self._last_interlock_msg:
                    self._last_interlock_msg = msg_lk
                    self.store.append_log("WARN", "LIVE", "INTERLOCK", msg_lk, payload=mt5_status, ts=now_ts)
            elif gui_mode and (exec_enabled or has_open_tracked):
                self._last_sl_monitor["active"] = False
                self._last_sl_monitor["last_error"] = "GUI_F9_MODE: broker SL/TP active + read-only trail telemetry"
                msg_lk = f"GUI F9 ACTIVE (#{mt5_status.get('login')}): routing entries via F9 GUI with broker SL+TP"
                if msg_lk != self._last_interlock_msg:
                    self._last_interlock_msg = msg_lk
                    self.store.append_log("INFO", "LIVE", "GUI_FALLBACK", msg_lk, payload=mt5_status, ts=now_ts)
                mt5 = self._ensure_mt5()
                if has_open_tracked:
                    trail_edits = self._track_gui_position_states(mt5, closed_bars_by_sym, pos_out, now_ts)
                if engine_pending:
                    self._cancel_invalid_pending_orders(
                        mt5, signals, ord_out, now_ts, exec_enabled=exec_enabled, dd_halted=dd_halted, can_cancel=False,
                    )
                if exec_enabled and signals and not dd_halted and mt5_status.get("book_risk_verified", True):
                    actions, book_risk = self._execute_fresh_signals(
                        mt5, signals, pos_out, book_risk, margin_free, now_ts, use_gui=True, ord_out=ord_out, equity_usd=verified_eq,
                        deals=deals, daily_drop_usd=daily_drop, dd_pct=brk_dd_pct,
                    )
                if actions or trail_edits:
                    refresh_book(reconcile=True)
            elif acc_match and trade_allowed and (exec_enabled or has_open_tracked):
                self._last_interlock_msg = ""
                mt5 = self._ensure_mt5()
                if self._adopt_server_sls_to_logical(mt5, pos_out, now_ts):
                    refresh_book()
                closed_logical = self.monitor_logical_stops(now_ts, mt5=mt5, pos_out=pos_out) if acc_match else []
                if closed_logical:
                    refresh_book(reconcile=True)
                if acc_match:
                    trail_edits = self._manage_trailing_stops(mt5, closed_bars_by_sym, pos_out, now_ts)
                if acc_match and engine_pending:
                    pending_cancels = self._cancel_invalid_pending_orders(
                        mt5, signals, ord_out, now_ts, exec_enabled=exec_enabled, dd_halted=dd_halted,
                    )
                if acc_match and exec_enabled and not dd_halted and signals:
                    if refresh_book() and mt5_status.get("trade_allowed") and mt5_status.get("book_risk_verified", True):
                        actions, book_risk = self._execute_fresh_signals(
                            mt5, signals, pos_out, book_risk, margin_free, now_ts, ord_out=ord_out, equity_usd=verified_eq,
                            deals=deals, daily_drop_usd=daily_drop, dd_pct=brk_dd_pct,
                        )
                if actions or trail_edits or pending_cancels:
                    refresh_book(reconcile=True)
                self._last_sl_monitor["tracked_positions"] = sum(
                    1 for p in pos_out if float(p.get("logical_sl") or 0.0) > 0.0
                )
            else:
                self._last_sl_monitor["active"] = False

            if acc_match:
                pos_trail = dict(self.store.get_kv("pos_trail", {}) or {})
                open_tks = {str(p.get("ticket")) for p in pos_out if p.get("ticket")}
                stale_tks = [k for k in pos_trail.keys() if k not in open_tks]
                if stale_tks:
                    for sk in stale_tks:
                        pos_trail.pop(sk, None)
                        try:
                            self._last_tick_msc.pop(int(sk), None)
                        except ValueError:
                            pass
                    self.store.set_kv("pos_trail", pos_trail)

            return {
                "mode": "LIVE" if exec_enabled else "DRY",
                "execution_enabled": exec_enabled,
                "mt5_status": mt5_status,
                "equity_usd": verified_eq,
                "book_risk_usd": book_risk,
                "max_book_risk_usd": self.max_book_risk_usd,
                "min_trade_risk_usd": self.min_trade_risk_usd,
                "per_trade_risk_usd": self.per_trade_risk_usd,
                "allow_min_lot_fallback": self.allow_min_lot_fallback,
                "min_lot_max_risk_usd": self.min_lot_max_risk_usd,
                "max_open_positions": self.max_open_positions,
                "dd_limit_pct": self.dd_limit_pct,
                "dd_halted": dd_halted,
                "breaker_advisory": brk_advisory,
                "spread_gate": {
                    "enabled": True,
                    "max_sl_ratio": round(self.max_spread_sl_ratio, 3),
                    "max_total_cost_sl_ratio": round(self.max_total_cost_sl_ratio, 3),
                    "max_daily_swap_risk_ratio": round(self.max_daily_swap_risk_ratio, 3),
                    "max_atr_pct": round(self.max_atr_pct, 4),
                    "vol_regime_sizing": self.vol_regime_sizing,
                    "block_oi_flush_exhausted": self.block_oi_flush_exhausted,
                    "max_ema233_atr": round(self.max_ema233_atr, 1),
                    "crypto_vpin_markov_gate": self.crypto_vpin_markov_gate,
                    "min_eff_r": round(self.min_eff_r, 2),
                    "factor_bucket_max_pos": self.factor_bucket_max_pos,
                    "factor_bucket_max_risk_usd": self.factor_bucket_max_risk_usd,
                    "corr_cap_rho": self.corr_cap_rho,
                    "corr_cluster_max_risk_usd": self.corr_cluster_max_risk_usd,
                    "corr_cluster_max_legs": self.corr_cluster_max_legs,
                    "corr_split_mode": self.corr_split_mode,
                    "dd_throttle_pct": self.dd_throttle_pct,
                    "dd_throttle_scale": self.dd_throttle_scale,
                    "daily_loss_halt_usd": self.daily_loss_halt_usd,
                    "fx_ceiling_bps": Z2_LIVE_FX_SPREAD_CEILING_BPS,
                    "default_ceiling_bps": self.default_max_spread_bps,
                    "ceilings_bps": dict(Z2_LIVE_SPREAD_CEILING_BPS),
                },
                "sl_monitor": self.get_sl_monitor_status(),
                "open_positions": pos_out,
                "pending_orders": ord_out,
                "pending_cancels": pending_cancels,
                "trail_edits": trail_edits,
                "recent_actions": actions,
            }

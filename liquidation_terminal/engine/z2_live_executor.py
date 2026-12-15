"""Live Blueberry MT5 (#5132026) execution & monotonic runner trailing-SL bridge for 30M Z2+BOS."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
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
Z2_LIVE_PER_TRADE_MIN_RISK_USD = 25.0
Z2_LIVE_PER_TRADE_RISK_USD = 30.0
Z2_LIVE_MAX_OPEN_POSITIONS = 4
Z2_LIVE_MAX_BOOK_RISK_USD = 120.0
Z2_LIVE_SIGNAL_MAX_AGE_SEC = 900
Z2_LIVE_DD_LIMIT_PCT = 3.5
Z2_LIVE_FX_SPREAD_CEILING_BPS = 5.0
Z2_LIVE_DEFAULT_SPREAD_CEILING_BPS = 35.0
Z2_LIVE_SPREAD_CEILING_BPS: dict[str, float] = {
    "BTC": 10.0,
    "ETH": 30.0,
    "SOL": 35.0,
    "XRP": 35.0,
    "HYPE": 35.0,
    "DASH": 25.0,
    "YFI": 30.0,
    "AAVE": 35.0,
    "BCH": 35.0,
    "XMR": 25.0,
    "XAU": 8.0,
    "GAUUSD": 8.0,
    "XAG": 25.0,
    "CL": 30.0,
    "BZ": 20.0,
    "UKBRENT": 20.0,
    "COPPER": 30.0,
    "XPT": 30.0,
    "XPD": 30.0,
    "SPY": 8.0,
    "SP500": 8.0,
    "SPX500": 8.0,
    "QQQ": 8.0,
    "NAS100": 8.0,
    "NDX100": 8.0,
    "IWM": 10.0,
    "US2000": 10.0,
    "GER40": 8.0,
    "UK100": 8.0,
    "AU200": 8.0,
    "FR40": 8.0,
    "STOXX50": 8.0,
    "SWISS20": 8.0,
    "NETH25": 8.0,
    "CHINA50": 15.0,
    "DJ30": 8.0,
    "HK50": 15.0,
    "JP225": 10.0,
    "USDCNH": 5.0,
}

# Equity-index ETFs & oz->1g Gold proxies whose signals execute on scaled Blueberry MT5 CFDs.
_SCALED_MT5_PROXY_SYMS = frozenset({"SPY", "QQQ", "IWM", "XAU"})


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
    "SP500": ("SP500.p", "US500.p", "SPX500.p", "SP500", "US500"),
    "SPX500": ("SP500.p", "SPX500.p", "US500.p", "SPX500"),
    "SPY": ("SP500.p", "US500.p", "SPX500.p", "US500", "SPX500", "SPY"),
    "NAS100": ("NAS100.p", "NDX100.p", "USTEC.p", "NAS100"),
    "NDX100": ("NAS100.p", "NDX100.p", "USTEC.p", "NDX100"),
    "QQQ": ("NAS100.p", "NDX100.p", "USTEC.p", "NAS100", "USTEC", "NDX100", "QQQ"),
    "US2000": ("US2000.p", "US2000"),
    "IWM": ("US2000.p", "US2000", "IWM"),
    "GER40": ("GER40.p", "GER40"),
    "UK100": ("UK100.p", "UK100"),
    "AU200": ("AU200.p", "AU200"),
    "FR40": ("FR40.p", "FR40"),
    "STOXX50": ("STOXX50.p", "STOXX50"),
    "SWISS20": ("SWISS20.p", "SWISS20"),
    "NETH25": ("NETH25.p", "NETH25"),
    "CHINA50": ("CHINA50.p", "CHINA50"),
    "DJ30": ("DJ30.p", "US30.p", "DJ30"),
    "HK50": ("HK50.p", "HK50"),
    "JP225": ("JP225.p", "JP225"),
    "USDCNH": ("USDCNH.pi", "USDCNH.p", "USDCNH"),
}


def compute_spread_safe_server_sl(
    side: str | int,
    logical_sl: float,
    live_spread: float,
    sl_dist: float,
    digits: int,
) -> float:
    """Compute server-side catastrophic MT5 SL cushioned outside normal spread noise.

    Keeps a mandatory server-side bracket on MT5 at all times while preventing Ask/Bid spread
    spikes from prematurely kicking out positions whose actual chart price (Bid) never hit `logical_sl`.
    """
    is_buy = side == 1 or str(side).lower() in ("long", "buy")
    sp = max(0.0, float(live_spread or 0.0))
    dist = max(0.0, float(sl_dist or 0.0))
    shield = min(0.65 * dist, max(2.5 * sp, 0.10 * dist))
    if shield <= 0.0:
        return round(float(logical_sl), int(digits))
    srv = (float(logical_sl) - shield) if is_buy else (float(logical_sl) + shield)
    return round(srv, int(digits))


def _detect_broker_clock_offset_sec(
    mt5_mod: Any,
    now_ts: int,
    sample_syms: tuple[str, ...] = (),
) -> int:
    """Infer integer-hour MT5 broker server clock offset (e.g. +7200s for EET UTC+2)."""
    probes: list[str] = ["BTCUSD.pi", "EURUSD.pi", "ETHUSD.pi", "AUDUSD.pi", "NZDUSD.pi", "USDCHF.pi", "SP500.p", "NAS100.p", "XAUUSD.pi"]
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
    runner_trigger_r: float = 2.75,
    runner_floor_r: float = 1.50,
    runner_atr_mult: float = 1.50,
) -> tuple[float, float, float, str]:
    """Late-stage monotonic trailing stop calibrated for 3.5R Z2+BOS expectancy.

    Holds the initial structural stop intact past +1.25R pullbacks (which occur in ~49.5% of Z2
    trades per Z2_Audit_Report), then monotonically locks +0.35R at +2.00R MFE and >= +1.50R /
    1.50 ATR Chandelier at +2.75R MFE. Never moves SL away from profit.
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
    phase = f"BE_+{be_lock_r:.2f}R"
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
    """Manages MT5 #5132026 telemetry, $25-$30/trade auto-punching, spread gate, optional/uncapped position limits, and monotonic trailing SL."""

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
    ) -> None:
        self.store = store
        self._mt5_override = mt5_mod
        self.per_trade_risk_usd = min(float(per_trade_risk_usd), float(HARD_CAP_USD))
        if min_trade_risk_usd is None:
            raw_min = Z2_LIVE_PER_TRADE_MIN_RISK_USD if abs(self.per_trade_risk_usd - Z2_LIVE_PER_TRADE_RISK_USD) < 1e-9 else self.per_trade_risk_usd
        else:
            raw_min = float(min_trade_risk_usd)
        self.min_trade_risk_usd = max(1.0, min(raw_min, self.per_trade_risk_usd))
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
        if str(sig.get("setupTag") or "Z2").upper().strip() == "SQZ":
            raw_target = 0.5 * (lo + hi)
        else:
            z_abs = abs(float(sig.get("zScore") or 0.0))
            t = max(0.0, min(1.0, (z_abs - 2.0) / 1.5))
            raw_target = lo + t * (hi - lo)
        return round(min(raw_target, float(headroom), hi), 2)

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
                trade_allowed = bool(getattr(ti, "trade_allowed", False)) if ti is not None else False
                acc_ok = (login == ACCOUNT_LOGIN) and (currency == "USD")
                reason = (
                    "READY"
                    if (acc_ok and trade_allowed)
                    else ("ALGO_TRADING_OFF" if acc_ok else f"WRONG_ACCOUNT(#{login}!=#{ACCOUNT_LOGIN})")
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
                    "trade_allowed": trade_allowed,
                    "account_match": acc_ok,
                    "reason": reason,
                })
                if not acc_ok:
                    return status, 0.0, 0.0, 0.0, 0.0, [], [], []

                pos_trail = dict(self.store.get_kv("pos_trail", {}) or {})
                tot_risk = 0.0
                pos_out: list[dict[str, Any]] = []
                for p in (mt5.positions_get() or []):
                    sl = float(getattr(p, "sl", 0.0) or 0.0)
                    tk_p = int(p.ticket)
                    tr_meta = pos_trail.get(str(tk_p)) or {}
                    magic_v = int(getattr(p, "magic", 0) or 0)
                    logical_v = float(tr_meta.get("logical_sl") or 0.0)
                    effective_sl = logical_v if logical_v > 0.0 else sl
                    loss = 0.0
                    if effective_sl > 0.0:
                        ot = mt5.ORDER_TYPE_SELL if int(p.type) == 1 else mt5.ORDER_TYPE_BUY
                        pnl = mt5.order_calc_profit(ot, p.symbol, float(p.volume), float(p.price_open), effective_sl)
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
                        "sl_phase": str(tr_meta.get("phase") or ("INITIAL" if magic_v == ENGINE_MAGIC else "MANUAL")),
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
                for o in (mt5.orders_get() or []):
                    sl = float(getattr(o, "sl", 0.0) or 0.0)
                    vol = float(getattr(o, "volume_current", 0.0) or getattr(o, "volume_initial", 0.0) or 0.0)
                    loss = 0.0
                    if sl > 0 and vol > 0:
                        ot = mt5.ORDER_TYPE_SELL if int(o.type) in (1, 3, 5, 7) else mt5.ORDER_TYPE_BUY
                        pnl = mt5.order_calc_profit(ot, o.symbol, vol, float(o.price_open), sl)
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
                    deals = list(mt5.history_deals_get(dt_from, dt_to) or [])
                pos_sum_flt = round(sum(float(x.get("pnl") or 0.0) for x in pos_out), 2)
                mt5_open_flt = acc_flt if (pos_out or abs(acc_flt) > 1e-9) else pos_sum_flt
                if pos_out and abs(acc_flt) <= 1e-9 and abs(pos_sum_flt) > 1e-9:
                    mt5_open_flt = pos_sum_flt
                def _is_closed_trade_deal(d_obj: Any) -> bool:
                    e_val = getattr(d_obj, "entry", None)
                    t_val = getattr(d_obj, "type", None)
                    return (
                        e_val is not None
                        and t_val is not None
                        and int(e_val) == 1
                        and int(t_val) in (0, 1)
                    )

                mt5_closed_net = round(
                    sum(
                        float(getattr(d, "profit", 0.0) or 0.0)
                        + float(getattr(d, "commission", 0.0) or 0.0)
                        + float(getattr(d, "swap", 0.0) or 0.0)
                        for d in deals
                        if _is_closed_trade_deal(d)
                    ),
                    2,
                )
                status.update({
                    "floating_profit": mt5_open_flt,
                    "closed_pnl": mt5_closed_net,
                    "total_net_pnl": round(mt5_closed_net + mt5_open_flt, 2),
                    "open_count": len(pos_out),
                })
                return status, eq, round(tot_risk, 2), mf, round(margin_lvl, 2), pos_out, ord_out, deals
            except Exception as exc:
                status["reason"] = f"MT5_OFFLINE:{exc}"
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
        for p_rec in pos_out:
            tk = int(p_rec.get("ticket") or 0)
            srv_sl = float(p_rec.get("sl") or 0.0)
            if tk <= 0 or srv_sl <= 0.0:
                continue
            cur_tp = float(p_rec.get("tp") or 0.0)
            msym = str(p_rec.get("symbol") or "")
            sym = str(p_rec.get("sym") or _canonical_sym_from_mt5(msym)).upper()
            magic_v = int(p_rec.get("magic") or 0)
            rec = dict(pos_trail.get(str(tk)) or {})
            existing_logical = float(rec.get("logical_sl") or 0.0)
            existing_server = float(rec.get("server_sl") or 0.0)
            is_engine = magic_v == ENGINE_MAGIC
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
                str(p_rec.get("side") or "long"), target_logical, live_sp, adopt_dist, digits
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
                if ti is None or not bool(getattr(ti, "trade_allowed", False)):
                    self._last_sl_monitor["active"] = False
                    return []
            except Exception as exc:
                self._last_sl_monitor["active"] = False
                self._last_sl_monitor["last_error"] = str(exc)
                return []

            pos_trail = dict(self.store.get_kv("pos_trail", {}) or {})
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
                for p in (mt5_m.positions_get() or [])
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
            if int(p_rec.get("magic", 0) or 0) != ENGINE_MAGIC:
                continue
            tk = int(p_rec["ticket"])
            rec = dict(pos_trail.get(str(tk)) or {})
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
            srv_expected_cur = (
                compute_spread_safe_server_sl(side, cur_logical_sl, live_sp, abs(entry - orig_logical_sl), digits)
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
                    side, entry, orig_logical_sl, cur_logical_sl, best_px, closed_atr, fav_px, max_r_seen=prev_max_r
                )
                new_logical_sl = round(new_logical_raw, digits)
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
                    side, new_logical_sl, live_sp, abs(entry - orig_logical_sl), digits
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
                srv_sl_raw = compute_spread_safe_server_sl(side, new_logical_sl, live_sp, abs(entry - orig_logical_sl), digits)
                new_sl = min(cur_sl, srv_sl_raw) if is_short else max(cur_sl, srv_sl_raw)
            else:
                new_sl = new_logical_sl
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

    def _execute_fresh_signals(
        self,
        mt5: Any,
        signals: list[dict[str, Any]],
        pos_out: list[dict[str, Any]],
        book_risk: float,
        margin_free: float,
        now_ts: int,
    ) -> tuple[list[dict[str, Any]], float]:
        actions: list[dict[str, Any]] = []
        committed = float(book_risk)
        avail_margin = float(margin_free)
        pos_trail = dict(self.store.get_kv("pos_trail", {}) or {})
        trail_dirty = False

        open_engine_legs = {
            (str(p.get("symbol") or ""), str(p.get("side") or "").lower())
            for p in pos_out
            if int(p.get("magic", 0) or 0) == ENGINE_MAGIC
        }
        pre_pos_tks = {int(p.get("ticket") or 0) for p in pos_out if p.get("ticket")}
        live_open_count = len(pos_out)

        fresh = [
            s for s in signals
            if str(s.get("tradeStatus") or "RUNNING").upper() == "RUNNING"
            and int(s.get("confirmBarAt") or 0) > 0
            and 0 <= (now_ts - int(s.get("confirmedAt") or (int(s["confirmBarAt"]) + 1800))) <= self.signal_max_age_sec
        ]
        # Punch priority mirrors the store's Patch-0003 cluster admission: Z2 tag first
        # (SQZ z-scores are ATRp*100 pseudo-z and must never outrank a real liquidation
        # Z), then |z| DESC, then liq_usd DESC.
        fresh.sort(key=lambda s: (
            0 if str(s.get("setupTag") or "Z2").upper().strip() == "Z2" else 1,
            -abs(float(s.get("zScore") or 0.0)),
            -float(s.get("liquidationUsd") or 0.0),
            str(s.get("sym") or ""),
        ))
        punched_per_bar: dict[int, int] = (
            dict(self.store.get_punched_cluster_counts_live())
            if hasattr(self.store, "get_punched_cluster_counts_live")
            else {}
        )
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
            t_key = f"LIVE:{sym}:30M:30M_DUAL_Z2_SQZ:{sig_tag}:{side}:{cb}"

            with self.store._lock:
                exists = self.store._conn.execute("SELECT 1 FROM trades WHERE trade_key = ?", (t_key,)).fetchone()
            if exists:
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
            else:
                headroom = round(self.per_trade_risk_usd, 2)

            msym = _resolve_mt5_symbol(mt5, sym)
            if (msym, side) in open_engine_legs:
                continue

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

            info = mt5.symbol_info(msym)
            tick = mt5.symbol_info_tick(msym)
            if info is None or tick is None or float(getattr(tick, "bid", 0.0) or 0.0) <= 0 or float(getattr(tick, "ask", 0.0) or 0.0) <= 0:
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

            digits = int(getattr(info, "digits", 2) or 2)
            point = float(getattr(info, "point", 10 ** (-digits)) or 10 ** (-digits))
            live_entry = round(float(tick.ask if is_buy else tick.bid), digits)
            confirm_close = float(sig.get("confirmClose") or live_entry)
            sig_sl = float(sig.get("sl") or 0.0)
            sl_dist = abs(confirm_close - sig_sl)
            if sl_dist <= 0:
                continue
            proxy_scale = 1.0
            drift_ref = confirm_close
            if sym in _SCALED_MT5_PROXY_SYMS and confirm_close > 0.0:
                ratio = live_entry / confirm_close
                if abs(ratio - 1.0) > 0.25:
                    if not (0.01 <= ratio <= 100.0):
                        continue
                    proxy_scale = ratio
                    sl_dist = sl_dist * proxy_scale
                    drift_ref = 0.0
                    if hasattr(mt5, "copy_rates_from_pos"):
                        try:
                            m_rates = mt5.copy_rates_from_pos(msym, int(getattr(mt5, "TIMEFRAME_M30", 30)), 0, 8)
                        except Exception:
                            m_rates = None
                        if m_rates is not None and len(m_rates) >= 2:
                            target_bar_ts = cb + broker_tz_off
                            last_r_t = int(m_rates[-1]["time"])
                            closed_rates = (
                                list(m_rates)
                                if last_r_t + 1800 <= now_ts + broker_tz_off
                                else list(m_rates[:-1])
                            )
                            m_match = next(
                                (float(r["close"]) for r in closed_rates if int(r["time"]) == target_bar_ts),
                                None,
                            )
                            if m_match and m_match > 0.0:
                                drift_ref = m_match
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
            if abs(live_entry - drift_ref) > 0.75 * sl_dist:
                self._log_throttled(f"DRIFT:{msym}:{cb}", sym, f"LIVE_SKIP_DRIFT {msym} live={live_entry} close={drift_ref:.{digits}f}", {"msym": msym}, now_ts)
                actions.append({"sym": sym, "side": side, "status": "ENTRY_DRIFT_VETO"})
                continue

            bid_px = float(tick.bid)
            ask_px = float(tick.ask)
            live_spread = max(0.0, ask_px - bid_px)
            mid_px = 0.5 * (bid_px + ask_px)
            sp_bps = ((ask_px - bid_px) / mid_px * 10000.0) if (mid_px > 0.0 and ask_px >= bid_px) else 99999.0
            sp_ceil = self.spread_ceiling_bps(sym)

            tp_r = max(2.01, float(sig.get("tpRMult") or 3.5))
            logical_sl = round((live_entry - sl_dist) if is_buy else (live_entry + sl_dist), digits)
            # Catastrophic broker-side SL cushioned far beyond the tight logical Bid-SL
            # (shield = min(0.65R, max(2.5x live spread, 0.10R))): bounds the loss if the
            # 500ms tick watcher, the terminal process, or the algo-trading link dies,
            # while staying outside normal spread noise so the terminal logical SL governs.
            live_sl = compute_spread_safe_server_sl(side, logical_sl, live_spread, sl_dist, digits)
            live_tp = round((live_entry + tp_r * sl_dist) if is_buy else (live_entry - tp_r * sl_dist), digits)
            stops_lvl = float(getattr(info, "trade_stops_level", 0) or 0) * point
            if abs(live_entry - logical_sl) <= stops_lvl or abs(live_tp - live_entry) <= stops_lvl:
                self._log_throttled(f"STOPS:{msym}:{cb}", sym, f"LIVE_SKIP_STOPS_LEVEL {msym}", {"msym": msym}, now_ts)
                continue

            try:
                validate_bracket(live_entry, logical_sl, live_tp, is_buy, bid_px, ask_px)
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
                target_usd = self._target_risk_usd(sig, headroom)
                trade_cap_usd = round(min(self.per_trade_risk_usd, headroom), 2)
                min_target_usd = round(min(self.min_trade_risk_usd, trade_cap_usd), 2)
                lots, risk_usd = size_order(
                    mt5, info, live_entry, logical_sl, is_buy,
                    target_usd=target_usd, cap_usd=trade_cap_usd,
                    stress=1.0,
                    min_target_usd=min_target_usd,
                    hard_cap_usd=self.per_trade_risk_usd,
                )
            except ValueError as exc:
                self._log_throttled(f"VETO:{msym}:{cb}", sym, f"LIVE_VETO {msym} {side}: {exc}", {"msym": msym, "err": str(exc)}, now_ts)
                actions.append({"sym": sym, "side": side, "status": f"VETO:{exc}"})
                continue

            otype = int(getattr(mt5, "ORDER_TYPE_BUY", 0) if is_buy else getattr(mt5, "ORDER_TYPE_SELL", 1))
            if hasattr(mt5, "order_calc_margin"):
                req_margin = float(mt5.order_calc_margin(otype, msym, float(lots), float(live_entry)) or 0.0)
                max_usable = max(0.0, avail_margin * 0.90)
                if req_margin > 0.0 and req_margin > max_usable:
                    from decimal import Decimal, ROUND_FLOOR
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
                    try:
                        lots, risk_usd = size_order(
                            mt5, info, live_entry, logical_sl, is_buy,
                            target_usd=target_usd, cap_usd=trade_cap_usd, lots=max_lots,
                            stress=1.0,
                            min_target_usd=min_target_usd,
                            hard_cap_usd=self.per_trade_risk_usd,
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
                    req_margin = float(mt5.order_calc_margin(otype, msym, float(lots), float(live_entry)) or 0.0)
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
                "comment": Z2_LIVE_COMMENT,
                "type_time": int(getattr(mt5, "ORDER_TIME_GTC", 0)),
                "type_filling": _pick_filling_mode(mt5, info),
            })
            rc = int(getattr(res, "retcode", -1) or -1) if res is not None else -1
            rc_done = int(getattr(mt5, "TRADE_RETCODE_DONE", 10009))
            rc_placed = int(getattr(mt5, "TRADE_RETCODE_PLACED", 10008))
            if rc not in (rc_done, rc_placed):
                self._log_throttled(f"SEND:{msym}:{cb}", sym, f"MT5_SEND_ERR rc={rc} {msym}: {getattr(res, 'comment', '')}", {"rc": rc, "msym": msym}, now_ts)
                actions.append({"sym": sym, "side": side, "status": f"MT5_SEND_ERR_{rc}"})
                continue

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
                            and int(getattr(np, "magic", 0) or 0) == ENGINE_MAGIC
                            and int(getattr(np, "type", -1)) == int(otype)
                        ):
                            pos_id = np_tk
                            break
                if pos_id <= 0:
                    pos_id = ord_tk or deal_tk

            tk_id = pos_id if not is_placed_pending else ord_tk
            fill_px = float(getattr(res, "price", 0.0) or 0.0) or live_entry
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
                notes=f"z={sig.get('zScore')} liq=${float(sig.get('liquidationUsd') or 0):.0f}",
            )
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
                    "symbol": msym,
                    "sym": sym,
                }
                trail_dirty = True

            committed = round(committed + float(risk_usd), 2)
            avail_margin = max(0.0, avail_margin - req_margin)
            open_engine_legs.add((msym, side))
            live_open_count += 1
            punched_per_bar[cb] = punched_per_bar.get(cb, 0) + 1
            act_status = "PENDING_PLACED" if is_placed_pending else "PLACED"
            self.store.append_log(
                "TRADE", "LIVE", "ENTRY",
                f"LIVE {sym} ({msym}) {side.upper()} {lots} lots @ {fill_px:.6g} bidSL={logical_sl:.6g} mt5SL={live_sl:.6g} TP={live_tp:.6g} risk=${risk_usd:.2f} ord={ord_tk} pos={pos_id} st={act_status}",
                sym=sym, tf="30M", setup_type="30M_DUAL_Z2_SQZ",
                payload={"ticket": tk_id, "order_ticket": ord_tk, "position_id": pos_id, "lots": float(lots), "entry": fill_px, "logical_sl": logical_sl, "sl": float(live_sl), "tp": live_tp, "risk_usd": float(risk_usd)},
                ts=now_ts,
            )
            actions.append({"sym": sym, "msym": msym, "side": side, "lots": float(lots), "ticket": tk_id, "order_ticket": ord_tk, "position_id": pos_id, "logical_sl": logical_sl, "sl": float(live_sl), "risk_usd": float(risk_usd), "status": act_status})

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

            if hasattr(self.store, "check_and_enforce_breakers"):
                exec_enabled, _brk = self.store.check_and_enforce_breakers(
                    verified_eq, now_ts=now_ts, dd_limit_pct=self.dd_limit_pct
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
                )

            has_open_tracked = bool(pos_out or self.store.get_kv("pos_trail", {}))
            if (exec_enabled or has_open_tracked) and (not (acc_match and trade_allowed)):
                self._last_sl_monitor["active"] = False
                msg_lk = f"LIVE SAFE HALT: {mt5_status.get('reason')}"
                if msg_lk != self._last_interlock_msg:
                    self._last_interlock_msg = msg_lk
                    self.store.append_log("WARN", "LIVE", "INTERLOCK", msg_lk, payload=mt5_status, ts=now_ts)
            elif acc_match and trade_allowed and (exec_enabled or has_open_tracked):
                self._last_interlock_msg = ""
                mt5 = self._ensure_mt5()
                if self._adopt_server_sls_to_logical(mt5, pos_out, now_ts):
                    _, raw_eq, book_risk, margin_free, _, pos_out, ord_out, deals = self.probe_and_snapshot_book(now_ts)
                closed_logical = self.monitor_logical_stops(now_ts, mt5=mt5, pos_out=pos_out)
                if closed_logical:
                    _, raw_eq, book_risk, margin_free, _, pos_out, ord_out, deals = self.probe_and_snapshot_book(now_ts)
                    self.store.update_open_marks(
                        mt5_positions=pos_out,
                        mt5_orders=ord_out,
                        mt5_deals=deals,
                        mt5_verified=True,
                        now_ts=now_ts,
                    )
                trail_edits = self._manage_trailing_stops(mt5, closed_bars_by_sym, pos_out, now_ts)
                if exec_enabled:
                    if trail_edits or signals:
                        _, _, book_risk, margin_free, _, pos_out, ord_out, deals = self.probe_and_snapshot_book(now_ts)
                    actions, book_risk = self._execute_fresh_signals(mt5, signals, pos_out, book_risk, margin_free, now_ts)
                if actions or trail_edits:
                    _, raw_eq, book_risk, margin_free, _, pos_out, ord_out, deals = self.probe_and_snapshot_book(now_ts)
                    self.store.update_open_marks(
                        mt5_positions=pos_out,
                        mt5_orders=ord_out,
                        mt5_deals=deals,
                        mt5_verified=True,
                        now_ts=now_ts,
                    )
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
                "max_open_positions": self.max_open_positions,
                "spread_gate": {
                    "enabled": True,
                    "max_sl_ratio": 0.20,
                    "fx_ceiling_bps": Z2_LIVE_FX_SPREAD_CEILING_BPS,
                    "default_ceiling_bps": self.default_max_spread_bps,
                    "ceilings_bps": dict(Z2_LIVE_SPREAD_CEILING_BPS),
                },
                "sl_monitor": self.get_sl_monitor_status(),
                "open_positions": pos_out,
                "pending_orders": ord_out,
                "trail_edits": trail_edits,
                "recent_actions": actions,
            }

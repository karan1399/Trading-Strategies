"""Live Blueberry MT5 (#5132026) execution & monotonic runner trailing-SL bridge for 30M Z2+BOS."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import logging
import math
from pathlib import Path
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from mt5_order_risk import ACCOUNT_LOGIN, HARD_CAP_USD, size_order, validate_bracket  # noqa: E402

log = logging.getLogger(__name__)

ENGINE_MAGIC = 42010
Z2_LIVE_COMMENT = "z2_bos_30m"
Z2_LIVE_PER_TRADE_RISK_USD = float(HARD_CAP_USD)
Z2_LIVE_MAX_BOOK_RISK_USD = 75.0
Z2_LIVE_SIGNAL_MAX_AGE_SEC = 900
Z2_LIVE_DD_LIMIT_PCT = 3.5

_SPECIAL_MT5_CANDIDATES: dict[str, tuple[str, ...]] = {
    "DOGE": ("DOGUSD", "DOGEUSD", "DOGEUSD.pi", "DOGEUSD.p"),
    "LINK": ("LNKUSD", "LINKUSD", "LINKUSD.pi", "LINKUSD.p"),
    "CL": ("USOUSD", "USOUSD.pi", "USOIL", "WTI", "USWTI.p"),
    "BZ": ("UKOUSD", "UKOIL", "BRENT"),
    "QQQ": ("NAS100", "USTEC", "NDX100", "QQQ"),
    "SPY": ("US500", "SPX500", "SPY"),
}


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
    """Manages MT5 #5132026 telemetry, $25/trade auto-punching, and monotonic trailing SL."""

    def __init__(
        self,
        store: Any,
        *,
        mt5_mod: Any = None,
        per_trade_risk_usd: float = Z2_LIVE_PER_TRADE_RISK_USD,
        max_book_risk_usd: float = Z2_LIVE_MAX_BOOK_RISK_USD,
        signal_max_age_sec: int = Z2_LIVE_SIGNAL_MAX_AGE_SEC,
        dd_limit_pct: float = Z2_LIVE_DD_LIMIT_PCT,
    ) -> None:
        self.store = store
        self._mt5_override = mt5_mod
        self.per_trade_risk_usd = min(float(per_trade_risk_usd), float(HARD_CAP_USD))
        self.max_book_risk_usd = max(self.per_trade_risk_usd, float(max_book_risk_usd))
        self.signal_max_age_sec = max(60, int(signal_max_age_sec))
        self.dd_limit_pct = float(dd_limit_pct)
        self._last_interlock_msg = ""
        self._warned_vetoes: dict[str, int] = {}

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
            margin_free = float(getattr(ai, "margin_free", 0.0) or 0.0)
            margin_lvl = float(getattr(ai, "margin_level", 0.0) or 0.0)
            eq = round(raw_eq, 2) if math.isfinite(raw_eq) and raw_eq > 0 else 0.0
            bal = round(raw_bal, 2) if math.isfinite(raw_bal) and raw_bal > 0 else 0.0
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

            tot_risk = 0.0
            pos_out: list[dict[str, Any]] = []
            for p in (mt5.positions_get() or []):
                sl = float(getattr(p, "sl", 0.0) or 0.0)
                loss = 0.0
                if sl > 0:
                    ot = mt5.ORDER_TYPE_SELL if int(p.type) == 1 else mt5.ORDER_TYPE_BUY
                    pnl = mt5.order_calc_profit(ot, p.symbol, float(p.volume), float(p.price_open), sl)
                    loss = abs(min(0.0, float(pnl or 0.0)))
                    tot_risk += loss
                pos_out.append({
                    "ticket": int(p.ticket),
                    "symbol": str(p.symbol),
                    "side": "short" if int(p.type) == 1 else "long",
                    "volume": float(p.volume),
                    "entry": float(p.price_open),
                    "sl": sl,
                    "tp": float(getattr(p, "tp", 0.0) or 0.0),
                    "risk_usd": round(loss, 2),
                    "pnl": round(float(getattr(p, "profit", 0.0) or 0.0), 2),
                    "profit": round(float(getattr(p, "profit", 0.0) or 0.0), 2),
                    "magic": int(getattr(p, "magic", 0) or 0),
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
                dt_from = datetime.fromtimestamp(max(0, now_ts - 30 * 86400), tz=timezone.utc)
                dt_to = datetime.fromtimestamp(now_ts + 3600, tz=timezone.utc)
                deals = list(mt5.history_deals_get(dt_from, dt_to) or [])
            return status, eq, round(tot_risk, 2), mf, round(margin_lvl, 2), pos_out, ord_out, deals
        except Exception as exc:
            status["reason"] = f"MT5_OFFLINE:{exc}"
            return status, 0.0, 0.0, 0.0, 0.0, [], [], []

    def _log_throttled(self, key: str, sym: str, msg: str, payload: dict[str, Any], now_ts: int) -> None:
        if self._warned_vetoes.get(key) == now_ts // 1800:
            return
        self._warned_vetoes[key] = now_ts // 1800
        self.store.append_log("WARN", "LIVE", "RISK_VETO", msg, sym=sym, tf="30M", setup_type="30M_DUAL_Z2_SQZ", payload=payload, ts=now_ts)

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
            msym = str(p_rec["symbol"])
            sym = str((pos_trail.get(str(tk)) or {}).get("sym") or _canonical_sym_from_mt5(msym)).upper()
            side = str(p_rec["side"]).lower()
            is_short = side == "short"
            entry = float(p_rec["entry"])
            cur_sl = float(p_rec.get("sl") or 0.0)
            cur_tp = float(p_rec.get("tp") or 0.0)
            if cur_sl <= 0.0:
                continue

            info = mt5.symbol_info(msym)
            tick = mt5.symbol_info_tick(msym)
            if info is None or tick is None:
                continue
            digits = int(getattr(info, "digits", 2) or 2)
            point = float(getattr(info, "point", 10 ** (-digits)) or 10 ** (-digits))
            cur_px = float(tick.ask if is_short else tick.bid)
            if cur_px <= 0.0:
                continue

            rec = dict(pos_trail.get(str(tk)) or {})
            orig_sl = float(rec.get("orig_sl") or cur_sl)
            prev_max_r = float(rec.get("max_r") or 0.0)
            best_px = float(rec.get("best_px") or entry)
            closed_atr = float(rec.get("closed_atr") or abs(entry - orig_sl) / 2.25)
            last_cts = int(rec.get("last_trail_cts") or 0)

            bar = closed_bars_by_sym.get(sym)
            if bar is None:
                continue
            cts = int(bar.get("bar_close_ts") or 0)
            if float(bar.get("atr") or 0.0) > 0.0:
                closed_atr = float(bar["atr"])
            if cts > 0 and cts <= last_cts:
                continue
            if cts > 0:
                last_cts = cts
                fav_px = float(bar["low"] if is_short else bar["high"])
            else:
                fav_px = cur_px

            new_sl_raw, max_r, new_best, phase = compute_z2_runner_trail_sl(
                side, entry, orig_sl, cur_sl, best_px, closed_atr, fav_px, max_r_seen=prev_max_r
            )
            new_sl = round(new_sl_raw, digits)
            stops_lvl = float(getattr(info, "trade_stops_level", 0) or 0) * point
            valid_side = (new_sl > cur_px + stops_lvl) if is_short else (new_sl < cur_px - stops_lvl)
            tightens = (new_sl < cur_sl - 0.5 * point) if is_short else (new_sl > cur_sl + 0.5 * point)

            pos_trail[str(tk)] = {
                **rec,
                "orig_sl": orig_sl,
                "max_r": round(max_r, 4),
                "best_px": round(new_best, digits),
                "closed_atr": closed_atr,
                "last_trail_cts": last_cts,
                "phase": phase,
                "symbol": msym,
                "sym": sym,
            }
            changed_trail = True

            if not (tightens and valid_side):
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
                edit_obj = {
                    "ticket": tk,
                    "symbol": msym,
                    "sym": sym,
                    "old_sl": cur_sl,
                    "new_sl": new_sl,
                    "max_r": round(max_r, 2),
                    "phase": phase,
                }
                edits.append(edit_obj)
                self.store.append_log(
                    "INFO", "LIVE", "TRAIL",
                    f"TRAIL SL {msym} ticket={tk} {cur_sl}->{new_sl} ({max_r:+.2f}R {phase})",
                    sym=sym, tf="30M", setup_type="30M_DUAL_Z2_SQZ", payload=edit_obj, ts=now_ts,
                )
                with self.store._lock:
                    self.store._conn.execute(
                        "UPDATE trades SET trail_sl=?, trail_phase=?, max_r=?, best_px=? WHERE mode='LIVE' AND ticket=?",
                        (new_sl, phase, round(max_r, 4), round(new_best, digits), tk),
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

        fresh = [
            s for s in signals
            if str(s.get("tradeStatus") or "RUNNING").upper() == "RUNNING"
            and int(s.get("confirmBarAt") or 0) > 0
            and 0 <= (now_ts - int(s.get("confirmedAt") or (int(s["confirmBarAt"]) + 1800))) <= self.signal_max_age_sec
        ]
        fresh.sort(key=lambda s: (-float(s.get("liquidationUsd") or 0.0), -abs(float(s.get("zScore") or 0.0)), str(s.get("sym") or "")))
        punched_per_bar: dict[int, int] = {}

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
                continue
            sig_tag = str(sig.get("setupTag") or "Z2").upper().strip()
            t_key = f"LIVE:{sym}:30M:30M_DUAL_Z2_SQZ:{sig_tag}:{side}:{cb}"

            with self.store._lock:
                exists = self.store._conn.execute("SELECT 1 FROM trades WHERE trade_key = ?", (t_key,)).fetchone()
            if exists:
                continue

            headroom = round(max(0.0, self.max_book_risk_usd - committed), 2)
            if headroom < 1.0:
                self._log_throttled(f"CAP:{cb}:{sym}", sym, f"LIVE_SKIP_CAP {sym} {side}: committed=${committed:.2f} >= cap=${self.max_book_risk_usd:.2f}", {"committed": committed, "cap": self.max_book_risk_usd}, now_ts)
                actions.append({"sym": sym, "side": side, "status": "BOOK_RISK_CAP_REACHED"})
                continue

            msym = _resolve_mt5_symbol(mt5, sym)
            if (msym, side) in open_engine_legs:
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
            if tk_ts > 0 and abs(now_ts - tk_ts) > 120:
                self._log_throttled(f"STALE:{msym}:{cb}", sym, f"LIVE_SKIP_STALE_TICK {msym} age={abs(now_ts - tk_ts)}s", {"msym": msym}, now_ts)
                continue

            digits = int(getattr(info, "digits", 2) or 2)
            point = float(getattr(info, "point", 10 ** (-digits)) or 10 ** (-digits))
            live_entry = round(float(tick.ask if is_buy else tick.bid), digits)
            confirm_close = float(sig.get("confirmClose") or live_entry)
            sig_sl = float(sig.get("sl") or 0.0)
            sl_dist = abs(confirm_close - sig_sl)
            if sl_dist <= 0:
                continue
            if abs(live_entry - confirm_close) > 0.75 * sl_dist:
                self._log_throttled(f"DRIFT:{msym}:{cb}", sym, f"LIVE_SKIP_DRIFT {msym} live={live_entry} close={confirm_close}", {"msym": msym}, now_ts)
                actions.append({"sym": sym, "side": side, "status": "ENTRY_DRIFT_VETO"})
                continue

            tp_r = max(2.01, float(sig.get("tpRMult") or 3.5))
            live_sl = round((live_entry - sl_dist) if is_buy else (live_entry + sl_dist), digits)
            live_tp = round((live_entry + tp_r * sl_dist) if is_buy else (live_entry - tp_r * sl_dist), digits)
            stops_lvl = float(getattr(info, "trade_stops_level", 0) or 0) * point
            if abs(live_entry - live_sl) <= stops_lvl or abs(live_tp - live_entry) <= stops_lvl:
                self._log_throttled(f"STOPS:{msym}:{cb}", sym, f"LIVE_SKIP_STOPS_LEVEL {msym}", {"msym": msym}, now_ts)
                continue

            try:
                validate_bracket(live_entry, live_sl, live_tp, is_buy, float(tick.bid), float(tick.ask))
                target_usd = min(self.per_trade_risk_usd, headroom)
                lots, risk_usd = size_order(
                    mt5, info, live_entry, live_sl, is_buy,
                    target_usd=target_usd, cap_usd=headroom, stress=Decimal("1.00"),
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
                    vmin = float(info.volume_min)
                    vstep = float(info.volume_step)
                    unit_m = req_margin / max(float(lots), 1e-9)
                    max_lots = math.floor((max_usable / max(unit_m, 1e-9)) / max(vstep, 1e-9)) * vstep
                    max_lots = round(max_lots, 6)
                    if max_lots < vmin:
                        self._log_throttled(
                            f"MARG:{msym}:{cb}", sym,
                            f"LIVE_SKIP_MARGIN {msym}: need ${req_margin:.2f}, free ${avail_margin:.2f}",
                            {"msym": msym, "req_margin": round(req_margin, 2), "margin_free": round(avail_margin, 2)},
                            now_ts,
                        )
                        actions.append({"sym": sym, "side": side, "status": "INSUFFICIENT_FREE_MARGIN"})
                        continue
                    lots, risk_usd = size_order(
                        mt5, info, live_entry, live_sl, is_buy,
                        target_usd=target_usd, cap_usd=headroom, lots=max_lots, stress=Decimal("1.00"),
                    )
                    req_margin = float(mt5.order_calc_margin(otype, msym, float(lots), float(live_entry)) or 0.0)
            else:
                req_margin = 0.0

            res = mt5.order_send({
                "action": int(getattr(mt5, "TRADE_ACTION_DEAL", 1)),
                "symbol": msym,
                "volume": float(lots),
                "type": otype,
                "price": float(live_entry),
                "sl": float(live_sl),
                "tp": float(live_tp),
                "deviation": 35,
                "magic": ENGINE_MAGIC,
                "comment": Z2_LIVE_COMMENT,
                "type_time": int(getattr(mt5, "ORDER_TIME_GTC", 0)),
                "type_filling": _pick_filling_mode(mt5, info),
            })
            rc = int(getattr(res, "retcode", -1) or -1) if res is not None else -1
            done_rcs = (int(getattr(mt5, "TRADE_RETCODE_DONE", 10009)), int(getattr(mt5, "TRADE_RETCODE_PLACED", 10008)))
            if rc not in done_rcs:
                self._log_throttled(f"SEND:{msym}:{cb}", sym, f"MT5_SEND_ERR rc={rc} {msym}: {getattr(res, 'comment', '')}", {"rc": rc, "msym": msym}, now_ts)
                actions.append({"sym": sym, "side": side, "status": f"MT5_SEND_ERR_{rc}"})
                continue

            tk_id = int(getattr(res, "order", 0) or getattr(res, "deal", 0) or 0)
            if tk_id <= 0 and hasattr(mt5, "positions_get"):
                for np in (mt5.positions_get() or []):
                    if str(getattr(np, "symbol", "")) == msym and int(getattr(np, "magic", 0) or 0) == ENGINE_MAGIC:
                        tk_id = int(getattr(np, "ticket", 0) or 0)
                        break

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
                sl_price=live_sl,
                tp_price=live_tp,
                risk_usd=float(risk_usd),
                expected_r=tp_r,
                opened_ts=now_ts,
                ticket=tk_id,
                order_type="MARKET",
                trail_rule=f"Z2_RUNNER_{sig_tag}",
                closed_atr=float(sig.get("atr") or (sl_dist / 2.25)),
                opened_bar_cts=int(sig.get("confirmedAt") or (cb + 1800)),
                notes=f"z={sig.get('zScore')} liq=${float(sig.get('liquidationUsd') or 0):.0f}",
            )
            if tk_id > 0:
                pos_trail[str(tk_id)] = {
                    "orig_sl": live_sl,
                    "max_r": 0.0,
                    "best_px": fill_px,
                    "closed_atr": float(sig.get("atr") or (sl_dist / 2.25)),
                    "last_trail_cts": int(sig.get("confirmedAt") or (cb + 1800)),
                    "phase": "INITIAL",
                    "symbol": msym,
                    "sym": sym,
                }
                trail_dirty = True

            committed = round(committed + float(risk_usd), 2)
            avail_margin = max(0.0, avail_margin - req_margin)
            open_engine_legs.add((msym, side))
            punched_per_bar[cb] = punched_per_bar.get(cb, 0) + 1
            self.store.append_log(
                "TRADE", "LIVE", "ENTRY",
                f"LIVE {sym} ({msym}) {side.upper()} {lots} lots @ {fill_px:.6g} SL={live_sl:.6g} TP={live_tp:.6g} risk=${risk_usd:.2f} tk={tk_id}",
                sym=sym, tf="30M", setup_type="30M_DUAL_Z2_SQZ",
                payload={"ticket": tk_id, "lots": float(lots), "entry": fill_px, "sl": live_sl, "tp": live_tp, "risk_usd": float(risk_usd)},
                ts=now_ts,
            )
            actions.append({"sym": sym, "msym": msym, "side": side, "lots": float(lots), "ticket": tk_id, "risk_usd": float(risk_usd), "status": "PLACED"})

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

        if exec_enabled and (not (acc_match and trade_allowed)):
            msg_lk = f"LIVE SAFE HALT: {mt5_status.get('reason')}"
            if msg_lk != self._last_interlock_msg:
                self._last_interlock_msg = msg_lk
                self.store.append_log("WARN", "LIVE", "INTERLOCK", msg_lk, payload=mt5_status, ts=now_ts)
        elif exec_enabled and acc_match and trade_allowed:
            self._last_interlock_msg = ""
            mt5 = self._ensure_mt5()
            trail_edits = self._manage_trailing_stops(mt5, closed_bars_by_sym, pos_out, now_ts)
            if trail_edits or signals:
                _, _, book_risk, margin_free, _, pos_out, ord_out, deals = self.probe_and_snapshot_book(now_ts)
            actions, book_risk = self._execute_fresh_signals(mt5, signals, pos_out, book_risk, margin_free, now_ts)
            if actions:
                _, raw_eq, book_risk, margin_free, _, pos_out, ord_out, deals = self.probe_and_snapshot_book(now_ts)
                self.store.update_open_marks(
                    mt5_positions=pos_out,
                    mt5_orders=ord_out,
                    mt5_deals=deals,
                    mt5_verified=True,
                    now_ts=now_ts,
                )

        return {
            "mode": "LIVE" if exec_enabled else "DRY",
            "execution_enabled": exec_enabled,
            "mt5_status": mt5_status,
            "equity_usd": verified_eq,
            "book_risk_usd": book_risk,
            "max_book_risk_usd": self.max_book_risk_usd,
            "open_positions": pos_out,
            "pending_orders": ord_out,
            "trail_edits": trail_edits,
            "recent_actions": actions,
        }

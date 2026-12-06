"""Persistent SQLite trade, PnL, execution toggle, and audit log store.

WAL-mode SQLite repository shared cleanly between `scripts/inhouse_liq_server.py`
and `engine/liq_fp_live_engine.py` inside the single-process terminal launcher so
live/dry trades, cumulative realized/floating PnL, closed-bar cursors, and
execution logs survive browser refreshes and full PC restarts.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from liquidation_terminal.engine.liq_fp_features import compute_chandelier_trail_sl

PKG_ROOT = Path(__file__).resolve().parents[1]
ROOT = PKG_ROOT.parent
DEFAULT_DB_PATH = ROOT / "engine" / "data" / "live_trades.db"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS engine_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_key TEXT UNIQUE NOT NULL,
    mode TEXT NOT NULL,
    sym TEXT NOT NULL,
    mt5_symbol TEXT NOT NULL,
    tf TEXT NOT NULL,
    setup_type TEXT NOT NULL,
    side TEXT NOT NULL,
    lots REAL NOT NULL,
    entry_price REAL NOT NULL,
    sl_price REAL NOT NULL,
    tp_price REAL NOT NULL,
    orig_sl_price REAL NOT NULL,
    risk_usd REAL NOT NULL,
    expected_r REAL,
    status TEXT NOT NULL,
    ticket INTEGER,
    position_id INTEGER,
    opened_ts INTEGER NOT NULL,
    closed_ts INTEGER,
    exit_price REAL,
    realized_pnl_usd REAL NOT NULL DEFAULT 0.0,
    realized_r REAL NOT NULL DEFAULT 0.0,
    unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
    max_r REAL NOT NULL DEFAULT 0.0,
    best_px REAL,
    trail_sl REAL,
    trail_rule TEXT NOT NULL DEFAULT 'CHANDELIER_35',
    trail_phase TEXT NOT NULL DEFAULT 'INIT',
    fp_signals_json TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_trades_mode_status ON trades(mode, status);
CREATE INDEX IF NOT EXISTS idx_trades_opened ON trades(opened_ts DESC);

CREATE TABLE IF NOT EXISTS trading_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    ts_iso TEXT NOT NULL,
    level TEXT NOT NULL,
    mode TEXT NOT NULL,
    event_type TEXT NOT NULL,
    sym TEXT NOT NULL DEFAULT '',
    tf TEXT NOT NULL DEFAULT '',
    setup_type TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_logs_ts_id ON trading_logs(ts DESC, id DESC);
"""


def _utc_iso(ts: int | float | None = None) -> str:
    t = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat()


def _safe_pf(pnls: list[float]) -> float:
    gp = sum(p for p in pnls if p > 0)
    gl = -sum(p for p in pnls if p < 0)
    if gp <= 0:
        return 0.0
    if gl <= 0:
        return 99.0
    return round(gp / gl, 2)


class LiveTradeStore:
    """Thread-safe SQLite store for execution switch, trades, PnL, and logs."""

    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA_SQL)
            existing_cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(trades)").fetchall()
            }
            for col_name, col_def in (
                ("closed_atr", "REAL"),
                ("last_tf_cts", "INTEGER NOT NULL DEFAULT 0"),
                ("realized_partial_usd", "REAL NOT NULL DEFAULT 0.0"),
            ):
                if col_name not in existing_cols:
                    self._conn.execute(f"ALTER TABLE trades ADD COLUMN {col_name} {col_def}")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def get_execution_enabled(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM engine_settings WHERE key = 'execution_enabled'"
            ).fetchone()
            return bool(row and row["value"] == "1")

    def get_execution_toggled_ts(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM engine_settings WHERE key = 'execution_toggled_ts'"
            ).fetchone()
            try:
                return int(row["value"]) if row else 0
            except Exception:
                return 0

    def set_execution_enabled(self, enabled: bool, actor: str = "ui", now_ts: int | None = None) -> dict[str, Any]:
        val = "1" if enabled else "0"
        now_i = int(time.time() if now_ts is None else now_ts)
        now_s = _utc_iso(now_i)
        mode_lbl = "LIVE" if enabled else "DRY"
        tog_ts = str(now_i) if enabled else "0"
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO engine_settings(key, value, updated_at)
                VALUES('execution_enabled', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (val, now_s),
            )
            self._conn.execute(
                """
                INSERT INTO engine_settings(key, value, updated_at)
                VALUES('execution_toggled_ts', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (tog_ts, now_s),
            )
            self._conn.commit()
        self.append_log(
            level="WARN" if enabled else "INFO",
            mode=mode_lbl,
            event_type="TOGGLE",
            message=f"Execution switch turned {'ON (LIVE MT5 PUNCH)' if enabled else 'OFF (DRY RUN · LOG ONLY)'} by {actor}",
            payload={"execution_enabled": bool(enabled), "actor": actor, "toggled_ts": int(tog_ts)},
            ts=now_i,
        )
        return {"ok": True, "execution_enabled": bool(enabled), "mode": mode_lbl, "updated_at": now_s, "execution_toggled_ts": int(tog_ts)}

    def reset_execution_on_boot(self) -> None:
        now_s = _utc_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO engine_settings(key, value, updated_at)
                VALUES('execution_enabled', '0', ?)
                ON CONFLICT(key) DO UPDATE SET value='0', updated_at=excluded.updated_at
                """,
                (now_s,),
            )
            self._conn.execute(
                """
                INSERT INTO engine_settings(key, value, updated_at)
                VALUES('execution_toggled_ts', '0', ?)
                ON CONFLICT(key) DO UPDATE SET value='0', updated_at=excluded.updated_at
                """,
                (now_s,),
            )
            self._conn.commit()
        self.append_log(
            level="INFO",
            mode="DRY",
            event_type="BOOT",
            message="Terminal launched safely in DRY RUN (OFF) mode; SQLite trade ledger & PnL restored.",
        )

    def check_and_enforce_breakers(
        self,
        equity_usd: float,
        now_ts: int | None = None,
        dd_limit_pct: float = 2.0,
        ttl_sec: int = 12 * 3600,
        max_consec_losses: int = 4,
    ) -> tuple[bool, str | None]:
        """Enforce Q-10 persistent breakers: 12h session TTL, -2% intraday DD, 4-loss streak (disarm-only)."""
        now_i = int(time.time() if now_ts is None else now_ts)
        utc_day = datetime.fromtimestamp(now_i, tz=timezone.utc).strftime("%Y-%m-%d")
        raw_eq = float(equity_usd) if equity_usd is not None else 0.0
        eq = raw_eq if math.isfinite(raw_eq) and raw_eq > 0.0 else 0.0
        anc = self.get_kv("dd_anchor", {}) or {}
        dd_pct = 0.0
        peak_eq = float(anc.get("peak_eq", 0.0) or 0.0) if anc.get("day") == utc_day else 0.0

        if eq > 0.0:
            if anc.get("day") != utc_day or peak_eq <= 0.0:
                peak_eq = eq
            else:
                peak_eq = max(peak_eq, eq)
            self.set_kv("dd_anchor", {"day": utc_day, "peak_eq": round(peak_eq, 2), "last_eq": round(eq, 2)})
            dd_pct = max(0.0, (peak_eq - eq) / max(peak_eq, 1e-9) * 100.0)

        if not self.get_execution_enabled():
            self.set_kv("breaker_state", {"armed": False, "dd_pct": round(dd_pct, 2), "peak_eq": round(peak_eq, 2), "tripped": None})
            return False, None

        toggled_ts = self.get_execution_toggled_ts()
        reason: str | None = None
        actor = "breaker"
        if toggled_ts > 0 and (now_i - toggled_ts) >= int(ttl_sec):
            reason = f"SESSION_TTL_EXPIRED({(now_i - toggled_ts)/3600:.1f}h>={ttl_sec/3600:.0f}h)"
            actor = "ttl_breaker"
        elif eq > 0.0 and dd_pct >= float(dd_limit_pct):
            reason = f"INTRADAY_DD_BREAKER(-{dd_pct:.2f}%>=-{dd_limit_pct:.1f}%)"
            actor = "dd_breaker"
        else:
            with self._lock:
                recent = self._conn.execute(
                    """
                    SELECT realized_pnl_usd, closed_ts FROM trades
                    WHERE mode='LIVE' AND status='CLOSED' AND COALESCE(closed_ts, 0) >= ?
                    ORDER BY closed_ts DESC, id DESC LIMIT ?
                    """,
                    (int(toggled_ts), int(max_consec_losses)),
                ).fetchall()
            if len(recent) == int(max_consec_losses) and all(float(r["realized_pnl_usd"] or 0.0) < 0.0 for r in recent):
                reason = f"LOSS_STREAK_BREAKER({max_consec_losses}_CONSEC_LIVE_LOSSES)"
                actor = "loss_streak_breaker"

        if reason:
            self.set_execution_enabled(False, actor=actor, now_ts=now_i)
            self.append_log(
                level="WARN",
                mode="DRY",
                event_type="BREAKER",
                message=f"Auto-disarmed execution ({actor}): {reason}. Manual re-arm required.",
                payload={"actor": actor, "reason": reason, "dd_pct": round(dd_pct, 2), "peak_eq": round(peak_eq, 2), "equity": round(eq, 2)},
                ts=now_i,
            )
            self.set_kv("breaker_state", {"armed": False, "dd_pct": round(dd_pct, 2), "peak_eq": round(peak_eq, 2), "tripped": reason, "tripped_ts": now_i})
            return False, reason

        self.set_kv("breaker_state", {"armed": True, "dd_pct": round(dd_pct, 2), "peak_eq": round(peak_eq, 2), "toggled_ts": toggled_ts, "tripped": None})
        return True, None

    def has_symbol_loss_cooldown(self, sym: str, now_ts: int, streak: int = 3, cooldown_sec: int = 24 * 3600) -> bool:
        """Return True when `sym` suffered `streak` consecutive LIVE losses within `cooldown_sec` (Q-8)."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT realized_pnl_usd, closed_ts FROM trades
                WHERE mode='LIVE' AND status='CLOSED' AND sym=?
                ORDER BY closed_ts DESC, id DESC LIMIT ?
                """,
                (sym, int(streak)),
            ).fetchall()
        if len(rows) < int(streak):
            return False
        if not all(float(r["realized_pnl_usd"] or 0.0) < 0.0 for r in rows):
            return False
        last_close = int(rows[0]["closed_ts"] or 0)
        return last_close > 0 and (int(now_ts) - last_close) < int(cooldown_sec)

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM kv_state WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value_json"])
            except Exception:
                return default

    def set_kv(self, key: str, val: Any) -> None:
        now_s = _utc_iso()
        raw = json.dumps(val, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO kv_state(key, value_json, updated_at)
                VALUES(?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                """,
                (key, raw, now_s),
            )
            self._conn.commit()

    def append_log(
        self,
        level: str,
        mode: str,
        event_type: str,
        message: str,
        sym: str = "",
        tf: str = "",
        setup_type: str = "",
        payload: dict[str, Any] | None = None,
        ts: int | None = None,
    ) -> None:
        ts_i = int(time.time() if ts is None else ts)
        ts_s = _utc_iso(ts_i)
        pjson = json.dumps(payload or {}, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO trading_logs(ts, ts_iso, level, mode, event_type, sym, tf, setup_type, message, payload_json)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ts_i, ts_s, level.upper(), mode.upper(), event_type.upper(), sym, tf, setup_type, message, pjson),
            )
            self._conn.execute(
                "DELETE FROM trading_logs WHERE id < COALESCE((SELECT id FROM trading_logs ORDER BY id DESC LIMIT 1 OFFSET 5000), 0)"
            )
            self._conn.commit()

    def record_trade_entry(
        self,
        trade_key: str,
        mode: str,
        sym: str,
        mt5_symbol: str,
        tf: str,
        setup_type: str,
        side: str,
        lots: float,
        entry_price: float,
        sl_price: float,
        tp_price: float,
        risk_usd: float,
        expected_r: float | None,
        opened_ts: int,
        ticket: int | None = None,
        order_type: str = "MARKET",
        trail_rule: str = "CHANDELIER_35",
        fp_signals: list[str] | None = None,
        notes: str = "",
        closed_atr: float | None = None,
        opened_bar_cts: int = 0,
    ) -> int:
        mode_u = mode.upper()
        ord_u = str(order_type).upper()
        if mode_u == "DRY":
            status = "DRY_OPEN" if ord_u == "MARKET" else "DRY_PENDING"
        else:
            status = "OPEN" if ord_u == "MARKET" else "PENDING"
        fp_json = json.dumps(fp_signals or [], separators=(",", ":"))
        atr_v = float(closed_atr) if closed_atr is not None else round(abs(float(entry_price) - float(sl_price)) * 0.35, 8)
        with self._lock:
            existing = self._conn.execute("SELECT id FROM trades WHERE trade_key = ?", (trade_key,)).fetchone()
            if existing:
                return int(existing["id"])
            cur = self._conn.execute(
                """
                INSERT INTO trades(
                    trade_key, mode, sym, mt5_symbol, tf, setup_type, side, lots,
                    entry_price, sl_price, tp_price, orig_sl_price, risk_usd, expected_r,
                    status, ticket, position_id, opened_ts, best_px, trail_sl,
                    trail_rule, trail_phase, fp_signals_json, notes, closed_atr, last_tf_cts
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'INIT', ?, ?, ?, ?)
                """,
                (
                    trade_key, mode_u, sym, mt5_symbol, tf, setup_type, side.lower(),
                    float(lots), float(entry_price), float(sl_price), float(tp_price),
                    float(sl_price), float(risk_usd),
                    float(expected_r) if expected_r is not None else None,
                    status, int(ticket) if ticket else None, int(ticket) if ticket else None,
                    int(opened_ts), float(entry_price), float(sl_price), trail_rule, fp_json, notes,
                    atr_v, int(opened_bar_cts or 0),
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def update_open_marks(
        self,
        quotes: dict[str, dict[str, float]] | None = None,
        mt5_positions: list[dict[str, Any]] | None = None,
        mt5_orders: list[dict[str, Any]] | None = None,
        mt5_deals: list[Any] | None = None,
        mt5_verified: bool = True,
        now_ts: int | None = None,
        tf_quotes: dict[tuple[str, str], dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Reconcile open LIVE MT5 positions/deals (partial-close safe) and TF-calibrated DRY PnL."""
        now_i = int(time.time() if now_ts is None else now_ts)
        q_map = quotes or {}
        tf_q_map = tf_quotes or {}
        pos_by_tk = {int(p["ticket"]): p for p in (mt5_positions or []) if p.get("ticket")}
        ord_by_tk = {int(o["ticket"]): o for o in (mt5_orders or []) if o.get("ticket")}

        deals_out: dict[int, list[Any]] = {}
        for d in (mt5_deals or []):
            entry_flag = d.get("entry") if isinstance(d, dict) else getattr(d, "entry", -1)
            if int(entry_flag) != 1:  # MT5 DEAL_ENTRY_OUT
                continue
            for key_attr in ("position_id", "order"):
                val = d.get(key_attr) if isinstance(d, dict) else getattr(d, key_attr, 0)
                if val and int(val) > 0:
                    deals_out.setdefault(int(val), []).append(d)

        closed_events: list[dict[str, Any]] = []
        with self._lock:
            open_rows = self._conn.execute(
                "SELECT * FROM trades WHERE status IN ('OPEN', 'PENDING', 'DRY_OPEN', 'DRY_PENDING')"
            ).fetchall()

            for row in open_rows:
                tid = int(row["id"])
                mode = str(row["mode"])
                sym = str(row["sym"])
                tf = str(row["tf"])
                side = str(row["side"]).lower()
                is_long = side == "long"
                d_sign = 1.0 if is_long else -1.0
                entry_px = float(row["entry_price"])
                orig_sl = float(row["orig_sl_price"])
                risk_usd = max(float(row["risk_usd"]), 0.01)
                dist = max(abs(entry_px - orig_sl), 1e-9)

                if mode == "LIVE":
                    tk = int(row["ticket"] or 0)
                    pos_id = int(row["position_id"] or tk)
                    still_open = (tk in pos_by_tk) or (pos_id in pos_by_tk)
                    matched_deals = deals_out.get(pos_id) or deals_out.get(tk) or []
                    if matched_deals:
                        seen_d: set[int] = set()
                        uniq_deals = []
                        for md in matched_deals:
                            if id(md) not in seen_d:
                                seen_d.add(id(md))
                                uniq_deals.append(md)
                        net_pnl = sum(
                            float((m.get("profit") if isinstance(m, dict) else getattr(m, "profit", 0.0)) or 0.0)
                            + float((m.get("commission") if isinstance(m, dict) else getattr(m, "commission", 0.0)) or 0.0)
                            + float((m.get("swap") if isinstance(m, dict) else getattr(m, "swap", 0.0)) or 0.0)
                            for m in uniq_deals
                        )
                        if still_open:
                            # F-09: Partial exit leaves residual open position in MT5; keep OPEN until flat
                            p = pos_by_tk.get(tk) or pos_by_tk.get(pos_id) or {}
                            pnl_f = float(p.get("pnl", 0.0) or 0.0)
                            sl_cur = float(p.get("sl") or row["trail_sl"] or orig_sl)
                            self._conn.execute(
                                """
                                UPDATE trades SET status='OPEN', realized_partial_usd=?,
                                    unrealized_pnl_usd=?, trail_sl=? WHERE id=?
                                """,
                                (round(net_pnl, 2), round(pnl_f, 2), sl_cur, tid),
                            )
                            continue
                        last_d = uniq_deals[-1]
                        ex_px = float((last_d.get("price") if isinstance(last_d, dict) else getattr(last_d, "price", entry_px)) or entry_px)
                        ex_ts = int((last_d.get("time") if isinstance(last_d, dict) else getattr(last_d, "time", now_i)) or now_i)
                        real_r = round(net_pnl / risk_usd, 3)
                        self._conn.execute(
                            """
                            UPDATE trades SET status='CLOSED', closed_ts=?, exit_price=?,
                                realized_pnl_usd=?, realized_partial_usd=?, realized_r=?,
                                unrealized_pnl_usd=0.0, trail_phase='CLOSED'
                            WHERE id=?
                            """,
                            (ex_ts, ex_px, round(net_pnl, 2), round(net_pnl, 2), real_r, tid),
                        )
                        closed_events.append({"id": tid, "mode": "LIVE", "sym": sym, "tf": tf, "ticket": tk, "pnl": round(net_pnl, 2), "r": real_r})
                    elif still_open:
                        p = pos_by_tk.get(tk) or pos_by_tk.get(pos_id) or {}
                        pnl_f = float(p.get("pnl", 0.0) or 0.0)
                        sl_cur = float(p.get("sl") or row["trail_sl"] or orig_sl)
                        self._conn.execute(
                            "UPDATE trades SET status='OPEN', unrealized_pnl_usd=?, trail_sl=? WHERE id=?",
                            (round(pnl_f, 2), sl_cur, tid),
                        )
                    elif tk in ord_by_tk:
                        self._conn.execute("UPDATE trades SET status='PENDING', unrealized_pnl_usd=0.0 WHERE id=?", (tid,))
                    elif mt5_verified and tk > 0 and str(row["status"]) == "PENDING" and (now_i - int(row["opened_ts"])) > 60:
                        self._conn.execute(
                            "UPDATE trades SET status='CANCELLED', closed_ts=?, unrealized_pnl_usd=0.0, trail_phase='CANCELLED' WHERE id=?",
                            (now_i, tid),
                        )
                else:
                    q = tf_q_map.get((sym, tf)) or q_map.get(sym)
                    if not q or float(q.get("price", 0.0) or 0.0) <= 0:
                        continue
                    px = float(q["price"])
                    q_hi = float(q.get("high") or px)
                    q_lo = float(q.get("low") or px)
                    bar_cts = int(q.get("bar_close_ts") or 0)
                    last_cts = int(row["last_tf_cts"] or 0) if "last_tf_cts" in row.keys() else 0
                    stored_atr = float(row["closed_atr"] or 0.0) if "closed_atr" in row.keys() else 0.0
                    atr = float(q.get("atr14") or stored_atr or dist * 0.4)
                    cur_sl = float(row["trail_sl"] or orig_sl)
                    tp_px = float(row["tp_price"])
                    best_px = float(row["best_px"] or entry_px)
                    max_r = float(row["max_r"] or 0.0)
                    row_status = str(row["status"])

                    if row_status == "DRY_PENDING":
                        eval_ts = int(q.get("ts") or bar_cts or now_i)
                        if (eval_ts - int(row["opened_ts"])) > 96 * 3600:
                            self._conn.execute(
                                "UPDATE trades SET status='DRY_EXPIRED', closed_ts=?, unrealized_pnl_usd=0.0, trail_phase='DRY_EXPIRED' WHERE id=?",
                                (eval_ts, tid),
                            )
                            continue
                        touched = (q_lo <= entry_px) if is_long else (q_hi >= entry_px)
                        if not touched:
                            continue
                        # Passive limit touched; check conservative adverse SL on fill bar before holding DRY_OPEN
                        hit_sl_fill = (q_lo <= cur_sl) if is_long else (q_hi >= cur_sl)
                        if hit_sl_fill:
                            real_r = round(((cur_sl - entry_px) * d_sign) / dist, 3)
                            real_pnl = round(real_r * risk_usd, 2)
                            self._conn.execute(
                                """
                                UPDATE trades SET status='DRY_CLOSED', closed_ts=?, exit_price=?,
                                    realized_pnl_usd=?, realized_r=?, unrealized_pnl_usd=0.0,
                                    trail_phase='DRY_SL', closed_atr=?, last_tf_cts=?
                                WHERE id=?
                                """,
                                (eval_ts, cur_sl, real_pnl, real_r, atr, max(last_cts, bar_cts), tid),
                            )
                            closed_events.append({"id": tid, "mode": "DRY", "sym": sym, "tf": tf, "ticket": None, "pnl": real_pnl, "r": real_r})
                        else:
                            flt_r = ((px - entry_px) * d_sign) / dist
                            self._conn.execute(
                                "UPDATE trades SET status='DRY_OPEN', unrealized_pnl_usd=?, best_px=?, closed_atr=?, last_tf_cts=? WHERE id=?",
                                (round(flt_r * risk_usd, 2), entry_px, atr, max(last_cts, bar_cts), tid),
                            )
                        continue

                    # F-03/F-08: When closed TF bar boundaries are supplied, advance Chandelier only at new TF closes
                    if bar_cts > 0 and bar_cts <= last_cts:
                        flt_r = ((px - entry_px) * d_sign) / dist
                        self._conn.execute(
                            "UPDATE trades SET unrealized_pnl_usd=? WHERE id=?",
                            (round(flt_r * risk_usd, 2), tid),
                        )
                        continue

                    hit_sl = (q_lo <= cur_sl) if is_long else (q_hi >= cur_sl)
                    hit_tp = (q_hi >= tp_px) if is_long else (q_lo <= tp_px)
                    if hit_tp or hit_sl:
                        # Conservative adverse-first tie-break matches _chand_loop_nb
                        ex_px = cur_sl if hit_sl else tp_px
                        real_r = round(((ex_px - entry_px) * d_sign) / dist, 3)
                        real_pnl = round(real_r * risk_usd, 2)
                        phase = "DRY_TP" if (hit_tp and not hit_sl) else ("DRY_TRAIL_WIN" if real_r > 0 else "DRY_SL")
                        self._conn.execute(
                            """
                            UPDATE trades SET status='DRY_CLOSED', closed_ts=?, exit_price=?,
                                realized_pnl_usd=?, realized_r=?, unrealized_pnl_usd=0.0,
                                trail_phase=?, closed_atr=?, last_tf_cts=?
                            WHERE id=?
                            """,
                            (int(q.get("ts") or bar_cts or now_i), ex_px, real_pnl, real_r, phase, atr, max(last_cts, bar_cts), tid),
                        )
                        closed_events.append({"id": tid, "mode": "DRY", "sym": sym, "tf": tf, "ticket": None, "pnl": real_pnl, "r": real_r})
                    else:
                        fav_px = max(px, q_hi) if is_long else min(px, q_lo)
                        new_sl, new_max_r, new_best, new_phase = compute_chandelier_trail_sl(
                            side, entry_px, orig_sl, cur_sl, best_px, atr, fav_px, max_r_seen=max_r
                        )
                        flt_r = ((px - entry_px) * d_sign) / dist
                        flt_pnl = round(flt_r * risk_usd, 2)
                        self._conn.execute(
                            """
                            UPDATE trades SET unrealized_pnl_usd=?, max_r=?, best_px=?, trail_sl=?, trail_phase=?, closed_atr=?, last_tf_cts=?
                            WHERE id=?
                            """,
                            (flt_pnl, round(new_max_r, 4), new_best, new_sl, new_phase, atr, max(last_cts, bar_cts), tid),
                        )
            self._conn.commit()

        for ev in closed_events:
            self.append_log(
                level="TRADE",
                mode=ev["mode"],
                event_type="CLOSE",
                sym=ev["sym"],
                tf=ev["tf"],
                message=f"{ev['mode']} CLOSED {ev['sym']} {ev['tf']} PnL=${ev['pnl']:+.2f} ({ev['r']:+.2f}R)",
                payload=ev,
            )
        return closed_events

    def get_dashboard_snapshot(self, log_limit: int = 120, trade_limit: int = 120) -> dict[str, Any]:
        with self._lock:
            exec_enabled = self.get_execution_enabled()
            exec_toggled_ts = self.get_execution_toggled_ts()
            trade_rows = [
                dict(r) for r in self._conn.execute(
                    "SELECT * FROM trades ORDER BY opened_ts DESC, id DESC LIMIT ?", (int(trade_limit),)
                ).fetchall()
            ]
            all_rows = self._conn.execute(
                "SELECT mode, status, realized_pnl_usd, unrealized_pnl_usd FROM trades"
            ).fetchall()
            log_rows = [
                dict(r) for r in self._conn.execute(
                    "SELECT * FROM trading_logs ORDER BY id DESC LIMIT ?", (int(log_limit),)
                ).fetchall()
            ]
            latest_snap = self.get_kv("latest_snapshot", {}) or {}
            breaker_state = self.get_kv("breaker_state", {}) or {}

        for tr in trade_rows:
            try:
                tr["fp_signals_aligned"] = json.loads(tr.get("fp_signals_json") or "[]")
            except Exception:
                tr["fp_signals_aligned"] = []

        live_closed_pnls = [float(r["realized_pnl_usd"]) for r in all_rows if r["mode"] == "LIVE" and r["status"] == "CLOSED"]
        live_flt = sum(float(r["unrealized_pnl_usd"]) for r in all_rows if r["mode"] == "LIVE" and r["status"] == "OPEN")
        dry_closed_pnls = [float(r["realized_pnl_usd"]) for r in all_rows if r["mode"] == "DRY" and r["status"] == "DRY_CLOSED"]
        dry_flt = sum(float(r["unrealized_pnl_usd"]) for r in all_rows if r["mode"] == "DRY" and r["status"] == "DRY_OPEN")

        lw = sum(1 for p in live_closed_pnls if p > 0)
        ll = sum(1 for p in live_closed_pnls if p <= 0)
        dw = sum(1 for p in dry_closed_pnls if p > 0)
        dl = sum(1 for p in dry_closed_pnls if p <= 0)
        all_closed = live_closed_pnls + dry_closed_pnls
        ow = lw + dw
        ol = ll + dl

        pnl_summary = {
            "live_closed_pnl_usd": round(sum(live_closed_pnls), 2),
            "live_floating_pnl_usd": round(live_flt, 2),
            "live_total_pnl_usd": round(sum(live_closed_pnls) + live_flt, 2),
            "live_trades": sum(1 for r in all_rows if r["mode"] == "LIVE"),
            "live_open": sum(1 for r in all_rows if r["mode"] == "LIVE" and r["status"] == "OPEN"),
            "live_pending": sum(1 for r in all_rows if r["mode"] == "LIVE" and r["status"] == "PENDING"),
            "live_wins": lw,
            "live_losses": ll,
            "live_wr_pct": round(lw / len(live_closed_pnls) * 100.0, 1) if live_closed_pnls else 0.0,
            "live_pf": _safe_pf(live_closed_pnls),
            "dry_closed_pnl_usd": round(sum(dry_closed_pnls), 2),
            "dry_floating_pnl_usd": round(dry_flt, 2),
            "dry_total_pnl_usd": round(sum(dry_closed_pnls) + dry_flt, 2),
            "dry_trades": sum(1 for r in all_rows if r["mode"] == "DRY"),
            "dry_open": sum(1 for r in all_rows if r["mode"] == "DRY" and r["status"] == "DRY_OPEN"),
            "dry_pending": sum(1 for r in all_rows if r["mode"] == "DRY" and r["status"] == "DRY_PENDING"),
            "dry_wins": dw,
            "dry_losses": dl,
            "dry_wr_pct": round(dw / len(dry_closed_pnls) * 100.0, 1) if dry_closed_pnls else 0.0,
            "dry_pf": _safe_pf(dry_closed_pnls),
            "overall_wins": ow,
            "overall_losses": ol,
            "overall_wr_pct": round(ow / len(all_closed) * 100.0, 1) if all_closed else 0.0,
            "overall_pf": _safe_pf(all_closed),
        }
        return {
            "execution_enabled": exec_enabled,
            "execution_toggled_ts": exec_toggled_ts,
            "breaker_state": breaker_state,
            "pnl_summary": pnl_summary,
            "db_trades": trade_rows,
            "trading_logs": log_rows,
            "latest_snapshot": latest_snap,
        }

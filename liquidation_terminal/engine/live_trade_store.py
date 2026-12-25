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
                ("mae_r", "REAL NOT NULL DEFAULT 0.0"),
                ("mark_price", "REAL"),
                ("filled_ts", "INTEGER"),
                ("est_cost_usd", "REAL NOT NULL DEFAULT 0.0"),
                ("exit_reason", "TEXT NOT NULL DEFAULT ''"),
                ("sudo_tp_hit", "INTEGER NOT NULL DEFAULT 0"),
                ("sudo_tp_ts", "INTEGER"),
                ("sudo_tp_r", "REAL NOT NULL DEFAULT 1.25"),
                ("spike_at", "INTEGER"),
                ("confirm_bar_at", "INTEGER"),
                ("z_score", "REAL"),
                ("liq_usd", "REAL"),
                ("fr_bps", "REAL"),
                ("cluster_rank", "INTEGER"),
                ("cluster_size", "INTEGER"),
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

    def get_ledger_revision(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM engine_settings WHERE key = 'ledger_revision'"
            ).fetchone()
            try:
                return int(row["value"]) if row else 0
            except Exception:
                return 0

    def _bump_ledger_revision_locked(self, now_ts: int | None = None) -> int:
        row = self._conn.execute(
            "SELECT value FROM engine_settings WHERE key = 'ledger_revision'"
        ).fetchone()
        try:
            nxt = (int(row["value"]) if row else 0) + 1
        except Exception:
            nxt = 1
        self._conn.execute(
            """
            INSERT INTO engine_settings(key, value, updated_at)
            VALUES('ledger_revision', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (str(nxt), _utc_iso(int(time.time() if now_ts is None else now_ts))),
        )
        return nxt

    def get_punched_cluster_counts_live(self) -> dict[int, int]:
        """Count already-punched LIVE rows per 30m confirm_bar_at across polls and restarts."""
        counts: dict[int, int] = {}
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT trade_key, confirm_bar_at FROM trades
                WHERE mode = 'LIVE' AND status NOT IN ('CANCELLED', 'DRY_ARCHIVED')
                """
            ).fetchall()
            for r in rows:
                cb = int(r["confirm_bar_at"] or 0)
                if cb <= 0:
                    tk_s = str(r["trade_key"] or "")
                    tail = tk_s.rsplit(":", 1)[-1]
                    if tail.isdigit():
                        cb = int(tail)
                if cb > 0:
                    counts[cb] = counts.get(cb, 0) + 1
        return counts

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

    def get_paper_equity_usd(self, default: float = 10000.0) -> float:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM engine_settings WHERE key = 'paper_equity_usd'"
            ).fetchone()
        if row:
            try:
                val = float(row["value"])
                if math.isfinite(val) and val > 0.0:
                    return round(val, 2)
            except Exception:
                pass
        return round(float(default), 2)

    def set_paper_equity_usd(self, equity_usd: float, actor: str = "ui", now_ts: int | None = None) -> dict[str, Any]:
        val = float(equity_usd)
        if not math.isfinite(val) or val < 100.0 or val > 10_000_000.0:
            raise ValueError("paper_equity_usd must be between $100 and $10,000,000")
        clean = round(val, 2)
        now_i = int(time.time() if now_ts is None else now_ts)
        now_s = _utc_iso(now_i)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO engine_settings(key, value, updated_at)
                VALUES('paper_equity_usd', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (f"{clean:.2f}", now_s),
            )
            self._conn.commit()
        self.append_log(
            level="INFO",
            mode="DRY",
            event_type="CONFIG",
            message=f"Dry-Run paper starting equity set to ${clean:,.2f} by {actor}",
            payload={"paper_equity_usd": clean, "actor": actor},
            ts=now_i,
        )
        return {"ok": True, "paper_equity_usd": clean, "updated_at": now_s}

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
            if enabled:
                # Re-anchor intraday drawdown when explicitly armed so an older peak does not re-trip immediately.
                self._conn.execute("DELETE FROM kv_state WHERE key = 'dd_anchor'")
            self._conn.commit()
        if enabled:
            self.set_kv(
                "breaker_state",
                {"armed": True, "dd_pct": 0.0, "peak_eq": 0.0, "toggled_ts": int(tog_ts), "tripped": None},
            )
        self.append_log(
            level="WARN" if enabled else "INFO",
            mode=mode_lbl,
            event_type="TOGGLE",
            message=f"Execution switch turned {'ON (LIVE MT5 PUNCH)' if enabled else 'OFF (DRY RUN · LOG ONLY)'} by {actor}",
            payload={"execution_enabled": bool(enabled), "actor": actor, "toggled_ts": int(tog_ts)},
            ts=now_i,
        )
        return {"ok": True, "execution_enabled": bool(enabled), "mode": mode_lbl, "updated_at": now_s, "execution_toggled_ts": int(tog_ts)}

    def enable_execution_on_boot(self, now_ts: int | None = None) -> None:
        now_i = int(time.time() if now_ts is None else now_ts)
        now_s = _utc_iso(now_i)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO engine_settings(key, value, updated_at)
                VALUES('execution_enabled', '1', ?)
                ON CONFLICT(key) DO UPDATE SET value='1', updated_at=excluded.updated_at
                """,
                (now_s,),
            )
            self._conn.execute(
                """
                INSERT INTO engine_settings(key, value, updated_at)
                VALUES('execution_toggled_ts', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (str(now_i), now_s),
            )
            self._conn.execute("DELETE FROM kv_state WHERE key = 'dd_anchor'")
            self._conn.commit()
        self.set_kv(
            "breaker_state",
            {"armed": True, "dd_pct": 0.0, "peak_eq": 0.0, "toggled_ts": now_i, "tripped": None, "auto_disarm": False},
        )
        self.append_log(
            level="INFO",
            mode="LIVE",
            event_type="BOOT",
            message="Terminal launched with MT5 execution ON (default LIVE mode); SQLite trade ledger & PnL restored.",
            ts=now_i,
        )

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
        auto_disarm: bool = True,
        daily_loss_cap_usd: float | None = None,
        day_start_eq_override: float | None = None,
    ) -> tuple[bool, str | None]:
        """Track intraday DD / EOD daily loss / streak telemetry; halt entries safely on breach."""
        now_i = int(time.time() if now_ts is None else now_ts)
        utc_day = datetime.fromtimestamp(now_i, tz=timezone.utc).strftime("%Y-%m-%d")
        raw_eq = float(equity_usd) if equity_usd is not None else 0.0
        eq = raw_eq if math.isfinite(raw_eq) and raw_eq > 0.0 else 0.0
        anc = self.get_kv("dd_anchor", {}) or {}
        daily_anc = self.get_kv("daily_eq_anchor", {}) or {}
        dd_pct = 0.0
        daily_drop_usd = 0.0
        same_day = anc.get("day") == utc_day
        daily_same_day = daily_anc.get("day") == utc_day
        peak_eq = float(anc.get("peak_eq", 0.0) or 0.0) if same_day else 0.0
        day_start_eq = float(anc.get("day_start_eq", 0.0) or 0.0) if same_day else 0.0
        if daily_same_day:
            day_start_eq = max(day_start_eq, float(daily_anc.get("day_start_eq", 0.0) or 0.0))

        if eq > 0.0:
            if (not same_day) or peak_eq <= 0.0:
                peak_eq = eq
                if day_start_eq <= 0.0:
                    day_start_eq = eq
            else:
                peak_eq = max(peak_eq, eq)
                if day_start_eq <= 0.0:
                    day_start_eq = eq
            if day_start_eq_override is not None:
                ov = float(day_start_eq_override)
                if math.isfinite(ov) and ov > 0.0:
                    day_start_eq = max(day_start_eq, round(ov, 2))
            # Keep daily_eq_anchor/day_start_eq strictly for daily_drop_usd & DAILY_LOSS_HALT;
            # never pull a pre-rearm day_start_eq back into peak_eq after dd_anchor was cleared.
            self.set_kv("dd_anchor", {
                "day": utc_day,
                "day_start_eq": round(day_start_eq, 2),
                "peak_eq": round(peak_eq, 2),
                "last_eq": round(eq, 2),
            })
            self.set_kv("daily_eq_anchor", {
                "day": utc_day,
                "day_start_eq": round(day_start_eq, 2),
            })
            dd_pct = max(0.0, (peak_eq - eq) / max(peak_eq, 1e-9) * 100.0)
            daily_drop_usd = max(0.0, day_start_eq - eq)

        if not self.get_execution_enabled():
            self.set_kv("breaker_state", {
                "armed": False,
                "dd_pct": round(dd_pct, 2),
                "day_start_eq": round(day_start_eq, 2),
                "daily_drop_usd": round(daily_drop_usd, 2),
                "peak_eq": round(peak_eq, 2),
                "tripped": None,
            })
            return False, None

        toggled_ts = self.get_execution_toggled_ts()
        reason: str | None = None
        actor = "breaker"
        if eq > 0.0 and daily_loss_cap_usd is not None and float(daily_loss_cap_usd) > 0.0 and daily_drop_usd >= float(daily_loss_cap_usd):
            reason = f"DAILY_LOSS_HALT(-${daily_drop_usd:.2f}>=-${float(daily_loss_cap_usd):.0f})"
            actor = "daily_loss_breaker"
        elif eq > 0.0 and dd_pct >= float(dd_limit_pct):
            reason = f"INTRADAY_DD_BREAKER(-{dd_pct:.2f}%>=-{dd_limit_pct:.1f}%)"
            actor = "dd_breaker"
        elif toggled_ts > 0 and (now_i - toggled_ts) >= int(ttl_sec):
            reason = f"SESSION_TTL_EXPIRED({(now_i - toggled_ts)/3600:.1f}h>={ttl_sec/3600:.0f}h)"
            actor = "ttl_breaker"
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

        if reason and auto_disarm:
            self.set_execution_enabled(False, actor=actor, now_ts=now_i)
            self.append_log(
                level="WARN",
                mode="DRY",
                event_type="BREAKER",
                message=f"Auto-disarmed execution ({actor}): {reason}. Manual re-arm required.",
                payload={"actor": actor, "reason": reason, "dd_pct": round(dd_pct, 2), "daily_drop_usd": round(daily_drop_usd, 2), "peak_eq": round(peak_eq, 2), "equity": round(eq, 2)},
                ts=now_i,
            )
            self.set_kv("breaker_state", {
                "armed": False,
                "dd_pct": round(dd_pct, 2),
                "day_start_eq": round(day_start_eq, 2),
                "daily_drop_usd": round(daily_drop_usd, 2),
                "peak_eq": round(peak_eq, 2),
                "daily_halted": bool(str(reason).startswith("DAILY_LOSS_HALT")),
                "tripped": reason,
                "tripped_ts": now_i,
            })
            return False, reason

        self.set_kv(
            "breaker_state",
            {
                "armed": True,
                "dd_pct": round(dd_pct, 2),
                "day_start_eq": round(day_start_eq, 2),
                "daily_drop_usd": round(daily_drop_usd, 2),
                "peak_eq": round(peak_eq, 2),
                "toggled_ts": toggled_ts,
                "daily_halted": bool(reason and str(reason).startswith("DAILY_LOSS_HALT")),
                "tripped": None,
                "advisory": reason,
                "auto_disarm": bool(auto_disarm),
            },
        )
        return True, None

    def live_account_epoch_ts(self) -> int:
        """Start of the connected MT5 account's own history (0 = unknown, no scoping).

        The ledger outlives accounts: LIVE rows opened before this timestamp were traded on a
        previous login and must not count toward this account's statistics or cooldowns.
        """
        epoch = self.get_kv("live_account_epoch", {}) or {}
        try:
            return max(0, int(epoch.get("ts") or 0)) if isinstance(epoch, dict) else 0
        except (TypeError, ValueError):
            return 0

    def has_symbol_loss_cooldown(self, sym: str, now_ts: int, streak: int = 3, cooldown_sec: int = 24 * 3600) -> bool:
        """Return True when `sym` suffered `streak` consecutive LIVE losses within `cooldown_sec` (Q-8)."""
        epoch_ts = self.live_account_epoch_ts()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT realized_pnl_usd, closed_ts FROM trades
                WHERE mode='LIVE' AND status='CLOSED' AND sym=? AND opened_ts >= ?
                ORDER BY closed_ts DESC, id DESC LIMIT ?
                """,
                (sym, epoch_ts, int(streak)),
            ).fetchall()
        if len(rows) < int(streak):
            return False
        if not all(float(r["realized_pnl_usd"] or 0.0) < 0.0 for r in rows):
            return False
        last_close = int(rows[0]["closed_ts"] or 0)
        return last_close > 0 and (int(now_ts) - last_close) < int(cooldown_sec)

    def last_symbol_sl_ts(self, sym: str, cooldown_sec: int = 12 * 3600, now_ts: int | None = None) -> int | None:
        """Return the latest active (DRY_CLOSED or current-epoch LIVE) SL close timestamp for `sym` within `cooldown_sec`."""
        clean = str(sym or "").upper().strip()
        if clean.endswith("USDT") and len(clean) > 4:
            clean = clean[:-4]
        if not clean:
            return None
        now_i = int(time.time() if now_ts is None else now_ts)
        since_ts = max(0, now_i - max(0, int(cooldown_sec)))
        epoch_ts = self.live_account_epoch_ts()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT MAX(closed_ts) AS last_sl_ts FROM trades
                WHERE sym IN (?, ?)
                  AND closed_ts IS NOT NULL
                  AND closed_ts >= ?
                  AND exit_reason != 'CLUSTER_CAPPED'
                  AND realized_r IS NOT NULL AND realized_r < 0.0
                  AND (
                    (mode='DRY' AND status='DRY_CLOSED')
                    OR (mode='LIVE' AND status='CLOSED' AND opened_ts >= ?)
                  )
                """,
                (clean, f"{clean}USDT", since_ts, epoch_ts),
            ).fetchone()
        if not row or row["last_sl_ts"] is None:
            return None
        ts_val = int(row["last_sl_ts"])
        return ts_val if ts_val > 0 else None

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

    def update_kv_dict(self, key: str, updates: dict[str, Any]) -> None:
        """Atomically patch top-level fields of a JSON dict stored in kv_state."""
        now_s = _utc_iso()
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM kv_state WHERE key = ?", (key,)).fetchone()
            if not row:
                return
            try:
                cur = json.loads(row["value_json"])
            except Exception:
                return
            if not isinstance(cur, dict):
                return
            cur.update(updates)
            raw = json.dumps(cur, separators=(",", ":"))
            self._conn.execute(
                "UPDATE kv_state SET value_json=?, updated_at=? WHERE key=?",
                (raw, now_s, key),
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
        *,
        commit: bool = True,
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
            if commit:
                self._conn.commit()

    def mark_dry_ticks(self, quotes: dict[str, float] | None = None, *, evaluate_z2: bool = True) -> list[dict[str, Any]]:
        """Tick-only mark-to-market for open/pending DRY trades.

        Unlike update_open_marks (bar-close lifecycle: fills, SL/TP, Chandelier trail),
        this ONLY refreshes mark_price + unrealized_pnl_usd so the UI dry PnL moves
        continuously between engine scan cycles. It never executes, fills, trails,
        or mutates trade lifecycle in any way, and it never touches LIVE rows.
        """
        now_ts_usd = float(time.time())
        q_map: dict[str, float] = {}
        for k, v in (quotes or {}).items():
            try:
                fv = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(fv) and fv > 0:
                q_map[str(k).upper()] = fv
        out: list[dict[str, Any]] = []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM trades WHERE status IN ('DRY_OPEN','DRY_PENDING')"
            ).fetchall()
            for row in rows:
                tid = int(row["id"])
                sym = str(row["sym"]).upper()
                side = str(row["side"]).lower()
                is_long = side == "long"
                d_sign = 1.0 if is_long else -1.0
                entry_px = float(row["entry_price"])
                orig_sl = float(row["orig_sl_price"])
                risk_usd = max(float(row["risk_usd"]), 0.01)
                status = str(row["status"])
                px = q_map.get(sym, 0.0)
                if px <= 0:
                    try:
                        px = float(row["mark_price"] or 0.0)
                    except (TypeError, ValueError):
                        px = 0.0
                if px <= 0:
                    try:
                        px = float(entry_px)
                    except (TypeError, ValueError):
                        continue
                dist = max(abs(entry_px - orig_sl), 1e-9)
                sudo_r_thr = float(row["sudo_tp_r"] or 1.25) if "sudo_tp_r" in row.keys() else 1.25
                cur_max_r = float(row["max_r"] or 0.0)
                cur_mae_r = float(row["mae_r"] or 0.0) if "mae_r" in row.keys() else 0.0
                cur_sudo = bool(int(row["sudo_tp_hit"] or 0)) if "sudo_tp_hit" in row.keys() else False
                cur_sudo_ts = row["sudo_tp_ts"] if "sudo_tp_ts" in row.keys() else None
                setup_s = str(row["setup_type"] or "")
                tp_px = float(row["tp_price"])
                if status == "DRY_OPEN":
                    r_now = ((px - entry_px) * d_sign) / dist
                    upnl = round(r_now * risk_usd, 2)
                    is_z2_setup = setup_s in ("30M_DUAL_Z2_SQZ", "30M_LIQ_Z2_SH", "30M_LIQ_Z2_F3_SH", "30M_LIQ_Z2_4H_E89")
                    can_track_excursion = evaluate_z2 or not is_z2_setup
                    next_max_r = max(cur_max_r, r_now) if can_track_excursion else cur_max_r
                    next_mae_r = min(cur_mae_r, r_now) if can_track_excursion else cur_mae_r
                    next_sudo = cur_sudo or (can_track_excursion and r_now >= sudo_r_thr)
                    next_sudo_ts = cur_sudo_ts if cur_sudo else (int(now_ts_usd) if next_sudo else None)

                    hit_live_tp = evaluate_z2 and is_z2_setup and ((px >= tp_px) if is_long else (px <= tp_px))
                    hit_live_sl = evaluate_z2 and is_z2_setup and ((px <= orig_sl) if is_long else (px >= orig_sl))
                    if hit_live_sl or hit_live_tp:
                        if hit_live_sl:
                            ex_px = orig_sl
                            real_r = -1.0
                            reason_lbl = "SUDO_TP_HIT" if next_sudo else "SL_HIT"
                        else:
                            ex_px = tp_px
                            real_r = round(((tp_px - entry_px) * d_sign) / dist, 3)
                            reason_lbl = "FULL_TP_HIT"
                            next_sudo = True
                            if next_sudo_ts is None:
                                next_sudo_ts = int(now_ts_usd)
                            next_max_r = max(next_max_r, real_r)
                        real_pnl = round(real_r * risk_usd, 2)
                        self._conn.execute(
                            """
                            UPDATE trades SET status='DRY_CLOSED', closed_ts=?, exit_price=?, mark_price=?,
                                realized_pnl_usd=?, realized_r=?, max_r=?, mae_r=?,
                                sudo_tp_hit=?, sudo_tp_ts=?, unrealized_pnl_usd=0.0,
                                trail_phase=?, exit_reason=?
                            WHERE id=? AND status='DRY_OPEN'
                            """,
                            (
                                int(now_ts_usd), ex_px, ex_px, real_pnl, real_r,
                                round(next_max_r, 4), round(next_mae_r, 4),
                                1 if next_sudo else 0, next_sudo_ts,
                                reason_lbl, reason_lbl, tid,
                            ),
                        )
                        out.append({
                            "id": tid, "sym": sym, "tf": str(row["tf"]),
                            "setup_type": setup_s,
                            "side": "long" if is_long else "short", "status": "DRY_CLOSED",
                            "entry_price": entry_px, "sl_price": orig_sl,
                            "tp_price": tp_px, "risk_usd": risk_usd,
                            "mark_price": ex_px, "exit_price": ex_px,
                            "unrealized_pnl_usd": 0.0, "realized_pnl_usd": real_pnl,
                            "r_now": real_r, "realized_r": real_r,
                            "max_r": round(next_max_r, 4), "mae_r": round(next_mae_r, 4),
                            "sudo_tp_hit": next_sudo, "sudo_tp_ts": next_sudo_ts,
                            "exit_reason": reason_lbl,
                            "confirm_bar_at": row["confirm_bar_at"] if "confirm_bar_at" in row.keys() else None,
                            "spike_at": row["spike_at"] if "spike_at" in row.keys() else None,
                            "ts": now_ts_usd,
                        })
                        continue

                    self._conn.execute(
                        """
                        UPDATE trades SET unrealized_pnl_usd=?, mark_price=?,
                            max_r=?, mae_r=?, sudo_tp_hit=?, sudo_tp_ts=?
                        WHERE id=? AND status='DRY_OPEN'
                        """,
                        (
                            upnl, px,
                            round(next_max_r, 4), round(next_mae_r, 4),
                            1 if next_sudo else 0, next_sudo_ts, tid,
                        ),
                    )
                    out.append({
                        "id": tid, "sym": sym, "tf": str(row["tf"]),
                        "setup_type": setup_s,
                        "side": "long" if is_long else "short", "status": status,
                        "entry_price": entry_px, "sl_price": float(row["sl_price"]),
                        "tp_price": tp_px, "risk_usd": risk_usd,
                        "mark_price": px, "unrealized_pnl_usd": upnl,
                        "r_now": round(r_now, 3),
                        "max_r": round(next_max_r, 4), "mae_r": round(next_mae_r, 4),
                        "sudo_tp_hit": next_sudo, "sudo_tp_ts": next_sudo_ts,
                        "exit_reason": str(row["exit_reason"] or "") if "exit_reason" in row.keys() else "",
                        "confirm_bar_at": row["confirm_bar_at"] if "confirm_bar_at" in row.keys() else None,
                        "spike_at": row["spike_at"] if "spike_at" in row.keys() else None,
                        "ts": now_ts_usd,
                    })
                else:
                    self._conn.execute(
                        "UPDATE trades SET mark_price=? WHERE id=? AND status='DRY_PENDING'",
                        (px, tid),
                    )
                    out.append({
                        "id": tid, "sym": sym, "tf": str(row["tf"]),
                        "setup_type": setup_s,
                        "side": "long" if is_long else "short", "status": status,
                        "entry_price": entry_px, "sl_price": float(row["sl_price"]),
                        "tp_price": tp_px, "risk_usd": risk_usd,
                        "mark_price": px, "unrealized_pnl_usd": 0.0,
                        "r_now": round(((px - entry_px) * d_sign) / dist, 3), "ts": now_ts_usd,
                    })
            self._conn.commit()
        return out

    @staticmethod
    def _norm_active_syms(
        active_syms: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None,
    ) -> frozenset[str] | None:
        if active_syms is None:
            return None
        out: set[str] = set()
        for s in active_syms:
            su = str(s or "").upper().strip()
            if su.endswith("USDT") and len(su) > 4:
                su = su[:-4]
            if su:
                out.add(su)
        return frozenset(out)

    def get_dry_pnl_summary(
        self,
        *,
        active_syms: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Light dry-PnL summary (no logs/trades payloads) for high-frequency UI polling."""
        row = None
        dry_row = None
        snap = None
        mt5_book = None
        epoch_ts = self.live_account_epoch_ts()
        active_set = self._norm_active_syms(active_syms)
        with self._lock:
            if active_set is None:
                dry_where = ""
                dry_params: tuple[Any, ...] = ()
            elif not active_set:
                dry_where = " AND 1=0"
                dry_params = ()
            else:
                syms_s = sorted(active_set)
                ph = ",".join("?" for _ in syms_s)
                dry_where = f" AND (CASE WHEN UPPER(sym) LIKE '%USDT' AND LENGTH(sym) > 4 THEN SUBSTR(UPPER(sym), 1, LENGTH(sym)-4) ELSE UPPER(sym) END) IN ({ph})"
                dry_params = tuple(syms_s)
            dry_row = self._conn.execute(
                f"""
                SELECT
                    COALESCE(SUM(CASE WHEN status='DRY_CLOSED' THEN realized_pnl_usd ELSE 0.0 END), 0.0) AS dry_closed,
                    COALESCE(SUM(CASE WHEN status='DRY_OPEN' THEN unrealized_pnl_usd ELSE 0.0 END), 0.0) AS dry_flt,
                    COALESCE(SUM(CASE WHEN status='DRY_CLOSED' THEN est_cost_usd ELSE 0.0 END), 0.0) AS dry_costs,
                    SUM(CASE WHEN status='DRY_OPEN' THEN 1 ELSE 0 END) AS dry_open,
                    SUM(CASE WHEN status='DRY_PENDING' THEN 1 ELSE 0 END) AS dry_pending,
                    SUM(CASE WHEN status='DRY_CLOSED' THEN 1 ELSE 0 END) AS dry_closed_n
                FROM trades
                WHERE mode='DRY' AND status IN ('DRY_OPEN', 'DRY_PENDING', 'DRY_CLOSED'){dry_where}
                """,
                dry_params,
            ).fetchone()
            row = self._conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN mode='LIVE' AND status='CLOSED' AND opened_ts >= ? THEN realized_pnl_usd ELSE 0.0 END), 0.0) AS live_closed,
                    SUM(CASE WHEN mode='LIVE' AND opened_ts < ? THEN 1 ELSE 0 END) AS live_prior_n,
                    COALESCE(SUM(CASE WHEN mode='LIVE' AND status='OPEN' THEN unrealized_pnl_usd ELSE 0.0 END), 0.0) AS live_flt
                FROM trades
                """,
                (epoch_ts, epoch_ts),
            ).fetchone()
            snap = self.get_kv("latest_snapshot", {}) or {}
            mt5_book = self.get_kv("mt5_live_book", {}) or {}
        closed = round(float(dry_row["dry_closed"] or 0.0), 2)
        flt = round(float(dry_row["dry_flt"] or 0.0), 2)
        costs = round(float(dry_row["dry_costs"] or 0.0), 2)
        mt5_st = (snap.get("mt5_status") if isinstance(snap, dict) else None) or {}
        mt5_conn = bool(mt5_book.get("connected") if mt5_book else (mt5_st.get("connected") and mt5_st.get("account_match")))
        mt5_flt = round(float(mt5_book.get("floating_pnl_usd") if mt5_book and "floating_pnl_usd" in mt5_book else (mt5_st.get("floating_profit") or 0.0)), 2)
        mt5_cls = round(float(mt5_book.get("closed_pnl_usd") if mt5_book and "closed_pnl_usd" in mt5_book else (mt5_st.get("closed_pnl") or row["live_closed"] or 0.0)), 2)
        mt5_cnt = int(mt5_book.get("open_count") if mt5_book and "open_count" in mt5_book else len((snap.get("open_positions") if isinstance(snap, dict) else None) or []))
        return {
            "dry_closed_pnl_usd": closed,
            "dry_floating_pnl_usd": flt,
            "dry_total_pnl_usd": round(closed + flt, 2),
            "dry_est_costs_usd": costs,
            "dry_net_after_cost_usd": round(closed + flt - costs, 2),
            "dry_open": int(dry_row["dry_open"] or 0),
            "dry_pending": int(dry_row["dry_pending"] or 0),
            "dry_closed": int(dry_row["dry_closed_n"] or 0),
            "live_closed_pnl_usd": round(float(row["live_closed"] or 0.0), 2),
            "live_floating_pnl_usd": round(float(row["live_flt"] or 0.0), 2),
            "live_total_pnl_usd": round(float(row["live_closed"] or 0.0) + float(row["live_flt"] or 0.0), 2),
            "live_prior_account_trades": int(row["live_prior_n"] or 0),
            "mt5_connected": mt5_conn,
            "mt5_open_count": mt5_cnt,
            "mt5_floating_pnl_usd": mt5_flt,
            "mt5_closed_pnl_usd": mt5_cls,
            "mt5_total_pnl_usd": round(mt5_cls + mt5_flt, 2),
            "mt5_equity_usd": round(float(mt5_book.get("equity_usd") if mt5_book and "equity_usd" in mt5_book else (mt5_st.get("equity") or 0.0)), 2),
            "mt5_balance_usd": round(float(mt5_book.get("balance_usd") if mt5_book and "balance_usd" in mt5_book else (mt5_st.get("balance") or 0.0)), 2),
            "mt5_margin_free_usd": round(float(mt5_book.get("margin_free_usd") if mt5_book and "margin_free_usd" in mt5_book else (mt5_st.get("margin_free") or 0.0)), 2),
            "mt5_engine_floating_pnl_usd": round(float(mt5_book.get("engine_floating_pnl_usd") or row["live_flt"] or 0.0), 2),
            "mt5_manual_floating_pnl_usd": round(float(mt5_book.get("manual_floating_pnl_usd") or 0.0), 2),
            "ts": int(time.time()),
        }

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
        confirm_bar_at: int = 0,
        position_id: int | None = None,
        spike_at: int | None = None,
        z_score: float | None = None,
        liq_usd: float | None = None,
        fr_bps: float | None = None,
    ) -> int:
        mode_u = mode.upper()
        ord_u = str(order_type).upper()
        if mode_u == "DRY":
            status = "DRY_OPEN" if ord_u == "MARKET" else "DRY_PENDING"
        else:
            status = "OPEN" if ord_u == "MARKET" else "PENDING"
        fp_json = json.dumps(fp_signals or [], separators=(",", ":"))
        atr_v = float(closed_atr) if closed_atr is not None else round(abs(float(entry_price) - float(sl_price)) * 0.35, 8)
        fill_ts_init = int(opened_ts) if status in ("OPEN", "DRY_OPEN") else None
        mark_init = float(entry_price) if status in ("OPEN", "DRY_OPEN") else None
        est_cost_init = round(max(0.02, float(risk_usd) * 0.035), 2) if mode_u == "DRY" else 0.0
        if status == "PENDING":
            pos_id_val = None
        else:
            pos_id_val = int(position_id) if position_id else (int(ticket) if ticket else None)
        cb_val = int(confirm_bar_at) if confirm_bar_at else None
        sp_val = int(spike_at) if spike_at else None
        z_val = float(z_score) if z_score is not None and math.isfinite(float(z_score)) else None
        liq_val = float(liq_usd) if liq_usd is not None and math.isfinite(float(liq_usd)) else None
        fr_val = float(fr_bps) if fr_bps is not None and math.isfinite(float(fr_bps)) else None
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
                    trail_rule, trail_phase, fp_signals_json, notes, closed_atr, last_tf_cts,
                    filled_ts, mark_price, est_cost_usd, confirm_bar_at,
                    spike_at, z_score, liq_usd, fr_bps
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'INIT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trade_key, mode_u, sym, mt5_symbol, tf, setup_type, side.lower(),
                    float(lots), float(entry_price), float(sl_price), float(tp_price),
                    float(sl_price), float(risk_usd),
                    float(expected_r) if expected_r is not None else None,
                    status, int(ticket) if ticket else None, pos_id_val,
                    int(opened_ts), float(entry_price), float(sl_price), trail_rule, fp_json, notes,
                    atr_v, int(opened_bar_cts or 0), fill_ts_init, mark_init, est_cost_init, cb_val,
                    sp_val, z_val, liq_val, fr_val,
                ),
            )
            self._bump_ledger_revision_locked(opened_ts)
            self._conn.commit()
            return int(cur.lastrowid)

    def manual_close_dry_trade(
        self,
        trade_id: int,
        exit_price: float | None = None,
        actor: str = "ui",
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        """Close an open DRY paper trade at mark/exit price or cancel a DRY_PENDING order."""
        now_i = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            row = self._conn.execute("SELECT * FROM trades WHERE id = ?", (int(trade_id),)).fetchone()
            if row is None:
                raise ValueError(f"Trade #{trade_id} not found")
            if str(row["mode"]).upper() != "DRY":
                raise ValueError("Manual paper close is restricted to DRY mode trades only")
            st = str(row["status"])
            sym = str(row["sym"])
            tf = str(row["tf"])
            setup_type = str(row["setup_type"])
            side = str(row["side"]).lower()
            entry_px = float(row["entry_price"])
            orig_sl = float(row["orig_sl_price"])
            risk_usd = max(float(row["risk_usd"]), 0.01)
            dist = max(abs(entry_px - orig_sl), 1e-9)
            d_sign = 1.0 if side == "long" else -1.0

            if st == "DRY_PENDING":
                self._conn.execute(
                    """
                    UPDATE trades SET status='DRY_CANCELLED', closed_ts=?, unrealized_pnl_usd=0.0,
                        trail_phase='DRY_CANCELLED', exit_reason='MANUAL_CANCEL'
                    WHERE id=?
                    """,
                    (now_i, int(trade_id)),
                )
                self._bump_ledger_revision_locked(now_i)
                self._conn.commit()
                self.append_log(
                    level="INFO",
                    mode="DRY",
                    event_type="DRY_CANCEL",
                    sym=sym,
                    tf=tf,
                    setup_type=setup_type,
                    message=f"DRY PENDING CANCELLED #{trade_id} {sym} {tf} {side.upper()} {setup_type} @ {entry_px:.6g} by {actor}",
                    payload={"id": int(trade_id), "actor": actor, "entry_price": entry_px},
                    ts=now_i,
                )
                return {"ok": True, "id": int(trade_id), "status": "DRY_CANCELLED", "realized_pnl_usd": 0.0}

            if st != "DRY_OPEN":
                raise ValueError(f"Trade #{trade_id} is already finalized ({st})")

            ex_px = float(exit_price) if (exit_price is not None and math.isfinite(float(exit_price)) and float(exit_price) > 0) else float(row["mark_price"] or entry_px)
            real_r = round(((ex_px - entry_px) * d_sign) / dist, 3)
            real_pnl = round(real_r * risk_usd, 2)
            cur_max_r = max(float(row["max_r"] or 0.0), real_r)
            cur_mae_r = min(float(row["mae_r"] or 0.0), real_r)
            self._conn.execute(
                """
                UPDATE trades SET status='DRY_CLOSED', closed_ts=?, exit_price=?, mark_price=?,
                    realized_pnl_usd=?, realized_r=?, max_r=?, mae_r=?, unrealized_pnl_usd=0.0,
                    trail_phase='MANUAL_CLOSE', exit_reason='MANUAL_DRY_CLOSE'
                WHERE id=?
                """,
                (now_i, ex_px, ex_px, real_pnl, real_r, round(cur_max_r, 4), round(cur_mae_r, 4), int(trade_id)),
            )
            self._bump_ledger_revision_locked(now_i)
            self._conn.commit()
        self.append_log(
            level="TRADE",
            mode="DRY",
            event_type="CLOSE",
            sym=sym,
            tf=tf,
            setup_type=setup_type,
            message=f"DRY MANUAL CLOSE #{trade_id} {sym} {tf} {side.upper()} {setup_type} @ {ex_px:.6g} PnL=${real_pnl:+.2f} ({real_r:+.2f}R) by {actor}",
            payload={"id": int(trade_id), "exit_price": ex_px, "pnl": real_pnl, "r": real_r, "actor": actor},
            ts=now_i,
        )
        return {"ok": True, "id": int(trade_id), "status": "DRY_CLOSED", "exit_price": ex_px, "realized_pnl_usd": real_pnl, "realized_r": real_r}

    def clear_dry_ledger(self, actor: str = "ui", now_ts: int | None = None) -> dict[str, Any]:
        """Clear DRY paper trades while preserving all LIVE MT5 records and audit history."""
        now_i = int(time.time() if now_ts is None else now_ts)
        with self._lock:
            cnt = int(self._conn.execute("SELECT COUNT(*) AS n FROM trades WHERE mode = 'DRY'").fetchone()["n"] or 0)
            self._conn.execute("DELETE FROM trades WHERE mode = 'DRY'")
            self._bump_ledger_revision_locked(now_i)
            self._conn.commit()
        self.append_log(
            level="WARN",
            mode="DRY",
            event_type="DRY_RESET",
            message=f"Cleared {cnt} DRY paper trade(s) from SQLite ledger by {actor} (LIVE trades untouched)",
            payload={"deleted_dry_trades": cnt, "actor": actor},
            ts=now_i,
        )
        return {"ok": True, "deleted_dry_trades": cnt}

    def update_open_marks(
        self,
        quotes: dict[str, dict[str, float]] | None = None,
        mt5_positions: list[dict[str, Any]] | None = None,
        mt5_orders: list[dict[str, Any]] | None = None,
        mt5_deals: list[Any] | None = None,
        mt5_verified: bool = True,
        now_ts: int | None = None,
        tf_quotes: dict[tuple[str, str], dict[str, Any]] | None = None,
        mt5_status: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Reconcile open LIVE MT5 positions/deals (partial-close safe) and TF-calibrated DRY PnL."""
        now_i = int(time.time() if now_ts is None else now_ts)
        q_map = quotes or {}
        tf_q_map = tf_quotes or {}
        pos_by_tk = {int(p["ticket"]): p for p in (mt5_positions or []) if p.get("ticket")}
        pos_by_ident = {int(p["identifier"]): p for p in (mt5_positions or []) if p.get("identifier")}
        ord_by_tk = {int(o["ticket"]): o for o in (mt5_orders or []) if o.get("ticket")}

        deals_out: dict[int, list[Any]] = {}
        deals_in: dict[int, list[Any]] = {}
        opening_position_by_order: dict[int, int] = {}
        for d in (mt5_deals or []):
            entry_flag = d.get("entry") if isinstance(d, dict) else getattr(d, "entry", None)
            if entry_flag is None:
                continue
            entry_flag = int(entry_flag)
            if entry_flag == 0:  # DEAL_ENTRY_IN links an order to a potentially different position ticket.
                order = int((d.get("order") if isinstance(d, dict) else getattr(d, "order", 0)) or 0)
                position = int((d.get("position_id") if isinstance(d, dict) else getattr(d, "position_id", 0)) or 0)
                if order > 0 and position > 0:
                    opening_position_by_order[order] = position
                for key_attr in ("position_id", "order"):
                    val = d.get(key_attr) if isinstance(d, dict) else getattr(d, key_attr, 0)
                    if val and int(val) > 0:
                        deals_in.setdefault(int(val), []).append(d)
            if entry_flag not in (1, 2, 3):  # OUT, INOUT, OUT_BY
                continue
            for key_attr in ("position_id", "order"):
                val = d.get(key_attr) if isinstance(d, dict) else getattr(d, key_attr, 0)
                if val and int(val) > 0:
                    deals_out.setdefault(int(val), []).append(d)

        closed_events: list[dict[str, Any]] = []
        lifecycle_logs: list[dict[str, Any]] = []
        with self._lock:
            open_rows = self._conn.execute(
                "SELECT * FROM trades WHERE status IN ('OPEN', 'PENDING', 'DRY_OPEN', 'DRY_PENDING')"
            ).fetchall()

            for row in open_rows:
                tid = int(row["id"])
                mode = str(row["mode"])
                sym = str(row["sym"])
                tf = str(row["tf"])
                setup_type = str(row["setup_type"] or "")
                side = str(row["side"]).lower()
                is_long = side == "long"
                d_sign = 1.0 if is_long else -1.0
                entry_px = float(row["entry_price"])
                orig_sl = float(row["orig_sl_price"])
                risk_usd = max(float(row["risk_usd"]), 0.01)
                dist = max(abs(entry_px - orig_sl), 1e-9)
                prev_mae_r = float(row["mae_r"] or 0.0) if "mae_r" in row.keys() else 0.0

                if mode == "LIVE":
                    if not mt5_verified:
                        continue
                    tk = int(row["ticket"] or 0)
                    pos_id = int(row["position_id"] or opening_position_by_order.get(tk) or tk)
                    p_matched = pos_by_tk.get(pos_id) or pos_by_ident.get(pos_id)
                    still_open = p_matched is not None
                    resolved_pid = int(p_matched.get("identifier") or p_matched.get("ticket") or 0) if p_matched else pos_id
                    matched_deals = deals_out.get(resolved_pid) or deals_out.get(pos_id) or []
                    if matched_deals:
                        seen_d: set[int] = set()
                        uniq_deals = []
                        for md in matched_deals:
                            deal_ticket = int((md.get("ticket") if isinstance(md, dict) else getattr(md, "ticket", 0)) or 0)
                            deal_key = deal_ticket or id(md)
                            if deal_key not in seen_d:
                                seen_d.add(deal_key)
                                uniq_deals.append(md)
                        in_deals = deals_in.get(resolved_pid) or deals_in.get(pos_id) or []
                        uniq_in = []
                        for md in in_deals:
                            deal_ticket = int((md.get("ticket") if isinstance(md, dict) else getattr(md, "ticket", 0)) or 0)
                            deal_key = deal_ticket or id(md)
                            if deal_key not in seen_d:
                                seen_d.add(deal_key)
                                uniq_in.append(md)
                        def _deal_field(obj: Any, fld: str) -> float:
                            return float((obj.get(fld) if isinstance(obj, dict) else getattr(obj, fld, 0.0)) or 0.0)
                        profit_sum = sum(_deal_field(m, "profit") for m in uniq_deals)
                        comm_sum = sum(_deal_field(m, "commission") for m in uniq_deals) + sum(_deal_field(m, "commission") for m in uniq_in)
                        swap_sum = sum(_deal_field(m, "swap") for m in uniq_deals) + sum(_deal_field(m, "swap") for m in uniq_in)
                        fee_sum = sum(_deal_field(m, "fee") for m in uniq_deals) + sum(_deal_field(m, "fee") for m in uniq_in)
                        net_pnl = profit_sum + comm_sum + swap_sum + fee_sum
                        if still_open:
                            # F-09: Partial exit leaves residual open position in MT5; keep OPEN until flat
                            p = p_matched or {}
                            pnl_f = float(p.get("pnl", 0.0) or 0.0)
                            sl_cur = float(p.get("logical_sl") or p.get("sl") or row["trail_sl"] or orig_sl)
                            self._conn.execute(
                                """
                                UPDATE trades SET status='OPEN', position_id=COALESCE(NULLIF(position_id, 0), ?),
                                    realized_partial_usd=?, unrealized_pnl_usd=?, trail_sl=? WHERE id=?
                                """,
                                (resolved_pid or None, round(net_pnl, 2), round(pnl_f, 2), sl_cur, tid),
                            )
                            continue
                        last_d = max(uniq_deals, key=lambda deal: int(
                            (deal.get("time_msc") or int(deal.get("time") or 0) * 1000) if isinstance(deal, dict)
                            else (getattr(deal, "time_msc", 0) or int(getattr(deal, "time", 0)) * 1000)
                        ))
                        ex_px = float((last_d.get("price") if isinstance(last_d, dict) else getattr(last_d, "price", entry_px)) or entry_px)
                        ex_ts = int((last_d.get("time") if isinstance(last_d, dict) else getattr(last_d, "time", now_i)) or now_i)
                        real_r = round(net_pnl / risk_usd, 3)
                        self._conn.execute(
                            """
                            UPDATE trades SET status='CLOSED', closed_ts=?, exit_price=?, mark_price=?,
                                realized_pnl_usd=?, realized_partial_usd=?, realized_r=?,
                                unrealized_pnl_usd=0.0, trail_phase='CLOSED', exit_reason='MT5_DEAL_CLOSE'
                            WHERE id=?
                            """,
                            (ex_ts, ex_px, ex_px, round(net_pnl, 2), round(net_pnl, 2), real_r, tid),
                        )
                        closed_events.append({
                            "id": tid, "mode": "LIVE", "sym": sym, "tf": tf, "setup_type": setup_type,
                            "side": side, "entry_price": entry_px, "exit_price": ex_px, "reason": "MT5_DEAL_CLOSE",
                            "ticket": tk, "pnl": round(net_pnl, 2), "r": real_r, "ts": ex_ts,
                            "profit_usd": round(profit_sum, 2), "commission_usd": round(comm_sum, 2),
                            "swap_usd": round(swap_sum, 2), "fee_usd": round(fee_sum, 2),
                        })
                    elif still_open:
                        p = p_matched or {}
                        pnl_f = float(p.get("pnl", 0.0) or 0.0)
                        sl_cur = float(p.get("logical_sl") or p.get("sl") or row["trail_sl"] or orig_sl)
                        cur_r_est = pnl_f / risk_usd
                        new_mae_live = min(prev_mae_r, cur_r_est)
                        self._conn.execute(
                            "UPDATE trades SET status='OPEN', position_id=COALESCE(NULLIF(position_id, 0), ?), unrealized_pnl_usd=?, trail_sl=?, mae_r=?, filled_ts=COALESCE(filled_ts, ?) WHERE id=?",
                            (resolved_pid or None, round(pnl_f, 2), sl_cur, round(new_mae_live, 4), now_i, tid),
                        )
                    elif tk in ord_by_tk:
                        self._conn.execute("UPDATE trades SET status='PENDING', unrealized_pnl_usd=0.0 WHERE id=?", (tid,))
                    elif mt5_verified and tk > 0 and str(row["status"]) == "PENDING" and (now_i - int(row["opened_ts"])) > 60:
                        self._conn.execute(
                            "UPDATE trades SET status='CANCELLED', closed_ts=?, unrealized_pnl_usd=0.0, trail_phase='CANCELLED', exit_reason='ORDER_CANCELLED' WHERE id=?",
                            (now_i, tid),
                        )
                        lifecycle_logs.append({
                            "level": "INFO", "mode": "LIVE", "event_type": "LIVE_CANCEL",
                            "sym": sym, "tf": tf, "setup_type": setup_type, "ts": now_i,
                            "message": f"LIVE PENDING CANCELLED {sym} {tf} ticket={tk}",
                            "payload": {"id": tid, "ticket": tk},
                        })
                else:
                    q = tf_q_map.get((sym, tf)) or q_map.get(sym)
                    if not q or float(q.get("price", 0.0) or 0.0) <= 0:
                        continue
                    px = float(q["price"])
                    q_hi = float(q.get("high") or px)
                    q_lo = float(q.get("low") or px)
                    bar_cts = int(q.get("bar_close_ts") or 0)
                    eval_ts = int(q.get("ts") or bar_cts or now_i)
                    last_cts = int(row["last_tf_cts"] or 0) if "last_tf_cts" in row.keys() else 0
                    stored_atr = float(row["closed_atr"] or 0.0) if "closed_atr" in row.keys() else 0.0
                    atr = float(q.get("atr14") or stored_atr or dist * 0.4)
                    cur_sl = float(row["trail_sl"] or orig_sl)
                    tp_px = float(row["tp_price"])
                    best_px = float(row["best_px"] or entry_px)
                    max_r = float(row["max_r"] or 0.0)
                    row_status = str(row["status"])
                    adv_px = min(px, q_lo) if is_long else max(px, q_hi)
                    adv_r = min(0.0, ((adv_px - entry_px) * d_sign) / dist)
                    next_mae_r = round(min(prev_mae_r, adv_r), 4)

                    if row_status == "DRY_PENDING":
                        if (eval_ts - int(row["opened_ts"])) > 96 * 3600:
                            self._conn.execute(
                                """
                                UPDATE trades SET status='DRY_EXPIRED', closed_ts=?, mark_price=?,
                                    unrealized_pnl_usd=0.0, trail_phase='DRY_EXPIRED', exit_reason='EXPIRED_96H'
                                WHERE id=?
                                """,
                                (eval_ts, px, tid),
                            )
                            lifecycle_logs.append({
                                "level": "INFO", "mode": "DRY", "event_type": "DRY_EXPIRE",
                                "sym": sym, "tf": tf, "setup_type": setup_type, "ts": eval_ts,
                                "message": f"DRY LIMIT EXPIRED (96h TTL) {sym} {tf} {side.upper()} {setup_type} @ {entry_px:.6g} (mark={px:.6g})",
                                "payload": {"id": tid, "entry_price": entry_px, "mark_price": px},
                            })
                            continue
                        touched = (q_lo <= entry_px) if is_long else (q_hi >= entry_px)
                        if not touched:
                            self._conn.execute("UPDATE trades SET mark_price=? WHERE id=?", (px, tid))
                            continue
                        # Passive limit touched; check conservative adverse SL on fill bar before holding DRY_OPEN
                        hit_sl_fill = (q_lo <= cur_sl) if is_long else (q_hi >= cur_sl)
                        if hit_sl_fill:
                            real_r = round(((cur_sl - entry_px) * d_sign) / dist, 3)
                            real_pnl = round(real_r * risk_usd, 2)
                            self._conn.execute(
                                """
                                UPDATE trades SET status='DRY_CLOSED', filled_ts=?, closed_ts=?, exit_price=?, mark_price=?,
                                    realized_pnl_usd=?, realized_r=?, mae_r=?, unrealized_pnl_usd=0.0,
                                    trail_phase='DRY_SL', exit_reason='SL_ON_FILL_BAR', closed_atr=?, last_tf_cts=?
                                WHERE id=?
                                """,
                                (eval_ts, eval_ts, cur_sl, cur_sl, real_pnl, real_r, min(next_mae_r, real_r), atr, max(last_cts, bar_cts), tid),
                            )
                            closed_events.append({
                                "id": tid, "mode": "DRY", "sym": sym, "tf": tf, "setup_type": setup_type,
                                "side": side, "entry_price": entry_px, "exit_price": cur_sl, "reason": "SL_ON_FILL_BAR",
                                "ticket": None, "pnl": real_pnl, "r": real_r, "ts": eval_ts,
                            })
                        else:
                            flt_r = ((px - entry_px) * d_sign) / dist
                            flt_pnl = round(flt_r * risk_usd, 2)
                            self._conn.execute(
                                """
                                UPDATE trades SET status='DRY_OPEN', filled_ts=?, mark_price=?, unrealized_pnl_usd=?,
                                    best_px=?, mae_r=?, trail_phase='ACTIVE', closed_atr=?, last_tf_cts=?
                                WHERE id=?
                                """,
                                (eval_ts, px, flt_pnl, entry_px, next_mae_r, atr, max(last_cts, bar_cts), tid),
                            )
                            lifecycle_logs.append({
                                "level": "TRADE", "mode": "DRY", "event_type": "DRY_FILL",
                                "sym": sym, "tf": tf, "setup_type": setup_type, "ts": eval_ts,
                                "message": f"DRY LIMIT FILLED {sym} {tf} {side.upper()} {setup_type} @ {entry_px:.6g} (SL={cur_sl:.6g} TP={tp_px:.6g} mark={px:.6g})",
                                "payload": {"id": tid, "entry_price": entry_px, "sl": cur_sl, "tp": tp_px, "mark_price": px},
                            })
                        continue

                    # F-03/F-08: When closed TF bar boundaries are supplied, advance Chandelier only at new TF closes
                    if bar_cts > 0 and bar_cts <= last_cts:
                        flt_r = ((px - entry_px) * d_sign) / dist
                        self._conn.execute(
                            "UPDATE trades SET unrealized_pnl_usd=?, mark_price=?, mae_r=? WHERE id=?",
                            (round(flt_r * risk_usd, 2), px, next_mae_r, tid),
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
                        reason_lbl = "TP_HIT" if phase == "DRY_TP" else ("TRAIL_LOCK_WIN" if phase == "DRY_TRAIL_WIN" else "SL_HIT")
                        self._conn.execute(
                            """
                            UPDATE trades SET status='DRY_CLOSED', closed_ts=?, exit_price=?, mark_price=?,
                                realized_pnl_usd=?, realized_r=?, mae_r=?, unrealized_pnl_usd=0.0,
                                trail_phase=?, exit_reason=?, closed_atr=?, last_tf_cts=?
                            WHERE id=?
                            """,
                            (eval_ts, ex_px, ex_px, real_pnl, real_r, min(next_mae_r, real_r), phase, reason_lbl, atr, max(last_cts, bar_cts), tid),
                        )
                        closed_events.append({
                            "id": tid, "mode": "DRY", "sym": sym, "tf": tf, "setup_type": setup_type,
                            "side": side, "entry_price": entry_px, "exit_price": ex_px, "reason": reason_lbl,
                            "ticket": None, "pnl": real_pnl, "r": real_r, "ts": eval_ts,
                        })
                    else:
                        fav_px = max(px, q_hi) if is_long else min(px, q_lo)
                        new_sl, new_max_r, new_best, new_phase = compute_chandelier_trail_sl(
                            side, entry_px, orig_sl, cur_sl, best_px, atr, fav_px, max_r_seen=max_r
                        )
                        flt_r = ((px - entry_px) * d_sign) / dist
                        flt_pnl = round(flt_r * risk_usd, 2)
                        sl_tightened = (new_sl > cur_sl + 1e-8) if is_long else (new_sl < cur_sl - 1e-8)
                        self._conn.execute(
                            """
                            UPDATE trades SET unrealized_pnl_usd=?, mark_price=?, max_r=?, mae_r=?, best_px=?,
                                trail_sl=?, trail_phase=?, closed_atr=?, last_tf_cts=?
                            WHERE id=?
                            """,
                            (flt_pnl, px, round(new_max_r, 4), next_mae_r, new_best, new_sl, new_phase, atr, max(last_cts, bar_cts), tid),
                        )
                        if sl_tightened:
                            lifecycle_logs.append({
                                "level": "INFO", "mode": "DRY", "event_type": "DRY_TRAIL",
                                "sym": sym, "tf": tf, "setup_type": setup_type, "ts": eval_ts,
                                "message": f"DRY TRAIL {sym} {tf} {setup_type} SL {cur_sl:.6g} -> {new_sl:.6g} (MFE {new_max_r:+.2f}R · {new_phase})",
                                "payload": {"id": tid, "old_sl": cur_sl, "new_sl": new_sl, "max_r": round(new_max_r, 3), "phase": new_phase},
                            })
            self._conn.commit()

        for lg in lifecycle_logs:
            self.append_log(
                level=lg["level"],
                mode=lg["mode"],
                event_type=lg["event_type"],
                sym=lg["sym"],
                tf=lg["tf"],
                setup_type=lg["setup_type"],
                message=lg["message"],
                payload=lg["payload"],
                ts=lg["ts"],
            )
        for ev in closed_events:
            self.append_log(
                level="TRADE",
                mode=ev["mode"],
                event_type="CLOSE",
                sym=ev["sym"],
                tf=ev["tf"],
                setup_type=ev.get("setup_type", ""),
                message=f"{ev['mode']} CLOSED {ev['sym']} {ev['tf']} {ev.get('setup_type', '')} [{ev.get('reason', 'EXIT')}] @ {ev.get('exit_price', 0):.6g} PnL=${ev['pnl']:+.2f} ({ev['r']:+.2f}R)",
                payload=ev,
                ts=ev.get("ts"),
            )
        if mt5_verified:
            pos_list = list(mt5_positions or [])
            mt5_flt_all = round(
                sum(
                    float(p.get("pnl") if p.get("pnl") is not None else (float(p.get("profit") or 0.0) + float(p.get("swap") or 0.0) + float(p.get("commission") or 0.0)))
                    for p in pos_list
                ),
                2,
            )
            eng_flt = round(
                sum(
                    float(p.get("pnl") if p.get("pnl") is not None else float(p.get("profit") or 0.0))
                    for p in pos_list
                    if bool(p.get("is_engine")) or int(p.get("magic") or 0) == 42010
                ),
                2,
            )
            man_flt = round(mt5_flt_all - eng_flt, 2)
            def _is_trade_deal(d_obj: Any) -> bool:
                if isinstance(d_obj, dict):
                    e_val = d_obj.get("entry")
                    t_val = d_obj.get("type")
                else:
                    e_val = getattr(d_obj, "entry", None)
                    t_val = getattr(d_obj, "type", None)
                return (
                    e_val is not None
                    and t_val is not None
                    and int(e_val) in (0, 1, 2, 3)
                    and int(t_val) in (0, 1)
                )

            seen_trade_deals: set[int] = set()
            deals_closed_sum = 0.0
            for d in (mt5_deals or []):
                if not _is_trade_deal(d):
                    continue
                dtk = int((d.get("ticket") if isinstance(d, dict) else getattr(d, "ticket", 0)) or 0)
                dkey = dtk or id(d)
                if dkey in seen_trade_deals:
                    continue
                seen_trade_deals.add(dkey)
                deals_closed_sum += (
                    float((d.get("profit") if isinstance(d, dict) else getattr(d, "profit", 0.0)) or 0.0)
                    + float((d.get("commission") if isinstance(d, dict) else getattr(d, "commission", 0.0)) or 0.0)
                    + float((d.get("swap") if isinstance(d, dict) else getattr(d, "swap", 0.0)) or 0.0)
                    + float((d.get("fee") if isinstance(d, dict) else getattr(d, "fee", 0.0)) or 0.0)
                )
            deals_closed_net = round(deals_closed_sum, 2)
            with self._lock:
                prev_book = self.get_kv("mt5_live_book", {}) or {}
                snap_cur = self.get_kv("latest_snapshot", {}) or {}
                mt5_st_cur = (
                    mt5_status
                    if isinstance(mt5_status, dict) and mt5_status
                    else ((snap_cur.get("mt5_status") if isinstance(snap_cur, dict) else None) or {})
                )
                eq_v = float(mt5_st_cur.get("equity") or prev_book.get("equity_usd") or 0.0)
                bal_v = float(mt5_st_cur.get("balance") or prev_book.get("balance_usd") or 0.0)
                mf_v = float(mt5_st_cur.get("margin_free") or prev_book.get("margin_free_usd") or 0.0)
                acc_flt_v = mt5_st_cur.get("floating_profit")
                eff_flt_v = mt5_flt_all if pos_list else (round(float(acc_flt_v), 2) if acc_flt_v is not None else 0.0)
                eff_cls_v = deals_closed_net if mt5_deals else float(mt5_st_cur.get("closed_pnl") or prev_book.get("closed_pnl_usd") or 0.0)
                self.set_kv(
                    "mt5_live_book",
                    {
                        "connected": bool(mt5_st_cur.get("account_match", True)),
                        "open_count": len(pos_list),
                        "floating_pnl_usd": eff_flt_v,
                        "closed_pnl_usd": round(eff_cls_v, 2),
                        "engine_floating_pnl_usd": eng_flt,
                        "manual_floating_pnl_usd": man_flt,
                        "equity_usd": round(eq_v, 2),
                        "balance_usd": round(bal_v, 2),
                        "margin_free_usd": round(mf_v, 2),
                        "updated_ts": now_i,
                    },
                )
        return closed_events

    def get_trades(self, limit: int = 120, mode: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if mode:
                rows = self._conn.execute(
                    "SELECT * FROM trades WHERE mode=? ORDER BY opened_ts DESC, id DESC LIMIT ?",
                    (str(mode).upper(), int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM trades ORDER BY opened_ts DESC, id DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_dashboard_snapshot(
        self,
        log_limit: int = 200,
        trade_limit: int = 200,
        *,
        active_dry_syms: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        active_set = self._norm_active_syms(active_dry_syms)
        with self._lock:
            exec_enabled = self.get_execution_enabled()
            exec_toggled_ts = self.get_execution_toggled_ts()
            paper_eq_base = self.get_paper_equity_usd(10000.0)
            trade_rows = [
                dict(r) for r in self._conn.execute(
                    "SELECT * FROM trades WHERE status != 'DRY_ARCHIVED' ORDER BY opened_ts DESC, id DESC LIMIT ?", (int(trade_limit),)
                ).fetchall()
            ]
            epoch_ts = self.live_account_epoch_ts()
            all_rows = self._conn.execute(
                "SELECT sym, mode, status, setup_type, risk_usd, realized_pnl_usd, unrealized_pnl_usd, realized_r, est_cost_usd "
                "FROM trades WHERE NOT (mode='LIVE' AND opened_ts < ?)",
                (epoch_ts,),
            ).fetchall()
            live_prior_n = int(self._conn.execute(
                "SELECT COUNT(*) FROM trades WHERE mode='LIVE' AND opened_ts < ?", (epoch_ts,)
            ).fetchone()[0])
            log_rows = [
                dict(r) for r in self._conn.execute(
                    "SELECT * FROM trading_logs ORDER BY id DESC LIMIT ?", (int(log_limit),)
                ).fetchall()
            ]
            log_type_counts = {
                str(r["event_type"]): int(r["cnt"])
                for r in self._conn.execute(
                    "SELECT event_type, COUNT(*) AS cnt FROM trading_logs GROUP BY event_type"
                ).fetchall()
            }
            latest_snap = self.get_kv("latest_snapshot", {}) or {}
            breaker_state = self.get_kv("breaker_state", {}) or {}

        if active_set is not None:
            def _dry_keep(sym_raw: Any, mode_raw: Any) -> bool:
                if str(mode_raw or "") != "DRY":
                    return True
                su = str(sym_raw or "").upper().strip()
                if su.endswith("USDT") and len(su) > 4:
                    su = su[:-4]
                return su in active_set

            trade_rows = [r for r in trade_rows if _dry_keep(r.get("sym"), r.get("mode"))]
            all_rows = [r for r in all_rows if _dry_keep(r["sym"], r["mode"])]

        for tr in trade_rows:
            try:
                tr["fp_signals_aligned"] = json.loads(tr.get("fp_signals_json") or "[]")
            except Exception:
                tr["fp_signals_aligned"] = []

        live_closed_pnls = [float(r["realized_pnl_usd"]) for r in all_rows if r["mode"] == "LIVE" and r["status"] == "CLOSED"]
        live_flt = sum(float(r["unrealized_pnl_usd"]) for r in all_rows if r["mode"] == "LIVE" and r["status"] == "OPEN")
        dry_closed_pnls = [float(r["realized_pnl_usd"]) for r in all_rows if r["mode"] == "DRY" and r["status"] == "DRY_CLOSED"]
        dry_flt = sum(float(r["unrealized_pnl_usd"]) for r in all_rows if r["mode"] == "DRY" and r["status"] == "DRY_OPEN")
        dry_book_risk = round(
            sum(float(r["risk_usd"] or 0.0) for r in all_rows if r["mode"] == "DRY" and r["status"] in ("DRY_OPEN", "DRY_PENDING")),
            2,
        )
        dry_est_costs = round(
            sum(float(r["est_cost_usd"] or 0.0) for r in all_rows if r["mode"] == "DRY" and r["status"] == "DRY_CLOSED"),
            2,
        )

        by_setup: dict[str, dict[str, Any]] = {}
        for r in all_rows:
            st_name = str(r["setup_type"] or "UNKNOWN")
            bucket = by_setup.setdefault(st_name, {
                "setup_type": st_name,
                "trades": 0,
                "open": 0,
                "pending": 0,
                "closed": 0,
                "wins": 0,
                "losses": 0,
                "pnls": [],
                "rs": [],
                "floating_pnl_usd": 0.0,
            })
            bucket["trades"] += 1
            st_code = str(r["status"])
            if st_code in ("OPEN", "DRY_OPEN"):
                bucket["open"] += 1
                bucket["floating_pnl_usd"] += float(r["unrealized_pnl_usd"] or 0.0)
            elif st_code in ("PENDING", "DRY_PENDING"):
                bucket["pending"] += 1
            elif st_code in ("CLOSED", "DRY_CLOSED"):
                pnl_v = float(r["realized_pnl_usd"] or 0.0)
                bucket["closed"] += 1
                bucket["pnls"].append(pnl_v)
                if r["realized_r"] is not None:
                    bucket["rs"].append(float(r["realized_r"]))
                if pnl_v > 0:
                    bucket["wins"] += 1
                else:
                    bucket["losses"] += 1

        strategy_breakdown: list[dict[str, Any]] = []
        for b in by_setup.values():
            pnls_b: list[float] = b.pop("pnls")
            rs_b: list[float] = b.pop("rs")
            closed_n = len(pnls_b)
            strategy_breakdown.append({
                **b,
                "floating_pnl_usd": round(float(b["floating_pnl_usd"]), 2),
                "realized_pnl_usd": round(sum(pnls_b), 2),
                "total_pnl_usd": round(sum(pnls_b) + float(b["floating_pnl_usd"]), 2),
                "wr_pct": round(b["wins"] / closed_n * 100.0, 1) if closed_n else 0.0,
                "pf": _safe_pf(pnls_b),
                "avg_r": round(sum(rs_b) / len(rs_b), 3) if rs_b else 0.0,
            })
        strategy_breakdown.sort(key=lambda x: (x["total_pnl_usd"], x["trades"]), reverse=True)

        lw = sum(1 for p in live_closed_pnls if p > 0)
        ll = sum(1 for p in live_closed_pnls if p <= 0)
        dw = sum(1 for p in dry_closed_pnls if p > 0)
        dl = sum(1 for p in dry_closed_pnls if p <= 0)
        all_closed = live_closed_pnls + dry_closed_pnls
        ow = lw + dw
        ol = ll + dl
        dry_tot = round(sum(dry_closed_pnls) + dry_flt, 2)

        with self._lock:
            mt5_book = self.get_kv("mt5_live_book", {}) or {}
            snap_cur = latest_snap if isinstance(latest_snap, dict) else {}
            mt5_st_cur = (snap_cur.get("mt5_status") if isinstance(snap_cur, dict) else None) or {}
            open_pos_snap = (snap_cur.get("open_positions") if isinstance(snap_cur, dict) else None) or []
        mt5_conn = bool(mt5_book.get("connected") if mt5_book else (mt5_st_cur.get("connected") and mt5_st_cur.get("account_match")))
        mt5_flt_val = round(
            float(
                mt5_book.get("floating_pnl_usd")
                if mt5_book and "floating_pnl_usd" in mt5_book
                else (mt5_st_cur.get("floating_profit") if mt5_st_cur.get("floating_profit") is not None else sum(float(p.get("pnl") or p.get("profit") or 0.0) for p in open_pos_snap))
            ),
            2,
        )
        mt5_cls_val = round(
            float(
                mt5_book.get("closed_pnl_usd")
                if mt5_book and "closed_pnl_usd" in mt5_book
                else (mt5_st_cur.get("closed_pnl") if mt5_st_cur.get("closed_pnl") is not None else sum(live_closed_pnls))
            ),
            2,
        )
        mt5_open_cnt = int(mt5_book.get("open_count") if mt5_book and "open_count" in mt5_book else len(open_pos_snap))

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
            "live_prior_account_trades": live_prior_n,
            "mt5_connected": mt5_conn,
            "mt5_open_count": mt5_open_cnt,
            "mt5_floating_pnl_usd": mt5_flt_val,
            "mt5_closed_pnl_usd": mt5_cls_val,
            "mt5_total_pnl_usd": round(mt5_cls_val + mt5_flt_val, 2),
            "mt5_equity_usd": round(float(mt5_book.get("equity_usd") if mt5_book and "equity_usd" in mt5_book else (mt5_st_cur.get("equity") or 0.0)), 2),
            "mt5_balance_usd": round(float(mt5_book.get("balance_usd") if mt5_book and "balance_usd" in mt5_book else (mt5_st_cur.get("balance") or 0.0)), 2),
            "mt5_margin_free_usd": round(float(mt5_book.get("margin_free_usd") if mt5_book and "margin_free_usd" in mt5_book else (mt5_st_cur.get("margin_free") or 0.0)), 2),
            "mt5_engine_floating_pnl_usd": round(float(mt5_book.get("engine_floating_pnl_usd") if mt5_book and "engine_floating_pnl_usd" in mt5_book else live_flt), 2),
            "mt5_manual_floating_pnl_usd": round(float(mt5_book.get("manual_floating_pnl_usd") if mt5_book and "manual_floating_pnl_usd" in mt5_book else max(0.0, mt5_flt_val - live_flt) if mt5_flt_val >= live_flt else (mt5_flt_val - live_flt)), 2),
            "dry_closed_pnl_usd": round(sum(dry_closed_pnls), 2),
            "dry_floating_pnl_usd": round(dry_flt, 2),
            "dry_total_pnl_usd": dry_tot,
            "dry_est_costs_usd": dry_est_costs,
            "dry_net_after_cost_usd": round(dry_tot - dry_est_costs, 2),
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
            "paper_equity_usd": paper_eq_base,
            "paper_net_equity_usd": round(paper_eq_base + dry_tot, 2),
            "dry_book_risk_usd": dry_book_risk,
            "breaker_state": breaker_state,
            "pnl_summary": pnl_summary,
            "strategy_breakdown": strategy_breakdown,
            "log_counts": log_type_counts,
            "db_trades": trade_rows,
            "trading_logs": log_rows,
            "latest_snapshot": latest_snap,
        }

    def archive_legacy_non_z2_dry_trades(
        self,
        keep_setup: str = "30M_DUAL_Z2_SQZ",
        force: bool = False,
        now_ts: int | None = None,
    ) -> int:
        """Archive legacy DRY rows and clean untagged duplicates so Dry ledger matches active strategy."""
        now_i = int(time.time() if now_ts is None else now_ts)
        rebal_clusters: set[int] = set()
        with self._lock:
            need_setup_migrate = (
                bool(force)
                or (not self.get_kv("z2_sh_migrated_v1"))
                or (self.get_kv("active_z2_setup") != keep_setup)
            )
            need_dedup = (keep_setup == "30M_DUAL_Z2_SQZ") and (not self.get_kv("dual_z2_sqz_dedup_v3"))
            need_pm288_epoch = (keep_setup == "30M_DUAL_Z2_SQZ") and (
                not self.get_kv("pm288_z2_epoch_v1") or not self.get_kv("pm288_z2_keyfree_v1")
            )
            need_mt5_clone_dedup = (keep_setup == "30M_DUAL_Z2_SQZ") and (
                not self.get_kv("mt5_tz_clone_dedup_v1")
            )
            need_disallowed_keyfree = (keep_setup == "30M_DUAL_Z2_SQZ") and (
                not self.get_kv("disallowed_arch_keyfree_v1")
            )
            if (
                not need_setup_migrate
                and not need_dedup
                and not need_pm288_epoch
                and not need_mt5_clone_dedup
                and not need_disallowed_keyfree
            ):
                return 0
            moved = 0
            if need_setup_migrate:
                cur = self._conn.execute(
                    """
                    UPDATE trades
                    SET status = 'DRY_ARCHIVED', unrealized_pnl_usd = 0.0
                    WHERE mode = 'DRY' AND setup_type != ? AND status != 'DRY_ARCHIVED'
                    """,
                    (keep_setup,),
                )
                moved += int(cur.rowcount or 0)
                self.set_kv("dry_profile", "DUAL_Z2_SQZ_V2" if keep_setup == "30M_DUAL_Z2_SQZ" else "Z2_ALL_LS_4HE233")
                self.set_kv("z2_sh_migrated_v1", True)
                self.set_kv("active_z2_setup", keep_setup)
            if need_dedup:
                # Archive legacy untagged rows and phantom :Z2: rows where liq_usd <= 0 (stems from stale UI sync of SQZ)
                dup_rows = self._conn.execute(
                    """
                    SELECT id, confirm_bar_at FROM trades
                    WHERE mode = 'DRY' AND setup_type = ? AND status != 'DRY_ARCHIVED'
                      AND (
                        (trade_key NOT LIKE '%:Z2:%' AND trade_key NOT LIKE '%:SQZ:%')
                        OR (trade_key LIKE '%:Z2:%' AND COALESCE(liq_usd, 0.0) <= 0.0)
                      )
                    """,
                    (keep_setup,),
                ).fetchall()
                if dup_rows:
                    dup_ids = [int(r["id"]) for r in dup_rows]
                    rebal_clusters |= {int(r["confirm_bar_at"]) for r in dup_rows if r["confirm_bar_at"]}
                    ph = ",".join("?" for _ in dup_ids)
                    dcur = self._conn.execute(
                        f"UPDATE trades SET status = 'DRY_ARCHIVED', unrealized_pnl_usd = 0.0 WHERE id IN ({ph})",
                        dup_ids,
                    )
                    moved += int(dcur.rowcount or 0)
                self.set_kv("dual_z2_sqz_dedup_v3", True)
            if need_pm288_epoch:
                # Archive retired w96_win90 2.5R :Z2: rows (keep :SQZ: 2.5R and live PM288 3.5R / custom test fixtures)
                old_z2_rows = self._conn.execute(
                    """
                    SELECT id, confirm_bar_at FROM trades
                    WHERE mode = 'DRY' AND setup_type = ?
                      AND status IN ('DRY_OPEN', 'DRY_CLOSED', 'DRY_CAPPED')
                      AND COALESCE(trail_rule, '') != 'SQZ'
                      AND trade_key NOT LIKE '%:SQZ:%'
                      AND ABS(COALESCE(expected_r, 0.0) - 2.5) < 0.05
                    """,
                    (keep_setup,),
                ).fetchall()
                if old_z2_rows:
                    old_ids = [int(r["id"]) for r in old_z2_rows]
                    rebal_clusters |= {int(r["confirm_bar_at"]) for r in old_z2_rows if r["confirm_bar_at"]}
                    ph_o = ",".join("?" for _ in old_ids)
                    ocur = self._conn.execute(
                        f"UPDATE trades SET status = 'DRY_ARCHIVED', unrealized_pnl_usd = 0.0 WHERE id IN ({ph_o})",
                        old_ids,
                    )
                    moved += int(ocur.rowcount or 0)
                # Free trade_key slots held by archived retired 2.5R :Z2: rows so live 3.5R PM288 trades can insert cleanly
                self._conn.execute(
                    """
                    UPDATE trades
                    SET trade_key = trade_key || ':ARCH25R:' || CAST(id AS TEXT)
                    WHERE mode = 'DRY' AND setup_type = ? AND status = 'DRY_ARCHIVED'
                      AND COALESCE(trail_rule, '') != 'SQZ'
                      AND trade_key NOT LIKE '%:SQZ:%'
                      AND trade_key NOT LIKE '%:ARCH25R:%'
                      AND ABS(COALESCE(expected_r, 0.0) - 2.5) < 0.05
                    """,
                    (keep_setup,),
                )
                self.set_kv("pm288_z2_epoch_v1", True)
                self.set_kv("pm288_z2_keyfree_v1", True)
            if need_mt5_clone_dedup:
                # Archive +1800s/+3600s offset-shifted MT5 CFD/FX duplicate rows while keeping earliest true-UTC row.
                cand_rows = self._conn.execute(
                    """
                    SELECT id, sym, side, COALESCE(NULLIF(trail_rule, ''), 'Z2') AS tag,
                           entry_price, COALESCE(orig_sl_price, sl_price) AS sl_ref,
                           COALESCE(liq_usd, 0.0) AS liq_ref, COALESCE(confirm_bar_at, 0) AS cb_ts
                    FROM trades
                    WHERE mode = 'DRY' AND setup_type = ? AND status != 'DRY_ARCHIVED'
                    ORDER BY confirm_bar_at ASC, id ASC
                    """,
                    (keep_setup,),
                ).fetchall()
                tz_clone_ids: list[int] = []
                seen_anchors: dict[tuple[str, str, str, float, float, float], list[int]] = {}
                for cr in cand_rows:
                    cb_val = int(cr["cb_ts"] or 0)
                    sig_fp = (
                        str(cr["sym"] or "").upper(),
                        str(cr["side"] or "").lower(),
                        str(cr["tag"] or "Z2").upper(),
                        round(float(cr["entry_price"] or 0.0), 6),
                        round(float(cr["sl_ref"] or 0.0), 5),
                        round(float(cr["liq_ref"] or 0.0), 1),
                    )
                    anchors = seen_anchors.setdefault(sig_fp, [])
                    if any(abs(cb_val - a_cb) <= 5400 for a_cb in anchors):
                        tz_clone_ids.append(int(cr["id"]))
                    else:
                        anchors.append(cb_val)
                if tz_clone_ids:
                    ph_tz = ",".join("?" for _ in tz_clone_ids)
                    tcur = self._conn.execute(
                        f"""
                        UPDATE trades
                        SET status = 'DRY_ARCHIVED',
                            unrealized_pnl_usd = 0.0,
                            trade_key = CASE
                                WHEN trade_key NOT LIKE '%:ARCHTZ:%' THEN trade_key || ':ARCHTZ:' || CAST(id AS TEXT)
                                ELSE trade_key
                            END
                        WHERE id IN ({ph_tz})
                        """,
                        tz_clone_ids,
                    )
                    moved += int(tcur.rowcount or 0)
                self.set_kv("mt5_tz_clone_dedup_v1", True)
            if need_disallowed_keyfree:
                # Free canonical trade_key slots held by earlier DRY_ARCHIVED rows lacking :ARCH suffixes
                # so re-enabling an asset cleanly restores all active 14d setups.
                self._conn.execute(
                    """
                    UPDATE trades
                    SET trade_key = trade_key || ':ARCHDIS:' || CAST(id AS TEXT)
                    WHERE mode = 'DRY' AND setup_type = ? AND status = 'DRY_ARCHIVED'
                      AND trade_key NOT LIKE '%:ARCH%'
                    """,
                    (keep_setup,),
                )
                self.set_kv("disallowed_arch_keyfree_v1", True)
            if rebal_clusters:
                self._rebalance_z2_clusters(rebal_clusters, setup_type=keep_setup)
            self._conn.commit()
        if moved > 0:
            with self._lock:
                self._bump_ledger_revision_locked(now_i)
                self._conn.commit()
            self.append_log(
                level="INFO",
                mode="DRY",
                event_type="STRATEGY_MIGRATE",
                setup_type=keep_setup,
                message=f"Archived {moved} legacy/duplicate DRY row(s); Dry ledger locked exclusively to {keep_setup}",
                payload={"archived": moved, "active_strategy": keep_setup},
                ts=now_i,
            )
        return moved

    def _rebalance_z2_clusters(
        self,
        touched_clusters: set[int] | list[int],
        *,
        setup_type: str = "30M_DUAL_Z2_SQZ",
        cluster_cap: float = 6.0,
        max_k: int = 3,
        now_ts: int | None = None,
        inserted_keys: set[str] | None = None,
        updated_ids: set[int] | None = None,
        dry_cost_bps_by_class: dict[str, float] | None = None,
    ) -> tuple[int, int]:
        """Re-apply Per-30m-Cluster Top-K risk cap while keeping settled DRY_CLOSED rows immutable."""
        ins_k = inserted_keys if inserted_keys is not None else set()
        upd_i = updated_ids if updated_ids is not None else set()
        updated = 0
        capped_now = 0
        for cb_ts in sorted(touched_clusters):
            cl_rows = self._conn.execute(
                """
                SELECT id, trade_key, sym, side, status, entry_price, sl_price, orig_sl_price,
                       mark_price, risk_usd, realized_pnl_usd, realized_r, unrealized_pnl_usd,
                       est_cost_usd, exit_reason, trail_phase, closed_ts, liq_usd, z_score,
                       trail_rule, cluster_rank, cluster_size
                FROM trades
                WHERE mode='DRY' AND setup_type=? AND confirm_bar_at=?
                  AND status IN ('DRY_OPEN', 'DRY_CLOSED', 'DRY_CAPPED')
                """,
                (setup_type, int(cb_ts)),
            ).fetchall()
            if not cl_rows:
                continue
            past_admission = now_ts is not None and int(now_ts) > int(cb_ts) + 3600

            def _is_frozen_closed(row_obj) -> bool:
                return (
                    past_admission
                    and str(row_obj["status"]) == "DRY_CLOSED"
                    and str(row_obj["trade_key"]) not in ins_k
                )

            ordered = sorted(
                cl_rows,
                key=lambda r: (
                    0 if _is_frozen_closed(r) else 1,
                    # Z2 entries first: SQZ rows carry ATRp*100 pseudo z-scores which must
                    # never outrank a real liquidation Z inside a mixed cluster
                    # (Patch 0003 follow-up).
                    1 if str(r["trail_rule"] or "").upper() == "SQZ" else 0,
                    # Patch 0003: Z-score first (signal quality), liq_usd as the
                    # secondary tiebreak — matches TradeSignalsPanel cluster sort.
                    -float(r["z_score"] or 0.0),
                    -float(r["liq_usd"] or 0.0),
                    str(r["sym"]).upper(),
                    int(r["id"]),
                ),
            )
            cl_size = len(ordered)
            active_n = min(cl_size, max_k)
            split_risk = round(cluster_cap / max(1, active_n), 2)

            for rank_idx, cr in enumerate(ordered, start=1):
                cid = int(cr["id"])
                ckey = str(cr["trade_key"])
                c_st = str(cr["status"])
                if _is_frozen_closed(cr):
                    # Immutable settled DRY_CLOSED row from an earlier cycle: never wipe PnL or alter risk
                    continue
                if rank_idx > max_k:
                    need_cap = (
                        c_st != "DRY_CAPPED"
                        or abs(float(cr["risk_usd"] or 0.0)) > 1e-9
                        or abs(float(cr["realized_pnl_usd"] or 0.0)) > 1e-9
                        or abs(float(cr["unrealized_pnl_usd"] or 0.0)) > 1e-9
                        or abs(float(cr["est_cost_usd"] or 0.0)) > 1e-9
                        or str(cr["exit_reason"] or "") != "CLUSTER_CAPPED"
                        or cr["cluster_rank"] != rank_idx
                        or cr["cluster_size"] != cl_size
                    )
                    if need_cap:
                        self._conn.execute(
                            """
                            UPDATE trades SET
                                status='DRY_CAPPED', risk_usd=0.0,
                                realized_pnl_usd=0.0, unrealized_pnl_usd=0.0,
                                est_cost_usd=0.0, exit_reason='CLUSTER_CAPPED',
                                trail_phase='CLUSTER_CAPPED',
                                cluster_rank=?, cluster_size=?
                            WHERE id=?
                            """,
                            (rank_idx, cl_size, cid),
                        )
                        if c_st != "DRY_CAPPED":
                            capped_now += 1
                            if ckey not in ins_k and cid not in upd_i:
                                updated += 1
                                upd_i.add(cid)
                    continue

                # Un-cap row if dedup reduced cluster size into top max_k
                restored_status = c_st
                restored_reason = str(cr["exit_reason"] or "")
                restored_phase = str(cr["trail_phase"] or "")
                if c_st == "DRY_CAPPED":
                    restored_status = "DRY_CLOSED" if cr["closed_ts"] else "DRY_OPEN"
                    restored_reason = restored_reason if restored_reason not in ("", "CLUSTER_CAPPED") else (
                        "FULL_TP_HIT" if float(cr["realized_r"] or 0.0) > 0 else ("SL_HIT" if cr["closed_ts"] else "")
                    )
                    restored_phase = restored_reason or "ACTIVE"

                c_entry = float(cr["entry_price"])
                c_sl = float(cr["orig_sl_price"] or cr["sl_price"])
                c_side = str(cr["side"]).lower()
                c_bps: float | None = None
                if dry_cost_bps_by_class:
                    try:
                        from liquidation_terminal.engine.z2_live_executor import _symbol_asset_class
                        c_bps = dry_cost_bps_by_class.get(_symbol_asset_class(str(cr["sym"] or "")))
                    except Exception:
                        c_bps = None
                new_cost = self._calc_z2_notional_cost(c_entry, c_sl, split_risk, cost_bps=c_bps)
                if restored_status == "DRY_CLOSED":
                    new_real_pnl = round(float(cr["realized_r"] or 0.0) * split_risk, 2)
                    new_upnl = 0.0
                else:
                    dist_c = max(abs(c_entry - c_sl), 1e-9)
                    d_sign_c = 1.0 if c_side == "long" else -1.0
                    mark_c = float(cr["mark_price"] or c_entry)
                    r_flt_c = ((mark_c - c_entry) * d_sign_c) / dist_c
                    new_real_pnl = 0.0
                    new_upnl = round(r_flt_c * split_risk, 2)

                need_recalc = (
                    restored_status != c_st
                    or abs(float(cr["risk_usd"] or 0.0) - split_risk) > 1e-6
                    or abs(float(cr["realized_pnl_usd"] or 0.0) - new_real_pnl) > 1e-6
                    or abs(float(cr["unrealized_pnl_usd"] or 0.0) - new_upnl) > 1e-6
                    or abs(float(cr["est_cost_usd"] or 0.0) - new_cost) > 1e-6
                    or cr["cluster_rank"] != rank_idx
                    or cr["cluster_size"] != cl_size
                )
                if need_recalc:
                    self._conn.execute(
                        """
                        UPDATE trades SET
                            status=?, exit_reason=?, trail_phase=?,
                            risk_usd=?, realized_pnl_usd=?, unrealized_pnl_usd=?,
                            est_cost_usd=?, cluster_rank=?, cluster_size=?
                        WHERE id=?
                        """,
                        (
                            restored_status, restored_reason, restored_phase,
                            split_risk, new_real_pnl, new_upnl, new_cost, rank_idx, cl_size, cid,
                        ),
                    )
                    if ckey not in ins_k and cid not in upd_i:
                        updated += 1
                        upd_i.add(cid)
        return updated, capped_now

    def archive_disallowed_z2_trades(
        self,
        allowed_pairs: set[tuple[str, str]] | frozenset[tuple[str, str]] | None,
        keep_setup: str = "30M_DUAL_Z2_SQZ",
        now_ts: int | None = None,
        profile_name: str | None = None,
        allow_sqz: bool = True,
        blocked_classes: tuple[str, ...] | list[str] | frozenset[str] | set[str] | None = None,
    ) -> int:
        """Archive active (DRY_OPEN / DRY_CAPPED) trades outside allowed pairs/classes while preserving settled DRY_CLOSED P&L."""
        now_i = int(time.time() if now_ts is None else now_ts)
        blocked_cls_set = frozenset(str(c).upper().strip() for c in (blocked_classes or ()) if str(c).strip())
        cls_fn = None
        if blocked_cls_set:
            try:
                from liquidation_terminal.engine.z2_live_executor import _symbol_asset_class
                cls_fn = _symbol_asset_class
            except Exception:
                cls_fn = None
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, sym, side, trade_key, liq_usd FROM trades
                WHERE mode = 'DRY' AND setup_type = ? AND status IN ('DRY_OPEN', 'DRY_CAPPED')
                """,
                (keep_setup,),
            ).fetchall()
            drop_ids = [
                int(r["id"])
                for r in rows
                if (
                    allowed_pairs is not None
                    and (str(r["sym"] or "").upper().strip(), str(r["side"] or "").lower().strip()) not in allowed_pairs
                )
                or (
                    not allow_sqz
                    and (":SQZ:" in str(r["trade_key"] or "").upper() or float(r["liq_usd"] or 0.0) <= 0.0)
                )
                or (
                    cls_fn is not None
                    and cls_fn(str(r["sym"] or "")) in blocked_cls_set
                )
            ]
            if not drop_ids:
                if profile_name:
                    self.set_kv("dry_profile", str(profile_name))
                return 0
            ph = ",".join("?" for _ in drop_ids)
            cur = self._conn.execute(
                f"""
                UPDATE trades
                SET status = 'DRY_ARCHIVED',
                    unrealized_pnl_usd = 0.0,
                    trade_key = CASE
                        WHEN trade_key NOT LIKE '%:ARCHDIS:%' THEN trade_key || ':ARCHDIS:' || CAST(id AS TEXT)
                        ELSE trade_key
                    END
                WHERE id IN ({ph})
                """,
                drop_ids,
            )
            moved = int(cur.rowcount or 0)
            eff_profile = str(profile_name or "Z2_CURATED_ALLOWLIST_36")
            self.set_kv("dry_profile", eff_profile)
            self._conn.commit()
        if moved > 0:
            with self._lock:
                self._bump_ledger_revision_locked(now_i)
                self._conn.commit()
            self.append_log(
                level="INFO",
                mode="DRY",
                event_type="ALLOWLIST_FILTER",
                setup_type=keep_setup,
                message=f"Archived {moved} active disallowed DRY trade(s); filter={eff_profile} ({len(allowed_pairs) if allowed_pairs is not None else 'cls'} pair(s))",
                payload={"archived": moved, "allowlist_size": len(allowed_pairs) if allowed_pairs is not None else None, "profile": eff_profile},
                ts=now_i,
            )
        return moved

    @staticmethod
    def _calc_z2_notional_cost(
        entry_px: float,
        sl_px: float,
        risk_v: float,
        cost_bps: float | None = None,
    ) -> float:
        if risk_v <= 0.0:
            return 0.0
        sl_pct = abs(entry_px - sl_px) / max(entry_px, 1e-12)
        rt_rate = (float(cost_bps) / 10000.0) if (cost_bps is not None and cost_bps > 0.0) else 0.0010
        return round(risk_v * (rt_rate / max(sl_pct, 1e-4)), 2)

    @staticmethod
    def _gap_realized_r(sig: dict[str, Any]) -> float | None:
        """Finite negative realizedR from the tracker (gap-through-SL fill).

        Mirrors `liq_z2_tracker.evaluate_bar_bracket_progression`: raw SL touch
        reports exactly -1.0 while a bar opening beyond the SL reports the true
        (more negative) fill R. Returns None for absent/non-finite/non-negative
        payloads so callers fall back to the legacy hard -1.0.
        """
        raw = sig.get("realizedR")
        if raw is None or isinstance(raw, bool):
            return None
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return None
        return round(v, 4) if math.isfinite(v) and v < 0.0 else None

    @staticmethod
    def _trailed_or_gap_realized_r(sig: dict[str, Any], orig_sl: float) -> float | None:
        raw = sig.get("realizedR")
        if raw is None or isinstance(raw, bool):
            return None
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(v):
            return None
        tr_sl = sig.get("trailSl")
        trail_active = bool(sig.get("trailActive")) or (
            tr_sl is not None and abs(float(tr_sl) - orig_sl) > 1e-12
        )
        if v < 0.0 or trail_active:
            return round(v, 4)
        return None

    def sync_z2_trades(
        self,
        signals: list[dict[str, Any]],
        *,
        setup_type: str = "30M_DUAL_Z2_SQZ",
        risk_usd: float = 6.0,
        sudo_tp_r: float = 1.25,
        cluster_max_trades: int = 3,
        allowed_pairs: set[tuple[str, str]] | frozenset[tuple[str, str]] | None = None,
        now_ts: int | None = None,
        dry_cost_bps_by_class: dict[str, float] | None = None,
    ) -> dict[str, int]:
        """Upsert & synchronize Option B F3 Z2 signals with per-30m-cluster Top-3 risk cap."""
        now_i = int(time.time() if now_ts is None else now_ts)
        cluster_cap = round(max(1.0, float(risk_usd)), 2)
        max_k = max(1, int(cluster_max_trades))
        inserted = 0
        updated = 0
        closed_now = 0
        capped_now = 0
        touched_clusters: set[int] = set()
        inserted_keys: set[str] = set()
        updated_ids: set[int] = set()

        with self._lock:
            for sig in signals:
                sym_raw = str(sig.get("sym") or "").upper().strip()
                if not sym_raw:
                    continue
                sym = sym_raw[:-4] if sym_raw.endswith("USDT") and len(sym_raw) > 4 else sym_raw
                side = str(sig.get("side") or "").lower().strip()
                if side not in ("long", "short"):
                    continue
                if allowed_pairs is not None and (sym, side) not in allowed_pairs:
                    continue
                confirm_bar_at = int(sig.get("confirmBarAt") or sig.get("confirm_bar_at") or 0)
                confirmed_at = int(sig.get("confirmedAt") or sig.get("confirmed_at") or (confirm_bar_at + 1800 if confirm_bar_at else 0))
                spike_at = int(sig.get("spikeAt") or sig.get("spike_at") or confirm_bar_at or 0)
                entry_px = float(sig.get("confirmClose") or sig.get("entry_price") or 0.0)
                sl_px = float(sig.get("sl") or sig.get("sl_price") or 0.0)
                tp_px = float(sig.get("tp2r") or sig.get("tp_price") or 0.0)
                if confirm_bar_at <= 0 or entry_px <= 0 or sl_px <= 0 or tp_px <= 0:
                    continue
                dist = abs(entry_px - sl_px)
                if dist <= 1e-12:
                    continue

                t_status = str(sig.get("tradeStatus") or "RUNNING").upper()
                max_r_in = float(sig.get("maxR") or 0.0)
                mae_r_in = float(sig.get("maeR") or 0.0)
                sudo_in = bool(sig.get("sudoTpHit") or (t_status in ("TP", "SUDO_TP")) or (max_r_in >= sudo_tp_r))
                sudo_ts_in = int(sig["sudoTpAt"]) if sig.get("sudoTpAt") else None
                exit_at_in = int(sig["exitAt"]) if sig.get("exitAt") else None
                exit_px_in = float(sig["exitPrice"]) if sig.get("exitPrice") else None
                raw_tag = str(sig.get("setupTag") or sig.get("setup_tag") or sig.get("trail_rule") or "").upper().strip()
                liq_v = float(sig.get("liquidationUsd") or 0.0)
                if raw_tag == "SQZ":
                    sig_tag = "SQZ"
                elif raw_tag == "Z2":
                    sig_tag = "Z2"
                else:
                    # Stale UI payloads omitting setupTag must match any existing SQZ row (or infer SQZ when liq_usd <= 0)
                    sqz_key = f"DRY:{sym}:30M:{setup_type}:SQZ:{side}:{confirm_bar_at}"
                    has_sqz = self._conn.execute(
                        "SELECT 1 FROM trades WHERE trade_key = ? AND status != 'DRY_ARCHIVED'",
                        (sqz_key,),
                    ).fetchone()
                    sig_tag = "SQZ" if (has_sqz or (setup_type == "30M_DUAL_Z2_SQZ" and liq_v <= 0.0)) else "Z2"
                atr_div = 1.75 if sig_tag == "SQZ" else 2.25
                atr_v = float(sig.get("atr") or 0.0) or round(dist / atr_div, 8)
                z_v = float(sig.get("zScore") or sig.get("volZ") or 0.0)
                fr_bps_v: float | None = None
                if sig.get("frBps") is not None and not isinstance(sig.get("frBps"), bool):
                    try:
                        fb_f = float(sig["frBps"])
                        if math.isfinite(fb_f):
                            fr_bps_v = round(fb_f, 3)
                    except (TypeError, ValueError):
                        pass
                elif sig.get("fr") is not None and not isinstance(sig.get("fr"), bool):
                    try:
                        fb_f = float(sig["fr"]) * 10000.0
                        if math.isfinite(fb_f):
                            fr_bps_v = round(fb_f, 3)
                    except (TypeError, ValueError):
                        pass

                risk_v = round(max(1.0, float(sig.get("risk_usd") or cluster_cap)), 2)
                raw_last_cts = sig.get("lastTfCts")
                trail_active_in = bool(sig.get("trailActive"))
                has_chron_trail = (
                    trail_active_in
                    and (sig.get("trailSl") is not None)
                    and (raw_last_cts is not None)
                )
                last_cts_in = int(exit_at_in or (min(now_i, int(raw_last_cts)) if has_chron_trail else confirmed_at))
                trail_sl_in = float(sig["trailSl"]) if (sig.get("trailSl") is not None and float(sig["trailSl"]) > 0.0) else sl_px
                best_px_in = float(sig["bestPx"]) if (sig.get("bestPx") is not None and float(sig["bestPx"]) > 0.0) else entry_px
                trade_key = f"DRY:{sym}:30M:{setup_type}:{sig_tag}:{side}:{confirm_bar_at}"
                cls_cost_bps: float | None = None
                if dry_cost_bps_by_class:
                    try:
                        from liquidation_terminal.engine.z2_live_executor import _symbol_asset_class
                        cls_cost_bps = dry_cost_bps_by_class.get(_symbol_asset_class(sym))
                    except Exception:
                        cls_cost_bps = None
                est_cost = self._calc_z2_notional_cost(entry_px, sl_px, risk_v, cost_bps=cls_cost_bps)
                d_sign = 1.0 if side == "long" else -1.0
                default_tp_r = round(((tp_px - entry_px) * d_sign) / max(dist, 1e-9), 3)
                if setup_type == "30M_DUAL_Z2_SQZ" and sig_tag == "Z2" and abs(default_tp_r - 2.5) < 0.05:
                    continue
                touched_clusters.add(confirm_bar_at)

                row = self._conn.execute(
                    "SELECT * FROM trades WHERE trade_key = ?",
                    (trade_key,),
                ).fetchone()
                if row is None:
                    clone_row = None
                    if liq_v > 0.0:
                        clone_row = self._conn.execute(
                            """
                            SELECT id FROM trades
                            WHERE mode = 'DRY' AND sym = ? AND setup_type = ? AND side = ?
                              AND status != 'DRY_ARCHIVED'
                              AND COALESCE(NULLIF(trail_rule, ''), 'Z2') = ?
                              AND ABS(COALESCE(confirm_bar_at, 0) - ?) BETWEEN 1800 AND 50400
                              AND (ABS(COALESCE(confirm_bar_at, 0) - ?) % 1800) = 0
                              AND ABS(COALESCE(entry_price, 0.0) - ?) <= 1e-6 * MAX(1.0, ABS(?))
                              AND ABS(COALESCE(orig_sl_price, sl_price, 0.0) - ?) <= 1e-5 * MAX(1.0, ABS(?))
                              AND COALESCE(liq_usd, 0.0) > 0.0
                              AND ABS(COALESCE(liq_usd, 0.0) - ?) <= 1.0
                            ORDER BY confirm_bar_at ASC, id ASC
                            LIMIT 1
                            """,
                            (sym, setup_type, side, sig_tag, confirm_bar_at, confirm_bar_at, entry_px, entry_px, sl_px, sl_px, liq_v),
                        ).fetchone()
                    if clone_row is not None:
                        continue
                    if t_status == "TP":
                        real_r = round(float(sig["realizedR"]), 3) if sig.get("realizedR") is not None else default_tp_r
                        real_pnl = round(real_r * risk_v, 2)
                        ex_px = exit_px_in or tp_px
                        ex_ts = exit_at_in or now_i
                        db_status, ex_reason = "DRY_CLOSED", "FULL_TP_HIT"
                        max_r_in = max(max_r_in, real_r)
                        sudo_in = True
                        upnl = 0.0
                    elif t_status in ("SL", "SUDO_TP"):
                        # Honour trailed-SL and gap-through-SL realizedR rather than collapsing to -1.0
                        gap_rr = self._trailed_or_gap_realized_r(sig, sl_px)
                        real_r = gap_rr if gap_rr is not None else -1.0
                        real_pnl = round(real_r * risk_v, 2)
                        ex_px = exit_px_in or (trail_sl_in if has_chron_trail else sl_px)
                        ex_ts = exit_at_in or now_i
                        db_status = "DRY_CLOSED"
                        ex_reason = "SUDO_TP_HIT" if (t_status == "SUDO_TP" or sudo_in or real_r >= 0.0) else "SL_HIT"
                        sudo_in = ex_reason == "SUDO_TP_HIT"
                        upnl = 0.0
                    else:
                        real_r, real_pnl, ex_px, ex_ts = 0.0, 0.0, None, None
                        db_status, ex_reason = "DRY_OPEN", ""
                        upnl = 0.0
                        if not has_chron_trail:
                            # Prevent end-of-window future maxR from falsely triggering STEP2/STEP3 trail on bar 1
                            max_r_in, mae_r_in = 0.0, 0.0
                            sudo_in, sudo_ts_in = False, None
                            trail_sl_in, best_px_in = sl_px, entry_px
                            last_cts_in = confirmed_at
                    self._conn.execute(
                        """
                        INSERT INTO trades(
                            trade_key, mode, sym, mt5_symbol, tf, setup_type, side, lots,
                            entry_price, sl_price, tp_price, orig_sl_price, risk_usd, expected_r,
                            status, opened_ts, filled_ts, closed_ts, exit_price, mark_price,
                            realized_pnl_usd, realized_r, unrealized_pnl_usd, max_r, mae_r,
                            best_px, trail_sl, trail_rule, trail_phase, exit_reason,
                            closed_atr, last_tf_cts, est_cost_usd,
                            sudo_tp_hit, sudo_tp_ts, sudo_tp_r, spike_at, confirm_bar_at,
                            z_score, liq_usd, fr_bps
                        )
                        VALUES(
                            ?, 'DRY', ?, ?, '30M', ?, ?, 0.01,
                            ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?,
                            ?, ?, ?, ?, ?,
                            ?, ?, ?,
                            ?, ?, ?, ?, ?,
                            ?, ?, ?
                        )
                        """,
                        (
                            trade_key, sym, sym, setup_type, side,
                            entry_px, sl_px, tp_px, sl_px, risk_v, round(default_tp_r, 2),
                            db_status, confirmed_at, confirmed_at, ex_ts, ex_px, ex_px or entry_px,
                            real_pnl, real_r, upnl, round(max_r_in, 4), round(mae_r_in, 4),
                            best_px_in, trail_sl_in, sig_tag, ex_reason or "ACTIVE", ex_reason,
                            atr_v, last_cts_in, est_cost,
                            1 if sudo_in else 0, sudo_ts_in, sudo_tp_r, spike_at, confirm_bar_at,
                            z_v, liq_v, fr_bps_v,
                        ),
                    )
                    inserted += 1
                    inserted_keys.add(trade_key)
                    continue

                tid = int(row["id"])
                cur_status = str(row["status"])
                if cur_status == "DRY_CAPPED":
                    if fr_bps_v is not None and row["fr_bps"] is None:
                        self._conn.execute("UPDATE trades SET fr_bps=? WHERE id=?", (fr_bps_v, tid))
                    continue

                cur_risk = float(row["risk_usd"] or risk_v)
                cur_max_r = float(row["max_r"] or 0.0)
                cur_mae_r = float(row["mae_r"] or 0.0)
                cur_sudo = bool(int(row["sudo_tp_hit"] or 0))
                cur_sudo_ts = row["sudo_tp_ts"]
                cur_cts = int(row["last_tf_cts"] or 0)
                best_max_r = max(cur_max_r, max_r_in)
                best_mae_r = min(cur_mae_r, mae_r_in)
                best_sudo = cur_sudo or sudo_in or (best_max_r >= sudo_tp_r)
                best_sudo_ts = cur_sudo_ts or sudo_ts_in

                if cur_status == "DRY_OPEN" and t_status in ("TP", "SL", "SUDO_TP"):
                    if t_status == "TP":
                        real_r = round(float(sig["realizedR"]), 3) if sig.get("realizedR") is not None else default_tp_r
                        ex_px = exit_px_in or tp_px
                        ex_reason = "FULL_TP_HIT"
                        best_sudo = True
                        best_max_r = max(best_max_r, real_r)
                    else:
                        # Honour trailed-SL and gap-through-SL realizedR rather than collapsing to -1.0
                        gap_rr = self._trailed_or_gap_realized_r(sig, float(row["orig_sl_price"] or sl_px))
                        real_r = gap_rr if gap_rr is not None else -1.0
                        ex_px = exit_px_in or (trail_sl_in if has_chron_trail else sl_px)
                        ex_reason = "SUDO_TP_HIT" if (t_status == "SUDO_TP" or best_sudo or real_r >= 0.0) else "SL_HIT"
                        best_sudo = ex_reason == "SUDO_TP_HIT"
                    real_pnl = round(real_r * cur_risk, 2)
                    ex_ts = exit_at_in or now_i
                    self._conn.execute(
                        """
                        UPDATE trades SET
                            status='DRY_CLOSED', closed_ts=?, exit_price=?, mark_price=?,
                            realized_pnl_usd=?, realized_r=?, unrealized_pnl_usd=0.0,
                            max_r=?, mae_r=?, best_px=?, trail_sl=?, sudo_tp_hit=?, sudo_tp_ts=?,
                            trail_phase=?, exit_reason=?, fr_bps=COALESCE(fr_bps, ?),
                            last_tf_cts=MAX(last_tf_cts, ?)
                        WHERE id=?
                        """,
                        (
                            ex_ts, ex_px, ex_px, real_pnl, real_r,
                            round(best_max_r, 4), round(best_mae_r, 4),
                            best_px_in, trail_sl_in,
                            1 if best_sudo else 0, best_sudo_ts,
                            ex_reason, ex_reason, fr_bps_v, last_cts_in, tid,
                        ),
                    )
                    closed_now += 1
                    updated += 1
                    updated_ids.add(tid)
                else:
                    fix_stale_reason = (
                        cur_status == "DRY_CLOSED"
                        and best_sudo
                        and str(row["exit_reason"] or "") == "SL_HIT"
                    )
                    need_fr_fill = fr_bps_v is not None and row["fr_bps"] is None
                    if (
                        best_max_r > cur_max_r + 1e-6
                        or best_mae_r < cur_mae_r - 1e-6
                        or best_sudo != cur_sudo
                        or last_cts_in > cur_cts
                        or fix_stale_reason
                        or need_fr_fill
                    ):
                        if fix_stale_reason:
                            self._conn.execute(
                                """
                                UPDATE trades SET
                                    max_r=?, mae_r=?, sudo_tp_hit=?, sudo_tp_ts=?,
                                    exit_reason='SUDO_TP_HIT', trail_phase='SUDO_TP_HIT',
                                    fr_bps=COALESCE(fr_bps, ?),
                                    last_tf_cts=MAX(last_tf_cts, ?)
                                WHERE id=?
                                """,
                                (
                                    round(best_max_r, 4), round(best_mae_r, 4),
                                    1 if best_sudo else 0, best_sudo_ts,
                                    fr_bps_v, last_cts_in, tid,
                                ),
                            )
                        else:
                            self._conn.execute(
                                """
                                UPDATE trades SET
                                    max_r=?, mae_r=?, sudo_tp_hit=?, sudo_tp_ts=?,
                                    fr_bps=COALESCE(fr_bps, ?),
                                    last_tf_cts=MAX(last_tf_cts, ?)
                                WHERE id=?
                                """,
                                (
                                    round(best_max_r, 4), round(best_mae_r, 4),
                                    1 if best_sudo else 0, best_sudo_ts,
                                    fr_bps_v, last_cts_in, tid,
                                ),
                            )
                        updated += 1
                        updated_ids.add(tid)

            # Enforce order-independent Per-30m-Cluster Top-K Risk Cap
            upd_rebal, cap_rebal = self._rebalance_z2_clusters(
                touched_clusters,
                setup_type=setup_type,
                cluster_cap=cluster_cap,
                max_k=max_k,
                now_ts=now_i,
                inserted_keys=inserted_keys,
                updated_ids=updated_ids,
                dry_cost_bps_by_class=dry_cost_bps_by_class,
            )
            updated += upd_rebal
            capped_now += cap_rebal

            if inserted or updated or closed_now or capped_now:
                self._bump_ledger_revision_locked(now_i)
            self._conn.commit()
        return {"inserted": inserted, "updated": updated, "closed": closed_now, "capped": capped_now}

    def get_z2_state_snapshot(
        self,
        limit: int = 2000,
        setup_type: str = "30M_DUAL_Z2_SQZ",
        *,
        active_syms: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Return persistent DRY dual-edge trades & per-asset performance breakdown."""
        active_set = self._norm_active_syms(active_syms)
        with self._lock:
            rows = [
                dict(r)
                for r in self._conn.execute(
                    """
                    SELECT id, trade_key, sym, side, status, entry_price, sl_price, trail_sl, tp_price,
                           orig_sl_price, risk_usd, expected_r, opened_ts, closed_ts, exit_price, mark_price,
                           realized_pnl_usd, realized_r, unrealized_pnl_usd, max_r, mae_r,
                           sudo_tp_hit, sudo_tp_ts, sudo_tp_r, spike_at, confirm_bar_at,
                           z_score, liq_usd, closed_atr, last_tf_cts, exit_reason, est_cost_usd,
                           fr_bps, cluster_rank, cluster_size, trail_rule AS setup_tag
                    FROM trades
                    WHERE mode='DRY' AND setup_type=? AND status IN ('DRY_OPEN', 'DRY_CLOSED', 'DRY_CAPPED')
                    ORDER BY opened_ts DESC, id DESC
                    LIMIT ?
                    """,
                    (str(setup_type), int(limit)),
                ).fetchall()
            ]
        if active_set is not None:
            def _z2_keep(sym_raw: Any) -> bool:
                su = str(sym_raw or "").upper().strip()
                if su.endswith("USDT") and len(su) > 4:
                    su = su[:-4]
                return su in active_set

            rows = [r for r in rows if _z2_keep(r.get("sym"))]
        by_asset: dict[str, dict[str, Any]] = {}
        for r in rows:
            st = str(r["status"])
            if st == "DRY_CAPPED":
                continue
            sym = str(r["sym"]).upper()
            ex_reason = str(r.get("exit_reason") or "")
            sudo_hit = bool(int(r.get("sudo_tp_hit") or 0))
            max_r_v = float(r.get("max_r") or 0.0)
            b = by_asset.setdefault(sym, {
                "sym": sym,
                "trades": 0,
                "running": 0,
                "full_tp": 0,
                "sudo_tp": 0,
                "sudo_only_sl": 0,
                "sl": 0,
                "pnl_usd": 0.0,
                "cost_usd": 0.0,
                "net_r": 0.0,
                "mfe_sum": 0.0,
            })
            b["trades"] += 1
            b["mfe_sum"] += max_r_v
            b["cost_usd"] += float(r.get("est_cost_usd") or 0.0)
            if sudo_hit:
                b["sudo_tp"] += 1
            if st == "DRY_OPEN":
                b["running"] += 1
                dist = max(abs(float(r["entry_price"]) - float(r["orig_sl_price"])), 1e-9)
                px = float(r.get("mark_price") or r["entry_price"])
                d_sign = 1.0 if str(r["side"]).lower() == "long" else -1.0
                r_flt = ((px - float(r["entry_price"])) * d_sign) / dist
                b["pnl_usd"] += float(r.get("unrealized_pnl_usd") or 0.0)
                b["net_r"] += r_flt
            else:
                if ex_reason in ("FULL_TP_HIT", "TP_HIT") or (ex_reason not in ("SUDO_TP_HIT", "SL_HIT", "TRAIL_LOCK_WIN") and not sudo_hit and float(r.get("realized_r") or 0.0) > 0):
                    b["full_tp"] += 1
                elif sudo_hit or ex_reason in ("SUDO_TP_HIT", "TRAIL_LOCK_WIN"):
                    b["sudo_only_sl"] += 1
                else:
                    b["sl"] += 1
                b["pnl_usd"] += float(r.get("realized_pnl_usd") or 0.0)
                b["net_r"] += float(r.get("realized_r") or 0.0)
        asset_stats = []
        for b in by_asset.values():
            closed_n = b["full_tp"] + b["sudo_only_sl"] + b["sl"]
            wr_pct = round((b["full_tp"] / closed_n) * 100.0, 1) if closed_n > 0 else 0.0
            sudo_rate_pct = round((b["sudo_tp"] / b["trades"]) * 100.0, 1) if b["trades"] > 0 else 0.0
            avg_mfe_r = round(b["mfe_sum"] / b["trades"], 2) if b["trades"] > 0 else 0.0
            hint = (
                "Strong 5.0R" if (closed_n >= 2 and wr_pct >= 28.0)
                else ("High MFE (No BE)" if (b["sudo_only_sl"] >= 2 or (sudo_rate_pct - wr_pct >= 25.0 and b["trades"] >= 3))
                      else ("Widen SL / Low MFE" if (closed_n >= 3 and wr_pct < 20.0 and avg_mfe_r < 0.85)
                            else "Collecting sample"))
            )
            asset_stats.append({
                "sym": b["sym"],
                "trades": b["trades"],
                "running": b["running"],
                "full_tp": b["full_tp"],
                "sudo_tp": b["sudo_tp"],
                "sudo_only_sl": b["sudo_only_sl"],
                "sl": b["sl"],
                "wr_pct": wr_pct,
                "sudo_rate_pct": sudo_rate_pct,
                "avg_mfe_r": avg_mfe_r,
                "net_r": round(b["net_r"], 2),
                "pnl_usd": round(b["pnl_usd"], 2),
                "cost_usd": round(b["cost_usd"], 2),
                "hint": hint,
            })
        asset_stats.sort(key=lambda x: (x["pnl_usd"], x["net_r"], x["trades"]), reverse=True)
        return {
            "z2_trades": rows,
            "z2_asset_stats": asset_stats,
            "ledger_revision": self.get_ledger_revision(),
        }

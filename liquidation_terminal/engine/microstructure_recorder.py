"""P1-P4 Live Microstructure, Options GEX & Signal Decision Recorder.

Eliminates future research blind spots by persistently capturing point-in-time:
  1. Quote-event L2 MLOFI / spread / book-wall pull & imbalance / Spot-vs-Perp CVD / Coinbase premium
  2. Event-time Hawkes trade intensity & volume-clock VPIN rank
  3. Live Deribit + Bybit Options Gamma Exposure (gamma_flip, net_gex, 25d skew)
  4. Timestamped Z2+BOS + Legend Trap/Abs + Physics + OI Flush signal audit decisions
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Mapping, Sequence

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS microstructure_snapshots (
    ts INTEGER NOT NULL,
    sym TEXT NOT NULL,
    mid_px REAL,
    spread_bps REAL,
    mlofi_l5 REAL,
    book_imb_pct REAL,
    wall_pull_rate REAL,
    perp_cvd REAL,
    spot_cvd REAL,
    coinbase_prem_bps REAL,
    vpin_rank REAL,
    hawkes_nt_ratio REAL,
    net_gex REAL,
    gamma_flip REAL,
    skew_25d REAL,
    dxy_ret1h REAL,
    us10y_chg REAL,
    PRIMARY KEY (ts, sym)
);
CREATE INDEX IF NOT EXISTS idx_micro_sym_ts ON microstructure_snapshots(sym, ts DESC);

CREATE TABLE IF NOT EXISTS signal_audit_log (
    confirm_bar_at INTEGER NOT NULL,
    sym TEXT NOT NULL,
    side TEXT NOT NULL,
    setup_tag TEXT NOT NULL,
    recorded_ts INTEGER NOT NULL,
    z_score REAL,
    vol_z REAL,
    legend_trap INTEGER NOT NULL DEFAULT 0,
    legend_abs INTEGER NOT NULL DEFAULT 0,
    legend_exh INTEGER NOT NULL DEFAULT 0,
    legend_div INTEGER NOT NULL DEFAULT 0,
    legend_aligned INTEGER NOT NULL DEFAULT 0,
    phys_score INTEGER,
    meta_prob REAL,
    oi_flow_state TEXT,
    hawkes_ratio REAL,
    decision TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (confirm_bar_at, sym, side, setup_tag)
);
CREATE INDEX IF NOT EXISTS idx_sigaudit_ts ON signal_audit_log(recorded_ts DESC);
"""


def _opt_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def compute_mlofi_from_levels(bids: Sequence[Sequence[float]], asks: Sequence[Sequence[float]], depth: int = 5) -> float | None:
    """Compute top-K depth-weighted Order Flow / Book Imbalance in [-1, +1]."""
    if not bids or not asks:
        return None
    bid_w = 0.0
    ask_w = 0.0
    k = max(1, min(depth, len(bids), len(asks)))
    for i in range(k):
        w = 1.0 / float(i + 1)
        try:
            bq = float(bids[i][1])
            aq = float(asks[i][1])
        except (IndexError, TypeError, ValueError):
            continue
        if math.isfinite(bq) and bq > 0.0:
            bid_w += w * bq
        if math.isfinite(aq) and aq > 0.0:
            ask_w += w * aq
    tot = bid_w + ask_w
    if tot <= 0.0:
        return None
    return round((bid_w - ask_w) / tot, 5)


class MicrostructureRecorder:
    """Thread-safe recorder sharing a LiveTradeStore connection or managing its own WAL DB."""

    def __init__(self, store_or_path: Any, retention_days: int = 180) -> None:
        self._owns_conn = False
        if hasattr(store_or_path, "_conn") and hasattr(store_or_path, "_lock"):
            self._conn = store_or_path._conn
            self._lock = store_or_path._lock
        else:
            p = Path(store_or_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            self._lock = threading.RLock()
            self._conn = sqlite3.connect(str(p), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._owns_conn = True
        self.retention_sec = max(7, int(retention_days)) * 86400
        self._last_prune_ts = 0
        with self._lock:
            if self._owns_conn:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        if self._owns_conn:
            with self._lock:
                self._conn.close()

    def record_snapshot(self, sym: str, ts: int, payload: Mapping[str, Any]) -> None:
        """Persist one timestamped microstructure & options GEX observation."""
        sym_u = str(sym or "").upper().replace("USDT", "").strip()
        if not sym_u or int(ts) <= 0:
            return
        row = (
            int(ts),
            sym_u,
            _opt_float(payload.get("mid_px")),
            _opt_float(payload.get("spread_bps")),
            _opt_float(payload.get("mlofi_l5")),
            _opt_float(payload.get("book_imb_pct")),
            _opt_float(payload.get("wall_pull_rate")),
            _opt_float(payload.get("perp_cvd")),
            _opt_float(payload.get("spot_cvd")),
            _opt_float(payload.get("coinbase_prem_bps")),
            _opt_float(payload.get("vpin_rank")),
            _opt_float(payload.get("hawkes_nt_ratio")),
            _opt_float(payload.get("net_gex")),
            _opt_float(payload.get("gamma_flip")),
            _opt_float(payload.get("skew_25d")),
            _opt_float(payload.get("dxy_ret1h")),
            _opt_float(payload.get("us10y_chg")),
        )
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO microstructure_snapshots (
                    ts, sym, mid_px, spread_bps, mlofi_l5, book_imb_pct, wall_pull_rate,
                    perp_cvd, spot_cvd, coinbase_prem_bps, vpin_rank, hawkes_nt_ratio,
                    net_gex, gamma_flip, skew_25d, dxy_ret1h, us10y_chg
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(ts, sym) DO UPDATE SET
                    mid_px=COALESCE(excluded.mid_px, microstructure_snapshots.mid_px),
                    mlofi_l5=COALESCE(excluded.mlofi_l5, microstructure_snapshots.mlofi_l5),
                    net_gex=COALESCE(excluded.net_gex, microstructure_snapshots.net_gex),
                    gamma_flip=COALESCE(excluded.gamma_flip, microstructure_snapshots.gamma_flip)
                """,
                row,
            )
            if int(ts) - self._last_prune_ts >= 3600:
                cutoff = int(ts) - self.retention_sec
                self._conn.execute("DELETE FROM microstructure_snapshots WHERE ts < ?", (cutoff,))
                self._conn.execute("DELETE FROM signal_audit_log WHERE recorded_ts < ?", (cutoff,))
                self._last_prune_ts = int(ts)
            self._conn.commit()

    def record_signal_decisions(self, signals: Sequence[Mapping[str, Any]], actions: Sequence[Mapping[str, Any]] | None = None, now_ts: int | None = None) -> int:
        """Persist exact timestamped signal telemetry & execution decisions for zero future holdout blindness."""
        if not signals:
            return 0
        ts_now = int(time.time() if now_ts is None else now_ts)
        act_by_key: dict[tuple[str, str], str] = {}
        for a in (actions or ()):
            sk = (str(a.get("sym") or "").upper().replace("USDT", ""), str(a.get("side") or "").lower())
            if sk[0] and sk[1]:
                act_by_key[sk] = str(a.get("status") or "UNKNOWN")

        count = 0
        with self._lock:
            for s in signals:
                sym_u = str(s.get("sym") or "").upper().replace("USDT", "").strip()
                side = str(s.get("side") or "").lower().strip()
                cb = int(s.get("confirmBarAt") or 0)
                if not sym_u or side not in ("long", "short") or cb <= 0:
                    continue
                tag = str(s.get("setupTag") or "Z2").upper().strip()
                badges = [str(b).upper() for b in (s.get("legendBadges") or ())]
                decision = act_by_key.get((sym_u, side)) or str(s.get("tradeStatus") or "OBSERVED")
                phys = s.get("physScore")
                detail = {
                    "convictionTier": s.get("convictionTier"),
                    "oiFlushExhausted": s.get("oiFlushExhausted"),
                    "volComp": s.get("volComp"),
                    "atrPct": s.get("atrPct"),
                    "markovState": s.get("markovState"),
                    "legendBadges": badges,
                }
                self._conn.execute(
                    """
                    INSERT INTO signal_audit_log (
                        confirm_bar_at, sym, side, setup_tag, recorded_ts, z_score, vol_z,
                        legend_trap, legend_abs, legend_exh, legend_div, legend_aligned,
                        phys_score, meta_prob, oi_flow_state, hawkes_ratio, decision, detail_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(confirm_bar_at, sym, side, setup_tag) DO UPDATE SET
                        decision=excluded.decision,
                        legend_aligned=excluded.legend_aligned,
                        phys_score=COALESCE(excluded.phys_score, signal_audit_log.phys_score),
                        meta_prob=COALESCE(excluded.meta_prob, signal_audit_log.meta_prob)
                    """,
                    (
                        cb, sym_u, side, tag, ts_now,
                        _opt_float(s.get("zScore")),
                        _opt_float(s.get("volZ")),
                        1 if any("TRAP" in b for b in badges) else 0,
                        1 if any("ABS" in b for b in badges) else 0,
                        1 if any("EXH" in b for b in badges) else 0,
                        1 if any("DIV" in b for b in badges) else 0,
                        1 if bool(s.get("legendAligned")) else 0,
                        int(phys) if phys is not None else None,
                        _opt_float(s.get("metaProb")),
                        str(s.get("oiFlowState") or "UNKNOWN"),
                        _opt_float(s.get("hawkesRatio")),
                        decision,
                        json.dumps(detail, separators=(",", ":")),
                    ),
                )
                count += 1
            self._conn.commit()
        return count

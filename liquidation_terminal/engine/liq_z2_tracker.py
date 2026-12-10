"""Exclusive Single-Strategy (`30M_LIQ_Z2_SH`) Backend Tracker, Persistence & Downtime Catch-Up.

Mirrors the exact causal math of `liquidationSpikeSignal.ts`:
  - Universe: All 112 Catalog Assets (`ALL_Z2_SYMBOLS`: 41 Crypto incl. PAXG, 15 Forex,
    8 Commodities, 13 Indices/ETFs, 35 Equities).
  - Trend gate: 4H EMA(89) (`Price < EMA89` -> Short via Short-Liq Z > 2;
    `Price > EMA89` -> Long via Long-Liq Z > 2 when `Z2_SHORT_ONLY` is False).
  - Z-score estimator (`E0_POSMED_W288`): rolling 288-bar `log1p(liq_usd / scale)`
    where `scale = max(median(pos_hist), 1.0)` (zero `$1,000` artificial floor)
    with `sd = max(std(y_hist), 0.15)`.
  - Watch update (latest Z>2 shift): whenever a closed 30m candle hits trend-aligned
    Z > 2 (`S-Liq` below 4H E89 / `L-Liq` above 4H E89), shift active watch to it.
  - Entry trigger: first closed 30m candle closing past `watch["spikeLow"]` (short) or
    `watch["spikeHigh"]` (long) within 48 bars (24h) while 4H EMA89 trend remains intact
    (no funding-rate gate; `frBps` logged for telemetry only).
  - Risk bracket: SL = latest Z>2 candle extreme +- 1.25 * ATR14 (M30);
    SUDO TP = +1.25R milestone (telemetry-only, no BE lock); FULL TP = +3.00R target.
  - Per-30m-cluster risk cap: Top-3 signals per `confirm_bar_at` ranked by
    `(liq_usd DESC, sym ASC)` split `$6.00` total (`$6 / $3 / $2`).
  - Persistent SQLite synchronization: survives localhost restarts, catches up across
    all downtime 30m candles chronologically, and maintains live running Dry PnL.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import logging
import math
import re
import time
from typing import Any

from liquidation_terminal.engine.live_trade_store import LiveTradeStore
from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol
from liquidation_terminal.server.inhouse_liq_engine import (
    build_spike_feed_payload,
    load_hybrid_klines_and_oi,
)

log = logging.getLogger(__name__)

Z2_SETUP_TYPE = "30M_LIQ_Z2_SH"
Z2_SHORT_ONLY = False
Z2_ALLOWLIST_ENABLED = True
Z2_SPIKE_BAR_SEC = 1800
Z2_TREND_BAR_SEC = 14400
Z2_TREND_EMA_PERIOD = 89
Z2_LOOKBACK = 96
Z2_PRIMARY_WIN = 288
Z2_CONFIRMATION_BARS = 48
Z2_TP_R = 3.0
Z2_SUDO_TP_R = 1.25
Z2_SL_ATR_MULT = 1.25
Z2_MIN_FUNDING_RATE: float | None = None
Z2_USE_FUNDING_GATE = False
Z2_ZSCORE_SD_FLOOR = 0.15
Z2_CLUSTER_MAX_TRADES = 3
Z2_CLUSTER_CAP_USD = 6.0
Z2_RISK_USD = Z2_CLUSTER_CAP_USD

ALL_Z2_SYMBOLS: tuple[str, ...] = (
    # Crypto (41, including PAXG)
    "BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "ADA", "AVAX", "LINK", "LTC",
    "DOT", "UNI", "AAVE", "BCH", "NEAR", "XLM", "XMR", "INJ", "SUI", "HYPE",
    "1000PEPE", "1000SHIB", "1000BONK", "WIF", "ZEC", "TAO", "TRX", "APT", "ARB", "OP",
    "TIA", "SEI", "HBAR", "WLD", "ENA", "PENDLE", "RENDER", "ONDO", "TRUMP", "FARTCOIN",
    "PAXG",
    # Forex (15)
    "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD",
    "EURGBP", "EURJPY", "GBPJPY", "AUDJPY", "EURCHF", "CADJPY", "NZDJPY", "EURAUD",
    # Commodities (8)
    "XAU", "XAG", "XPT", "XPD", "CL", "BZ", "NATGAS", "COPPER",
    # Indices & ETFs (13)
    "SPY", "QQQ", "IWM", "SOXL", "SOXS", "TQQQ", "SMH", "XLE", "GDX", "IBIT",
    "EWY", "EWJ", "KORU",
    # Equities & Pre-IPO (35)
    "NVDA", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA", "AMD", "AVGO", "TSM",
    "INTC", "MU", "SNDK", "ARM", "ASML", "ORCL", "PLTR", "NFLX", "CRWD", "SMCI",
    "DELL", "MSTR", "COIN", "HOOD", "CRCL", "JPM", "GS", "XOM", "LLY", "BABA",
    "CRWV", "NBIS", "SPCX", "OPENAI", "ANT",
)
DEFAULT_Z2_CRYPTO_SYMS: tuple[str, ...] = ALL_Z2_SYMBOLS

# Curated 36-(sym, side) Allowlist derived from Arena 4H multi-year OOS (233d) + Local DuckDB 30m OOS (100d):
#   - Keeps 21 Crypto Shorts + 5 Metals/Commodity Shorts + 6 Equity/Index Shorts + 4 Dual-Panel Proven Crypto Longs.
#   - Excludes FX (both sides negative: -0.37R/-0.53R), Equity/Index/Commodity Longs, and 44 multi-year KILL cells.
Z2_CURATED_ALLOWLIST: dict[str, tuple[str, ...]] = {
    # Crypto Short (21)
    "AVAX": ("short",),
    "BNB": ("short",),
    "LTC": ("short",),
    "ETH": ("short",),
    "SOL": ("short",),
    "LINK": ("short",),
    "XLM": ("short",),
    "AAVE": ("short",),
    "DOT": ("short",),
    "BTC": ("short",),
    "ADA": ("short",),
    "XRP": ("short",),
    "DOGE": ("short",),
    "1000PEPE": ("short",),
    "1000SHIB": ("short",),
    "1000BONK": ("short",),
    "APT": ("short",),
    "SEI": ("short",),
    "PENDLE": ("short",),
    "FARTCOIN": ("short",),
    "PAXG": ("short",),
    # Metals / Commodity Short (5)
    "XAG": ("short",),
    "XAU": ("short",),
    "XPD": ("short",),
    "XPT": ("short",),
    "COPPER": ("short",),
    # Vetted Equity / Index Short (6)
    "NVDA": ("short",),
    "COIN": ("short",),
    "PLTR": ("short",),
    "CRCL": ("short",),
    "SNDK": ("short",),
    "QQQ": ("short",),
    # Dual-Panel Proven Crypto Long (4)
    "ZEC": ("long",),
    "UNI": ("long",),
    "XMR": ("long",),
    "NEAR": ("long",),
}
Z2_ALLOWLIST_SYMBOLS: tuple[str, ...] = tuple(Z2_CURATED_ALLOWLIST.keys())
Z2_ALLOWLIST_PAIRS: frozenset[tuple[str, str]] = frozenset(
    (sym, side) for sym, sides in Z2_CURATED_ALLOWLIST.items() for side in sides
)

_SPIKE_SOURCES = {"legend", "synth_mv", "synth_of", "synth_wt"}


def _clean_z2_symbol(sym: str) -> str:
    clean = str(sym or "").strip().upper()
    if not clean:
        return ""
    if "." in clean:
        clean = re.sub(r"\.[A-Z]+$", "", clean)
    if clean.endswith("USDT") and len(clean) > 4:
        clean = clean[:-4]
    return clean


def is_z2_eligible_symbol(sym: str) -> bool:
    """True for any valid catalog/ticker symbol across Crypto, FX, Commodities, Indices & Equities."""
    return bool(_clean_z2_symbol(sym))


def is_z2_crypto_symbol(sym: str) -> bool:
    """Backward-compatible alias: all valid assets are now eligible for 30m Liq Z>2 scanning."""
    return is_z2_eligible_symbol(sym)


def allowed_z2_sides(sym: str, *, apply_allowlist: bool | None = None) -> tuple[str, ...]:
    """Return allowed signal sides ('short'/'long') for `sym` under current mode & curated allowlist."""
    sym_u = _clean_z2_symbol(sym)
    if not sym_u:
        return ()
    base = ("short",) if Z2_SHORT_ONLY else ("short", "long")
    use_allow = Z2_ALLOWLIST_ENABLED if apply_allowlist is None else bool(apply_allowlist)
    if not use_allow:
        return base
    allow = Z2_CURATED_ALLOWLIST.get(sym_u, ())
    return tuple(s for s in base if s in allow)


def is_z2_allowlisted(sym: str, side: str | None = None) -> bool:
    """True when `sym` (and optional `side`) belongs to the vetted curated allowlist."""
    sym_u = _clean_z2_symbol(sym)
    if not sym_u or sym_u not in Z2_CURATED_ALLOWLIST:
        return False
    if side is None:
        return True
    return str(side).lower().strip() in Z2_CURATED_ALLOWLIST[sym_u]


def _percentile_linear(sorted_vals: list[float], fraction: float) -> float:
    idx = (len(sorted_vals) - 1) * fraction
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)


def _compute_side_posmed_log1p_z(
    chronological_vals: list[float],
    cur: float,
    win: int = Z2_PRIMARY_WIN,
) -> float:
    """E0_POSMED_W288: positive-median scaled log1p(liq_usd / scale) rolling Z-score with 0.15 std floor."""
    if not math.isfinite(cur) or cur < 0.0:
        return 0.0
    hist = [float(v) for v in chronological_vals[-win:] if math.isfinite(v) and v >= 0.0]
    n = len(hist)
    if n < 5:
        return 0.0
    pos = sorted(v for v in hist if v > 0.0)
    scale = max(_percentile_linear(pos, 0.50), 1.0) if pos else 1.0
    y_cur = math.log1p(max(0.0, cur) / scale)
    y_hist = [math.log1p(v / scale) for v in hist]
    mu = sum(y_hist) / n
    var = sum((y - mu) ** 2 for y in y_hist) / n
    sd = max(math.sqrt(var), Z2_ZSCORE_SD_FLOOR)
    return (y_cur - mu) / sd


def _compute_local_atr14(candles: list[dict[str, Any]]) -> list[float]:
    n = len(candles)
    out = [0.0] * n
    if not n:
        return out
    tr = [0.0] * n
    for i, c in enumerate(candles):
        hi = float(c.get("h") or c.get("high") or 0.0)
        lo = float(c.get("l") or c.get("low") or 0.0)
        prev_c = float(candles[i - 1].get("c") or candles[i - 1].get("close") or 0.0) if i > 0 else float(c.get("c") or c.get("close") or 0.0)
        tr[i] = max(hi - lo, abs(hi - prev_c), abs(lo - prev_c))
    if n < 14:
        return tr
    seed = sum(tr[:14]) / 14.0
    out[13] = seed
    for i in range(14, n):
        out[i] = (out[i - 1] * 13.0 + tr[i]) / 14.0
    return out


def _ema_trend_series_89(trend_candles: list[dict[str, Any]], cutoff: int) -> list[dict[str, float]]:
    out: list[dict[str, float]] = []
    cnt = 0
    seed = 0.0
    ema = 0.0
    k = 2.0 / (Z2_TREND_EMA_PERIOD + 1.0)
    for c in trend_candles:
        ts = int(c.get("time") or c.get("ts") or 0)
        close_at = ts + Z2_TREND_BAR_SEC
        if close_at > cutoff:
            break
        cl = float(c.get("close") or c.get("c") or 0.0)
        if not math.isfinite(cl) or cl <= 0.0:
            continue
        cnt += 1
        if cnt <= Z2_TREND_EMA_PERIOD:
            seed += cl
        if cnt < Z2_TREND_EMA_PERIOD:
            continue
        ema = (seed / Z2_TREND_EMA_PERIOD) if cnt == Z2_TREND_EMA_PERIOD else (ema + (cl - ema) * k)
        out.append({"closeAt": float(close_at), "close": cl, "ema": ema})
    return out


def evaluate_bar_bracket_progression(
    *,
    side: str,
    entry_px: float,
    sl_px: float,
    tp_px: float,
    candles: list[dict[str, Any]],
    start_after_bar_ts: int,
    last_eval_cts: int = 0,
    initial_max_r: float = 0.0,
    initial_mae_r: float = 0.0,
    initial_sudo_hit: bool = False,
    initial_sudo_ts: int | None = None,
    sudo_tp_r: float = Z2_SUDO_TP_R,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Chronologically advance an active Z>2 trade across 30m OHLC bars with downtime catch-up."""
    now_i = int(time.time() if now_ts is None else now_ts)
    is_long = str(side).lower() == "long"
    d_sign = 1.0 if is_long else -1.0
    dist = max(abs(entry_px - sl_px), 1e-9)

    max_r = float(initial_max_r)
    mae_r = float(initial_mae_r)
    sudo_hit = bool(initial_sudo_hit) or (max_r >= sudo_tp_r)
    sudo_ts = initial_sudo_ts
    latest_closed_cts = int(last_eval_cts)
    last_px = entry_px

    for c in candles:
        bar_ts = int(c.get("time") or c.get("ts") or 0)
        if bar_ts <= start_after_bar_ts:
            continue
        bar_close_ts = bar_ts + Z2_SPIKE_BAR_SEC
        is_closed_bar = bar_close_ts <= now_i
        if is_closed_bar and bar_close_ts <= last_eval_cts:
            continue
        hi = float(c.get("high") or c.get("h") or 0.0)
        lo = float(c.get("low") or c.get("l") or 0.0)
        cl = float(c.get("close") or c.get("c") or 0.0)
        if hi <= 0.0 or lo <= 0.0 or cl <= 0.0:
            continue
        last_px = cl
        ev_ts = min(now_i, bar_close_ts)

        # Update MAE conservatively first
        adv_px = lo if is_long else hi
        adv_r = min(0.0, ((adv_px - entry_px) * d_sign) / dist)
        mae_r = min(mae_r, adv_r)

        # Conservative adverse-first tie-break: SL check precedes TP on the same candle
        hit_sl = (lo <= sl_px) if is_long else (hi >= sl_px)
        if hit_sl:
            return {
                "resolved": True,
                "status": "DRY_CLOSED",
                "exit_reason": "SUDO_TP_HIT" if sudo_hit else "SL_HIT",
                "exit_price": sl_px,
                "closed_ts": ev_ts,
                "realized_r": -1.0,
                "max_r": round(max_r, 4),
                "mae_r": round(min(mae_r, -1.0), 4),
                "sudo_tp_hit": sudo_hit,
                "sudo_tp_ts": sudo_ts,
                "last_tf_cts": max(latest_closed_cts, bar_close_ts if is_closed_bar else latest_closed_cts),
                "mark_price": sl_px,
            }

        fav_px = hi if is_long else lo
        fav_r = ((fav_px - entry_px) * d_sign) / dist
        if fav_r > max_r:
            max_r = fav_r
        if (not sudo_hit) and max_r >= sudo_tp_r:
            sudo_hit = True
            sudo_ts = ev_ts

        hit_tp = (hi >= tp_px) if is_long else (lo <= tp_px)
        if hit_tp:
            real_r = round(((tp_px - entry_px) * d_sign) / dist, 3)
            sudo_hit = True
            if sudo_ts is None:
                sudo_ts = ev_ts
            return {
                "resolved": True,
                "status": "DRY_CLOSED",
                "exit_reason": "FULL_TP_HIT",
                "exit_price": tp_px,
                "closed_ts": ev_ts,
                "realized_r": real_r,
                "max_r": round(max(max_r, real_r), 4),
                "mae_r": round(mae_r, 4),
                "sudo_tp_hit": True,
                "sudo_tp_ts": sudo_ts,
                "last_tf_cts": max(latest_closed_cts, bar_close_ts if is_closed_bar else latest_closed_cts),
                "mark_price": tp_px,
            }

        if is_closed_bar and bar_close_ts > latest_closed_cts:
            latest_closed_cts = bar_close_ts

    cur_r = ((last_px - entry_px) * d_sign) / dist
    return {
        "resolved": False,
        "status": "DRY_OPEN",
        "exit_reason": "",
        "max_r": round(max_r, 4),
        "mae_r": round(mae_r, 4),
        "sudo_tp_hit": sudo_hit,
        "sudo_tp_ts": sudo_ts,
        "last_tf_cts": latest_closed_cts,
        "mark_price": last_px,
        "cur_r": round(cur_r, 4),
    }


def reconcile_open_z2_trades(
    store: LiveTradeStore,
    now_ts: int | None = None,
    max_workers: int = 4,
) -> dict[str, int]:
    """Catch up all DRY_OPEN 30M_LIQ_Z2_F3_SH trades across shutdown downtime 30m bars."""
    now_i = int(time.time() if now_ts is None else now_ts)
    with store._lock:
        open_rows = [
            dict(r)
            for r in store._conn.execute(
                """
                SELECT * FROM trades
                WHERE mode='DRY' AND setup_type=? AND status='DRY_OPEN'
                ORDER BY sym, opened_ts ASC
                """,
                (Z2_SETUP_TYPE,),
            ).fetchall()
        ]
    if not open_rows:
        return {"checked": 0, "closed": 0, "sudo_latched": 0, "still_open": 0}

    by_sym: dict[str, list[dict[str, Any]]] = {}
    for row in open_rows:
        by_sym.setdefault(str(row["sym"]).upper(), []).append(row)

    def _fetch_sym_30m(sym: str, rows_s: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
        earliest = min(
            int(r.get("confirm_bar_at") or r.get("last_tf_cts") or r.get("opened_ts") or now_i)
            for r in rows_s
        )
        span_days = max(1.0, (now_i - earliest) / 86400.0 + 1.0)
        win = "3d" if span_days <= 2.5 else ("7d" if span_days <= 6.5 else ("14d" if span_days <= 13.5 else "30d"))
        try:
            kl, _oi, _meta = load_hybrid_klines_and_oi(sym, "30m", win, include_live_stats=False)
            return sym, kl
        except Exception:
            return sym, []

    candles_by_sym: dict[str, list[dict[str, Any]]] = {}
    items = list(by_sym.items())
    if len(items) == 1:
        s0, kl0 = _fetch_sym_30m(items[0][0], items[0][1])
        candles_by_sym[s0] = kl0
    else:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(items))) as pool:
            for sym_k, kl_v in pool.map(lambda kv: _fetch_sym_30m(kv[0], kv[1]), items):
                candles_by_sym[sym_k] = kl_v

    closed_cnt = 0
    sudo_cnt = 0
    still_open = 0
    close_logs: list[dict[str, Any]] = []

    with store._lock:
        for sym, rows_s in by_sym.items():
            candles = candles_by_sym.get(sym) or []
            if not candles:
                still_open += len(rows_s)
                continue
            for row in rows_s:
                tid = int(row["id"])
                entry_px = float(row["entry_price"])
                sl_px = float(row["orig_sl_price"] or row["sl_price"])
                tp_px = float(row["tp_price"])
                risk_usd = max(float(row["risk_usd"] or Z2_RISK_USD), 0.01)
                start_bar_ts = int(row.get("confirm_bar_at") or ((int(row.get("opened_bar_cts") or row["opened_ts"]) - Z2_SPIKE_BAR_SEC)))
                last_cts = int(row.get("last_tf_cts") or 0)
                prev_sudo = bool(int(row.get("sudo_tp_hit") or 0))
                res = evaluate_bar_bracket_progression(
                    side=str(row["side"]),
                    entry_px=entry_px,
                    sl_px=sl_px,
                    tp_px=tp_px,
                    candles=candles,
                    start_after_bar_ts=start_bar_ts,
                    last_eval_cts=last_cts,
                    initial_max_r=float(row.get("max_r") or 0.0),
                    initial_mae_r=float(row.get("mae_r") or 0.0),
                    initial_sudo_hit=prev_sudo,
                    initial_sudo_ts=row.get("sudo_tp_ts"),
                    sudo_tp_r=float(row.get("sudo_tp_r") or Z2_SUDO_TP_R),
                    now_ts=now_i,
                )
                if res["resolved"]:
                    real_r = float(res["realized_r"])
                    real_pnl = round(real_r * risk_usd, 2)
                    ex_reason = str(res["exit_reason"])
                    store._conn.execute(
                        """
                        UPDATE trades SET
                            status='DRY_CLOSED', closed_ts=?, exit_price=?, mark_price=?,
                            realized_pnl_usd=?, realized_r=?, unrealized_pnl_usd=0.0,
                            max_r=?, mae_r=?, sudo_tp_hit=?, sudo_tp_ts=?,
                            trail_phase=?, exit_reason=?, last_tf_cts=?
                        WHERE id=? AND status='DRY_OPEN'
                        """,
                        (
                            int(res["closed_ts"]),
                            float(res["exit_price"]),
                            float(res["mark_price"]),
                            real_pnl,
                            real_r,
                            float(res["max_r"]),
                            float(res["mae_r"]),
                            1 if res["sudo_tp_hit"] else 0,
                            res["sudo_tp_ts"],
                            ex_reason,
                            ex_reason,
                            int(res["last_tf_cts"]),
                            tid,
                        ),
                    )
                    closed_cnt += 1
                    close_logs.append({
                        "sym": sym,
                        "side": str(row["side"]).upper(),
                        "reason": ex_reason,
                        "exit_price": float(res["exit_price"]),
                        "pnl": real_pnl,
                        "r": real_r,
                        "max_r": float(res["max_r"]),
                        "ts": int(res["closed_ts"]),
                    })
                else:
                    still_open += 1
                    if not prev_sudo and res["sudo_tp_hit"]:
                        sudo_cnt += 1
                    flt_pnl = round(float(res["cur_r"]) * risk_usd, 2)
                    store._conn.execute(
                        """
                        UPDATE trades SET
                            mark_price=?, unrealized_pnl_usd=?, max_r=?, mae_r=?,
                            sudo_tp_hit=?, sudo_tp_ts=?, last_tf_cts=?
                        WHERE id=? AND status='DRY_OPEN'
                        """,
                        (
                            float(res["mark_price"]),
                            flt_pnl,
                            float(res["max_r"]),
                            float(res["mae_r"]),
                            1 if res["sudo_tp_hit"] else 0,
                            res["sudo_tp_ts"],
                            int(res["last_tf_cts"]),
                            tid,
                        ),
                    )
        store._conn.commit()

    for lg in close_logs:
        store.append_log(
            level="TRADE",
            mode="DRY",
            event_type="CLOSE",
            sym=lg["sym"],
            tf="30M",
            setup_type=Z2_SETUP_TYPE,
            message=f"DRY {lg['reason']} {lg['sym']} {lg['side']} @ {lg['exit_price']:.6g} PnL=${lg['pnl']:+.2f} ({lg['r']:+.2f}R · MFE {lg['max_r']:+.2f}R)",
            payload=lg,
            ts=lg["ts"],
        )

    return {
        "checked": len(open_rows),
        "closed": closed_cnt,
        "sudo_latched": sudo_cnt,
        "still_open": still_open,
    }


def scan_symbol_z2_signals(
    sym: str,
    now_ts: int | None = None,
    *,
    apply_allowlist: bool | None = None,
) -> list[dict[str, Any]]:
    """Scan closed 30m candles vs 4H EMA89 for confirmed 30m Liq Z>2 signals (Short < E89, Long > E89)."""
    sym_u = _clean_z2_symbol(sym)
    if not is_z2_eligible_symbol(sym_u):
        return []
    scan_sides: tuple[str, ...] = allowed_z2_sides(sym_u, apply_allowlist=apply_allowlist)
    if not scan_sides:
        return []
    now_i = int(time.time() if now_ts is None else now_ts)
    feed = build_spike_feed_payload(sym_u, tf="30m", window="14d")
    candles: list[dict[str, Any]] = feed.get("candles") or []
    trend_raw: list[dict[str, Any]] = feed.get("trendCandles") or []
    cutoff = min(int(feed.get("generatedAt") or now_i), now_i)
    if len(candles) < 60 or len(trend_raw) < Z2_TREND_EMA_PERIOD:
        return []

    trend = _ema_trend_series_89(trend_raw, cutoff)
    local_atr = _compute_local_atr14(candles)
    watches: dict[str, dict[str, Any]] = {}
    latest_z2: dict[str, dict[str, Any]] = {}
    signals: list[dict[str, Any]] = []
    open_indices: list[int] = []
    trend_idx = -1
    last_closed_at: int | None = None

    for idx in range(len(candles) - 1):
        bar = candles[idx]
        b_time = int(bar.get("time") or 0)
        confirm_at = b_time + Z2_SPIKE_BAR_SEC
        if confirm_at > cutoff:
            break
        if last_closed_at is not None and b_time != last_closed_at:
            watches.clear()
            latest_z2.clear()
            open_indices.clear()
        last_closed_at = confirm_at

        while trend_idx + 1 < len(trend) and trend[trend_idx + 1]["closeAt"] <= confirm_at:
            trend_idx += 1
        htf = trend[trend_idx] if trend_idx >= 0 else None
        has_fresh_trend = bool(htf and confirm_at - htf["closeAt"] <= 2 * Z2_TREND_BAR_SEC)
        b_close = float(bar.get("close") or 0.0)
        b_high = float(bar.get("high") or 0.0)
        b_low = float(bar.get("low") or 0.0)
        is_bear = bool(has_fresh_trend and htf["close"] < htf["ema"] and b_close < htf["ema"])
        is_bull = bool(has_fresh_trend and htf["close"] > htf["ema"] and b_close > htf["ema"])

        if open_indices:
            still_open: list[int] = []
            for o_idx in open_indices:
                act = signals[o_idx]
                is_long = act["side"] == "long"
                d_sign = 1.0 if is_long else -1.0
                dist = max(abs(act["confirmClose"] - act["sl"]), 1e-9)
                adv_px = b_low if is_long else b_high
                adv_r = min(0.0, ((adv_px - act["confirmClose"]) * d_sign) / dist)
                act["maeR"] = min(float(act["maeR"]), adv_r)
                hit_sl = (b_low <= act["sl"]) if is_long else (b_high >= act["sl"])
                if hit_sl:
                    act["tradeStatus"] = "SUDO_TP" if act["sudoTpHit"] else "SL"
                    act["exitAt"] = confirm_at
                    act["exitPrice"] = act["sl"]
                    act["realizedR"] = -1.0
                    continue
                fav_px = b_high if is_long else b_low
                fav_r = ((fav_px - act["confirmClose"]) * d_sign) / dist
                if fav_r > act["maxR"]:
                    act["maxR"] = fav_r
                if (not act["sudoTpHit"]) and act["maxR"] >= Z2_SUDO_TP_R:
                    act["sudoTpHit"] = True
                    act["sudoTpAt"] = confirm_at
                hit_tp = (b_high >= act["tp2r"]) if is_long else (b_low <= act["tp2r"])
                if hit_tp:
                    act["tradeStatus"] = "TP"
                    act["sudoTpHit"] = True
                    act["sudoTpAt"] = act["sudoTpAt"] or confirm_at
                    act["maxR"] = max(act["maxR"], Z2_TP_R)
                    act["exitAt"] = confirm_at
                    act["exitPrice"] = act["tp2r"]
                    act["realizedR"] = Z2_TP_R
                    continue
                still_open.append(o_idx)
            open_indices = still_open

        b_atr = float(bar.get("atr") or 0.0)
        if b_atr <= 0.0:
            b_atr = local_atr[idx] if local_atr[idx] > 0.0 else max(b_high - b_low, b_close * 0.002)

        cur_z2: dict[str, dict[str, Any]] = {}
        liq_src = str(bar.get("liqSource") or "")
        qvol = float(bar.get("qvol") or 0.0)
        if liq_src in _SPIKE_SOURCES and qvol > 0.0:
            earliest = b_time - Z2_PRIMARY_WIN * Z2_SPIKE_BAR_SEC
            r96_earliest = b_time - Z2_LOOKBACK * Z2_SPIKE_BAR_SEC
            all_hist = [
                p for p in candles[max(0, idx - Z2_PRIMARY_WIN):idx]
                if int(p.get("time") or 0) >= earliest
                and str(p.get("liqSource") or "") in _SPIKE_SOURCES
                and float(p.get("qvol") or 0.0) > 0.0
            ]
            same_hist = [p for p in all_hist if str(p.get("liqSource") or "") == liq_src]
            same_r96 = [p for p in same_hist if int(p.get("time") or 0) >= r96_earliest]
            if len(same_r96) >= 48:
                hist = same_hist
                recent96 = same_r96
            else:
                hist = all_hist
                recent96 = [p for p in all_hist if int(p.get("time") or 0) >= r96_earliest]

            if len(recent96) >= 48:
                turns = sorted(float(p.get("qvol") or 0.0) for p in recent96)
                min_ntl = 0.0025 * _percentile_linear(turns, 0.50)
                for s_side in scan_sides:
                    fld = "synthShortLiqUsd" if s_side == "short" else "synthLongLiqUsd"
                    r_vals = sorted(
                        float(p.get(fld) or 0.0)
                        for p in recent96
                        if float(p.get(fld) or 0.0) >= 0.0
                    )
                    if len(r_vals) >= 48 and sum(1 for v in r_vals if v > 0.0) >= 10:
                        liq_usd = float(bar.get(fld) or 0.0)
                        if liq_usd >= min_ntl:
                            raw_hist = [
                                float(p.get(fld) or 0.0)
                                for p in hist
                                if float(p.get(fld) or 0.0) >= 0.0
                            ]
                            z_val = _compute_side_posmed_log1p_z(raw_hist, liq_usd, Z2_PRIMARY_WIN)
                            if z_val > 2.0:
                                z_obj = {"ts": b_time, "high": b_high, "low": b_low, "z": z_val, "usd": liq_usd}
                                cur_z2[s_side] = z_obj
                                if (s_side == "short" and is_bear) or (s_side == "long" and is_bull):
                                    latest_z2[s_side] = z_obj

        fr_raw = bar.get("fr")
        fr_val: float | None = None
        if fr_raw is not None and not isinstance(fr_raw, bool):
            try:
                fr_f = float(fr_raw)
                if math.isfinite(fr_f):
                    fr_val = fr_f
            except (TypeError, ValueError):
                fr_val = None

        for s_side in scan_sides:
            is_short = s_side == "short"
            trend_ok = is_bear if is_short else is_bull
            w = watches.get(s_side)
            if w:
                bars_ago = (b_time - w["spikeAt"]) / Z2_SPIKE_BAR_SEC
                broke = (b_close < w["spikeLow"]) if is_short else (b_close > w["spikeHigh"])
                if bars_ago <= Z2_CONFIRMATION_BARS and broke and trend_ok:
                    watches.pop(s_side, None)
                    sl_ref = cur_z2.get(s_side) or latest_z2.get(s_side)
                    entry = b_close
                    if is_short:
                        sl_anchor = float(sl_ref["high"]) if sl_ref else float(w["spikeHigh"])
                        sl = sl_anchor + Z2_SL_ATR_MULT * b_atr
                    else:
                        sl_anchor = float(sl_ref["low"]) if sl_ref else float(w["spikeLow"])
                        sl = sl_anchor - Z2_SL_ATR_MULT * b_atr
                    risk = abs(sl - entry)
                    if risk > 0.0:
                        tp2r = (entry - Z2_TP_R * risk) if is_short else (entry + Z2_TP_R * risk)
                        signals.append({
                            "sym": sym_u,
                            "side": s_side,
                            "spikeAt": w["spikeAt"],
                            "confirmBarAt": b_time,
                            "confirmedAt": confirm_at,
                            "confirmClose": entry,
                            "sl": sl,
                            "tp2r": tp2r,
                            "atr": b_atr,
                            "zScore": w["zScore"],
                            "liquidationUsd": w["liquidationUsd"],
                            "fr": round(fr_val, 8) if fr_val is not None else None,
                            "frBps": round(fr_val * 10000.0, 3) if fr_val is not None else None,
                            "tradeStatus": "RUNNING",
                            "maxR": 0.0,
                            "maeR": 0.0,
                            "sudoTpHit": False,
                            "sudoTpAt": None,
                            "exitAt": None,
                            "exitPrice": None,
                            "realizedR": None,
                        })
                        open_indices.append(len(signals) - 1)
                    continue
                if not trend_ok or bars_ago >= Z2_CONFIRMATION_BARS:
                    watches.pop(s_side, None)

            if trend_ok and s_side in cur_z2:
                z2 = cur_z2[s_side]
                watches[s_side] = {
                    "spikeAt": z2["ts"], "spikeHigh": z2["high"], "spikeLow": z2["low"],
                    "zScore": round(float(z2["z"]), 2), "liquidationUsd": float(z2["usd"]),
                }

    # Evaluate already-confirmed open trades against forming bar candles[-1] (never opening new entries intrabar)
    if open_indices and candles:
        forming = candles[-1]
        f_ts = int(forming.get("time") or 0)
        if f_ts > 0 and f_ts <= cutoff:
            hi = float(forming.get("high") or 0.0)
            lo = float(forming.get("low") or 0.0)
            cl = float(forming.get("close") or 0.0)
            if hi > 0.0 and lo > 0.0 and cl > 0.0:
                for o_idx in open_indices:
                    act = signals[o_idx]
                    res_f = evaluate_bar_bracket_progression(
                        side=act["side"],
                        entry_px=act["confirmClose"],
                        sl_px=act["sl"],
                        tp_px=act["tp2r"],
                        candles=[forming],
                        start_after_bar_ts=int(act["confirmBarAt"]),
                        last_eval_cts=0,
                        initial_max_r=float(act["maxR"]),
                        initial_mae_r=float(act["maeR"]),
                        initial_sudo_hit=bool(act["sudoTpHit"]),
                        initial_sudo_ts=act["sudoTpAt"],
                        now_ts=cutoff,
                    )
                    act["maxR"] = res_f["max_r"]
                    act["maeR"] = res_f["mae_r"]
                    act["sudoTpHit"] = res_f["sudo_tp_hit"]
                    act["sudoTpAt"] = res_f["sudo_tp_ts"]
                    if res_f["resolved"]:
                        reason_f = str(res_f["exit_reason"])
                        act["tradeStatus"] = "TP" if reason_f == "FULL_TP_HIT" else ("SUDO_TP" if reason_f == "SUDO_TP_HIT" else "SL")
                        act["exitAt"] = res_f["closed_ts"]
                        act["exitPrice"] = res_f["exit_price"]
                        act["realizedR"] = res_f["realized_r"]

    return signals


class LiqZ2DryTracker:
    """Exclusive single-strategy background tracker for 30M_LIQ_Z2_SH."""

    def __init__(
        self,
        store: LiveTradeStore,
        symbols: list[str] | tuple[str, ...] | None = None,
        risk_usd: float = Z2_CLUSTER_CAP_USD,
    ) -> None:
        self.store = store
        default_syms = Z2_ALLOWLIST_SYMBOLS if Z2_ALLOWLIST_ENABLED else ALL_Z2_SYMBOLS
        self.symbols = list(symbols or default_syms)
        self.risk_usd = float(risk_usd)
        self._last_scan_bar: int = 0

    def catch_up_only(self, now_ts: int | None = None) -> dict[str, Any]:
        self.store.archive_legacy_non_z2_dry_trades(keep_setup=Z2_SETUP_TYPE, now_ts=now_ts)
        if Z2_ALLOWLIST_ENABLED:
            self.store.archive_disallowed_z2_trades(Z2_ALLOWLIST_PAIRS, keep_setup=Z2_SETUP_TYPE, now_ts=now_ts)
        return reconcile_open_z2_trades(self.store, now_ts=now_ts)

    def step_once(self, now_ts: int | None = None, force_scan: bool = False) -> dict[str, Any]:
        t0 = time.perf_counter()
        now_i = int(time.time() if now_ts is None else now_ts)
        self.store.archive_legacy_non_z2_dry_trades(keep_setup=Z2_SETUP_TYPE, now_ts=now_i)
        if Z2_ALLOWLIST_ENABLED:
            self.store.archive_disallowed_z2_trades(Z2_ALLOWLIST_PAIRS, keep_setup=Z2_SETUP_TYPE, now_ts=now_i)
        catchup = reconcile_open_z2_trades(self.store, now_ts=now_i)

        cur_bar = now_i // Z2_SPIKE_BAR_SEC
        scanned_syms = 0
        synced = {"inserted": 0, "updated": 0, "closed": 0, "capped": 0}
        if force_scan or cur_bar != self._last_scan_bar:
            all_sigs: list[dict[str, Any]] = []
            with ThreadPoolExecutor(max_workers=min(8, max(1, len(self.symbols)))) as pool:
                for res_list in pool.map(lambda s: _safe_scan_z2(s, now_i), self.symbols):
                    scanned_syms += 1
                    all_sigs.extend(res_list)
            if all_sigs:
                synced = self.store.sync_z2_trades(
                    all_sigs,
                    setup_type=Z2_SETUP_TYPE,
                    risk_usd=self.risk_usd,
                    sudo_tp_r=Z2_SUDO_TP_R,
                    cluster_max_trades=Z2_CLUSTER_MAX_TRADES,
                    allowed_pairs=Z2_ALLOWLIST_PAIRS if Z2_ALLOWLIST_ENABLED else None,
                    now_ts=now_i,
                )
            self._last_scan_bar = cur_bar

        pnl_sum = self.store.get_dry_pnl_summary()
        snap = {
            "updated_at": datetime.fromtimestamp(now_i, tz=timezone.utc).isoformat(),
            "mode": "DRY",
            "strategy_profile": (
                f"{Z2_SETUP_TYPE} (All {len(self.symbols)} Assets L+S · 4H E89 · "
                "30m Liq Z>2 Latest · 1.25 ATR / 3.0R)"
            ),
            "symbols_scanned": scanned_syms,
            "catchup": catchup,
            "synced": synced,
            "pnl_summary": pnl_sum,
            "scan_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }
        self.store.set_kv("latest_snapshot", snap)
        return snap


def _safe_scan_z2(sym: str, now_ts: int) -> list[dict[str, Any]]:
    try:
        return scan_symbol_z2_signals(sym, now_ts=now_ts)
    except Exception:
        return []

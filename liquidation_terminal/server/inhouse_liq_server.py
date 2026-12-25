#!/usr/bin/env python3
"""
inhouse_liq_server.py — Production Localhost In-House Liquidation Legend & Footprint Signal Analyzer
Serves the compiled Tailwind CSS v4 + TypeScript 5 UI on http://127.0.0.1:3057 backed by
inhouse_liq_engine.py + inhouse_fp_signals.py (100% Binance Exchange-Direct, zero CoinGlass API calls).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hmac
import json
import math
import os
import re
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

SERVER_DIR = Path(__file__).resolve().parent
PKG_ROOT = SERVER_DIR.parent
ROOT_DIR = PKG_ROOT.parent
UI_DIR = PKG_ROOT / "ui"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from liquidation_terminal.server import institutional_flows
from liquidation_terminal.contracts.freshness import FreshnessGuard  # noqa: E402
from liquidation_terminal.server.cache import TTLCache
from liquidation_terminal.server.feed_health import summarize_feed_health
from liquidation_terminal.server.inhouse_liq_engine import (  # noqa: E402
    MODEL_SPECS,
    TF_MINUTES,
    WINDOW_DAYS,
    build_chart_payload,
    build_ladders_payload,
    build_light_bos_candles,
    build_multi_tf_confluence,
    build_spike_feed_payload,
    fetch_binance_live_stats,
    fetch_live_deep_trades,
    fetch_live_dom_snapshot,
    fetch_live_gex_levels,
    fetch_live_icebergs,
    fetch_live_liq_tape,
    fetch_binance_klines,
)
import liquidation_terminal.server.inhouse_liq_engine as _liq_engine_mod  # noqa: E402
from liquidation_terminal.server.inhouse_fp_signals import build_footprint_bars, compute_signals_and_study, scan_bos_only  # noqa: E402
from liquidation_terminal.server.inhouse_whale_tracker import fetch_live_whale_orders  # noqa: E402
from liquidation_terminal.server.inhouse_whale_bookmap import build_whale_bookmap_payload  # noqa: E402
from liquidation_terminal.server.inhouse_entity_flow import build_entity_flow_payload  # noqa: E402
from liquidation_terminal.server.inhouse_quant_models import build_quant_telemetry  # noqa: E402
from liquidation_terminal.engine.liq_fp_live_engine import (  # noqa: E402
    CORE_UNIVERSE,
    DEFAULT_STATE_PATH,
    HARD_CAP_USD,
    LiqFpLiveEngine,
    build_expanded_universe,
    run_dry_replay_to_store,
)
from liquidation_terminal.engine.liq_z2_tracker import (  # noqa: E402
    ALL_Z2_SYMBOLS,
    Z2_ALLOWLIST_ENABLED,
    Z2_ALLOWLIST_PAIRS,
    Z2_SETUP_TYPE,
)
from liquidation_terminal.engine.live_trade_store import DEFAULT_DB_PATH, LiveTradeStore  # noqa: E402

_LIVE_STORE: LiveTradeStore | None = None
_STORE_LOCK = threading.Lock()
_DRY_ACTION_LOCK = threading.Lock()
_SPIKE_FEED_SEM = threading.Semaphore(8)
# Persisted across restarts so an already-open browser page keeps a valid token
# after the server process is replaced (rotation used to403 every bridge push
# until the operator manually reloaded the page).
_CSRF_TOKEN_PATH = PKG_ROOT / "data" / "session_csrf.token"


def _load_or_create_csrf_token(path: Path = _CSRF_TOKEN_PATH) -> str:
    try:
        if path.is_file():
            tok = path.read_text(encoding="utf-8").strip()
            if re.fullmatch(r"[A-Za-z0-9_\-]{16,}", tok):
                return tok
    except Exception:
        pass
    tok = secrets.token_urlsafe(24)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(tok, encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
    except Exception:
        pass  # Non-fatal: fall back to an ephemeral token for this process.
    return tok


_SESSION_CSRF_TOKEN: str = _load_or_create_csrf_token()


def get_csrf_token() -> str:
    return _SESSION_CSRF_TOKEN


def _origin_authority_matches(origin_hdr: str, authority: str) -> bool:
    """True when Origin is http(s)://authority, tolerating explicit default ports."""
    origin_hdr = (origin_hdr or "").strip().lower()
    authority = (authority or "").strip().lower()
    if not origin_hdr or not authority:
        return False
    if origin_hdr in (f"http://{authority}", f"https://{authority}"):
        return True
    try:
        o = urlparse(origin_hdr)
        a = urlparse(f"//{authority}")
        if o.scheme not in ("http", "https") or not o.hostname or not a.hostname:
            return False
        if o.hostname != a.hostname:
            return False
        oport = o.port or (443 if o.scheme == "https" else 80)
        aport = a.port or (443 if o.scheme == "https" else 80)
        return oport == aport
    except ValueError:
        return False


DEFAULT_BOS_RADAR_SYMS: Tuple[str, ...] = ("BTC", "ETH", "SOL", "DOGE", "XRP", "ADA", "APT", "AAVE", "LINK", "ENA")


def _get_htf_bos_context(
    rs: str,
    base_tf: str,
    base_bar_count: int = 0,
    fetch_external_h1: bool = True,
    fetch_external_h4: bool = True,
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[List[Dict[str, float]]]]:
    """Fetch lightweight cached companion H1 (for 1H EMA89/233 parity) and H4 (for macro confluence) without REST bursts."""
    h4_c: Optional[List[Dict[str, float]]] = None
    h1_c: Optional[List[Dict[str, Any]]] = None
    if fetch_external_h4:
        try:
            h4_res = CACHE.get_or_build(
                ("bos-h4", rs),
                ttl_s=900.0,
                builder=lambda s_sym=rs: fetch_binance_klines(s_sym, "4h", 1000),
            )
            h4_c = h4_res if isinstance(h4_res, list) else None
        except Exception:
            h4_c = None
    else:
        with CACHE._lock:
            hit = CACHE._data.get(("bos-h4", rs))
            if hit:
                h4_c = hit[1]
    need_h1_bars = (base_bar_count * TF_MINUTES.get(base_tf, 15)) < (260 * 60)
    if fetch_external_h1 and TF_MINUTES.get(base_tf, 15) <= 60 and need_h1_bars:
        try:
            h1_kl = CACHE.get_or_build(
                ("bos-h1", rs),
                ttl_s=300.0,
                builder=lambda s_sym=rs: [
                    {
                        "time": int(c["ts"]),
                        "open": float(c["o"]),
                        "high": float(c["h"]),
                        "low": float(c["l"]),
                        "close": float(c["c"]),
                        "qvol": float(c.get("qvol") or 0.0),
                        "bosQvol": float(c.get("qvol") or 0.0),
                        "takerBuyQvol": float(c.get("taker_buy_qvol") or 0.0),
                    }
                    for c in fetch_binance_klines(s_sym, "1h", 320)
                    if float(c.get("c") or 0.0) > 0.0
                ],
            )
            h1_c = h1_kl if isinstance(h1_kl, list) and h1_kl else None
        except Exception:
            h1_c = None
    elif need_h1_bars:
        with CACHE._lock:
            hit1 = CACHE._data.get(("bos-h1", rs))
            if hit1 and isinstance(hit1[1], list):
                h1_c = hit1[1]
    return h1_c, h4_c


def bos_signal_is_fresh(
    sg: Dict[str, Any],
    *,
    bar_minutes: int,
    max_age: int,
    now_ts: Optional[float] = None,
) -> Tuple[bool, Optional[str]]:
    """Wall-clock freshness gate for BOS-radar confirmed signals (HOTFIX, Q-906).

    The legacy gate `(total_b - 2 - i) <= max_age` is bar-index distance only and
    leaks historical artifacts on cold/post-restart caches (Nov-22 spike rows served
    on Dec-08). This adds the missing wall-clock check on `sg["ts"]` (bar open time,
    epoch seconds) while preserving the index gate. Fail-closed: a missing/invalid
    `ts` is never fresh.

    Returns (is_fresh, reason) where reason is None when fresh.
    """
    s_type = sg.get("t")
    if s_type not in ("lqb", "lqr", "krj", "ofb"):
        return False, "type_not_radar_eligible"
    if not sg.get("isClosed"):
        return False, "not_closed"
    bar_sec = max(60, int(bar_minutes) * 60)
    # Bar-open ts; the signal bar closes at ts + bar_sec. Tolerance 1.5x covers
    # clock skew between the feed source and the server.
    max_age_s = max_age * bar_sec * 1.5
    guard = FreshnessGuard()
    verdict = guard.check(sg.get("ts"), max_age_s=max_age_s, source="bos-radar/signal", now=now_ts)
    if not verdict.fresh:
        return False, f"stale_signal_ts:{verdict.reason}"
    return True, None


def bos_watch_is_fresh(
    w: Dict[str, Any],
    *,
    bar_minutes: int,
    now_ts: Optional[float] = None,
) -> Tuple[bool, Optional[str]]:
    """Wall-clock freshness gate for BOS-radar watch rows (HOTFIX, Q-906).

    Watch rows carry `spikeTs` (epoch seconds of the spike bar). Watches are
    structurally longer-lived than confirmed signals, so the TTL is generous
    (>= 4x the signal window, floor 6h) — but a 16-day-old Nov-22 watch served
    after a restart is still unambiguously stale. Fail-closed on missing ts.
    """
    bar_sec = max(60, int(bar_minutes) * 60)
    ttl_s = max(4 * 16 * bar_sec, 21600.0)
    ts_raw = w.get("spikeTs", w.get("ts"))
    guard = FreshnessGuard()
    verdict = guard.check(ts_raw, max_age_s=ttl_s, source="bos-radar/watch", now=now_ts)
    if not verdict.fresh:
        return False, f"stale_watch_ts:{verdict.reason}"
    return True, None


def _build_bos_radar(syms_list: List[str], tf: str, win: str, model: int, mode: str) -> Dict[str, Any]:
    """Scan core symbols in bounded parallel using warm signals cache or 7d Dual-TF kline+liq overlay (<4s cold)."""
    watches: List[Dict[str, Any]] = []
    confirmed: List[Dict[str, Any]] = []
    scanned = 0
    stale_filtered_total = 0
    sources: Dict[str, Optional[str]] = {}
    radar_win = "7d" if (TF_MINUTES.get(tf, 15) < 60 and win in ("12h", "24h", "1d", "3d")) else win

    def _scan_one(rs: str) -> Tuple[str, Optional[str], List[Dict[str, Any]], List[Dict[str, Any]], int]:
        try:
            sig_p = None
            with CACHE._lock:
                for w_try in (win, "7d"):
                    cached_sig = CACHE._data.get(("sigs", rs, tf, w_try, model, mode))
                    if cached_sig and (time.time() - cached_sig[0]) < 45.0:
                        sig_p = cached_sig[1]
                        break
            if sig_p is None:
                light = CACHE.get_or_build(
                    ("bos-light", rs, tf, radar_win),
                    ttl_s=30.0,
                    builder=lambda s_sym=rs, w_s=radar_win: build_light_bos_candles(s_sym, tf=tf, window=w_s),
                )
                candles_r = light.get("candles") or []
                if len(candles_r) < 52:
                    raise ValueError("Insufficient candle data for BOS radar")
                h1_c, h4_c = _get_htf_bos_context(
                    rs, tf, base_bar_count=len(candles_r), fetch_external_h1=True, fetch_external_h4=False,
                )
                sig_p = scan_bos_only(rs, candles_r, light["barMinutes"], h1_candles=h1_c, h4_candles=h4_c)
            if sig_p.get("ok") is not True or int(sig_p.get("totalBars") or 0) < 52:
                raise ValueError("Insufficient candle data for BOS radar")
            bar_minutes = int(sig_p.get("barMinutes") or TF_MINUTES.get(tf, 15))
            now_ts = time.time()
            n_stale = 0
            sym_w: List[Dict[str, Any]] = []
            for w in (sig_p.get("activeBosWatches") or []):
                ok_w, _reason_w = bos_watch_is_fresh(w, bar_minutes=bar_minutes, now_ts=now_ts)
                if ok_w:
                    sym_w.append({**w, "sym": rs, "tf": w.get("tf") or tf})
                else:
                    n_stale += 1
            sym_c: List[Dict[str, Any]] = []
            total_b = int(sig_p.get("totalBars") or 0)
            for sg in sig_p.get("signals") or []:
                s_type = sg.get("t")
                max_age = 16 if (s_type in ("krj", "ofb") and sg.get("signalTf") == "1h") else 8
                if s_type not in ("lqb", "lqr", "krj", "ofb") or not sg.get("isClosed"):
                    continue
                if (total_b - 2 - int(sg.get("i") or 0)) > max_age:
                    continue
                ok_s, _reason_s = bos_signal_is_fresh(sg, bar_minutes=bar_minutes, max_age=max_age, now_ts=now_ts)
                if not ok_s:
                    n_stale += 1
                    continue
                sym_c.append({**sg, "sym": rs, "tf": sg.get("signalTf") or tf})
            return rs, None, sym_w, sym_c, n_stale
        except Exception as exc:
            return rs, str(exc), [], [], 0

    if len(syms_list) <= 1:
        rows = [_scan_one(rs) for rs in syms_list]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(5, len(syms_list))) as pool:
            rows = list(pool.map(_scan_one, syms_list))

    for rs, err, sym_w, sym_c, n_stale in rows:
        sources[rs] = err
        stale_filtered_total += n_stale
        if err is None:
            scanned += 1
            watches.extend(sym_w)
            confirmed.extend(sym_c)

    watches.sort(key=lambda w: (0 if w.get("grade") == "A+" else (1 if w.get("grade") == "A" else 2), -float(w.get("liqUsd") or 0)))
    confirmed.sort(key=lambda s_it: (-int(s_it.get("ts") or 0), 0 if s_it.get("grade") == "A+" else 1))
    return {
        "ok": True,
        **summarize_feed_health(sources),
        "tf": tf,
        "window": win,
        "scanned": scanned,
        "staleFiltered": stale_filtered_total,
        "watches": watches[:20],
        "confirmed": confirmed[:20],
        "ts": int(time.time() * 1000),
    }


def _render_index_html() -> bytes:
    html = (UI_DIR / "index.html").read_text(encoding="utf-8")
    meta = f'<meta name="terminal-csrf" content="{_SESSION_CSRF_TOKEN}" />'
    if 'name="terminal-csrf"' not in html and "</head>" in html:
        html = html.replace("</head>", f"  {meta}\n</head>", 1)
    return html.encode("utf-8")


def set_live_store(store: LiveTradeStore | None) -> None:
    global _LIVE_STORE
    with _STORE_LOCK:
        _LIVE_STORE = store


def get_live_store() -> LiveTradeStore:
    global _LIVE_STORE
    with _STORE_LOCK:
        if _LIVE_STORE is None:
            _LIVE_STORE = LiveTradeStore(DEFAULT_DB_PATH)
        return _LIVE_STORE

_DELTA_RISK_INR_MIN = 50.0
_DELTA_RISK_INR_MAX = 60.0
_DELTA_LOCK = threading.Lock()
_DELTA_LAST_STATUS: dict[str, Any] = {
    "mode": "DRY",
    "ok": None,
    "halt": "",
    "wallet_equity_usd": None,
    "wallet_free_usd": None,
    "actions": 0,
    "skips": 0,
    "updated_utc": "",
}
_DELTA_BG_STARTED = False


def _delta_symbol_map_copy() -> dict[str, str]:
    try:
        from liquidation_terminal.engine.delta_z2_executor import DELTA_SYMBOL_MAP
        return dict(DELTA_SYMBOL_MAP)
    except Exception:
        return {}


def _is_delta_exec_enabled(store: Any) -> bool:
    try:
        v = store.get_kv("delta_execution_enabled", False)
        if isinstance(v, bool):
            return v
        return str(v).strip().strip('"').lower() in ("1", "true", "on", "yes")
    except Exception:
        return False


def _run_delta_cycle_once(live_mode: bool) -> dict[str, Any]:
    from datetime import datetime, timezone
    from liquidation_terminal.engine import delta_z2_executor as dz2
    d_mod = dz2.load_delta_pa_helpers()
    cfg = d_mod.load_env_config()
    if not cfg.get("DELTA_API_KEY") or not cfg.get("DELTA_API_SECRET"):
        return {"ok": False, "halt": "MISSING_DELTA_KEYS", "mode": "LIVE" if live_mode else "DRY"}
    client = d_mod.DeltaClient(cfg["DELTA_API_KEY"], cfg["DELTA_API_SECRET"])
    st_path = dz2.STATE_PATH if live_mode else dz2.DRY_STATE_PATH
    st = dz2.load_z2_state(st_path)
    # Guard against stale $3,000 sim peak on a real ~$24 INR wallet
    if float(st.get("peak_equity_usd") or 0.0) > 150.0:
        st["peak_equity_usd"] = 0.0
        st["day_start_equity_usd"] = 0.0
    inr_rate = float(dz2.INR_PER_USD)
    res = dz2.run_cycle(
        client, cfg, st,
        tf="30M",
        live_mode=live_mode,
        include_eth=True,
        order_mode="maker",
        sim_equity_usd=None,
        target_risk_usd=round(55.0 / inr_rate, 4),
        max_risk_usd=round(_DELTA_RISK_INR_MAX / inr_rate, 4),
        max_equity_pct=0.03,
        daily_halt_usd=round(250.0 / inr_rate, 4),
        dd_halt_usd=round(500.0 / inr_rate, 4),
        signal_provider=lambda s, tf_s: dz2._default_signal_provider(s, tf_s, sides=("short",), max_bos_delay=12),
        state_path=st_path,
    )
    out = {
        "mode": "LIVE" if live_mode else "DRY",
        "ok": bool(res.get("ok")),
        "halt": str(res.get("halt") or ""),
        "wallet_equity_usd": res.get("wallet_equity_usd"),
        "wallet_free_usd": res.get("wallet_free_usd"),
        "actions": len(res.get("actions") or []),
        "skips": len(res.get("skips") or []),
        "updated_utc": datetime.now(timezone.utc).isoformat(),
    }
    with _DELTA_LOCK:
        _DELTA_LAST_STATUS.clear()
        _DELTA_LAST_STATUS.update(out)
    return out


def _ensure_delta_bg_thread(store: Any) -> bool:
    global _DELTA_BG_STARTED
    if _DELTA_BG_STARTED:
        return False
    _DELTA_BG_STARTED = True
    def _loop():
        while True:
            if _is_delta_exec_enabled(store):
                try:
                    _run_delta_cycle_once(live_mode=True)
                except Exception as exc:
                    with _DELTA_LOCK:
                        _DELTA_LAST_STATUS["ok"] = False
                        _DELTA_LAST_STATUS["halt"] = f"ERR:{str(exc)[:80]}"
            time.sleep(60)
    threading.Thread(target=_loop, daemon=True, name="delta-z2-exec").start()
    return True


def maybe_resume_delta_exec(store: Any) -> bool:
    """Auto-resume Delta background loop on server boot when kv_state left Delta ON."""
    if not _is_delta_exec_enabled(store):
        return False
    started = _ensure_delta_bg_thread(store)
    if started:
        def _boot_kick():
            try:
                _run_delta_cycle_once(live_mode=True)
            except Exception as exc:
                with _DELTA_LOCK:
                    _DELTA_LAST_STATUS["ok"] = False
                    _DELTA_LAST_STATUS["halt"] = f"ERR:{str(exc)[:80]}"
        threading.Thread(target=_boot_kick, daemon=True, name="delta-z2-boot").start()
    return started


def _set_delta_exec_enabled(store: Any, enabled: bool, actor: str = "ui") -> None:
    if hasattr(store, "set_kv"):
        store.set_kv("delta_execution_enabled", bool(enabled))
    if enabled:
        _ensure_delta_bg_thread(store)
    # Run check asynchronously so the HTTP toggle returns immediately (<10ms) instead of hanging on "Delta..."
    def _kick():
        try:
            _run_delta_cycle_once(live_mode=bool(enabled))
        except Exception as exc:
            with _DELTA_LOCK:
                _DELTA_LAST_STATUS["ok"] = False
                _DELTA_LAST_STATUS["halt"] = f"ERR:{str(exc)[:80]}"
    threading.Thread(target=_kick, daemon=True, name="delta-z2-kick").start()


_LIVE_ENGINE_HTTP_CACHE_LOCK = threading.Lock()
_LIVE_ENGINE_HTTP_CACHE: Optional[Tuple[float, Dict[str, Any]]] = None


def invalidate_live_engine_cache() -> None:
    global _LIVE_ENGINE_HTTP_CACHE
    with _LIVE_ENGINE_HTTP_CACHE_LOCK:
        _LIVE_ENGINE_HTTP_CACHE = None


_UNAVAIL_CFD_CACHE: Dict[str, Any] = {"server": None, "ts": 0.0, "syms": []}


def _get_unavailable_broker_syms(mt5_st: Dict[str, Any]) -> List[str]:
    if not mt5_st.get("connected"):
        return []
    srv_name = str(mt5_st.get("server") or "")
    now_m = time.monotonic()
    if _UNAVAIL_CFD_CACHE["server"] == srv_name and (now_m - _UNAVAIL_CFD_CACHE["ts"]) < 60.0:
        return list(_UNAVAIL_CFD_CACHE["syms"])
    res: List[str] = []
    try:
        from liquidation_terminal.server.inhouse_liq_engine import (
            _INDEX_CFD_ONLY_BASES,
            _INDEX_YAHOO_TICKERS,
            _YAHOO_ONLY_ETFS,
            _fetch_mt5_non_binance_quote,
        )
        for cfd_b in sorted(_INDEX_CFD_ONLY_BASES):
            if cfd_b in _INDEX_YAHOO_TICKERS or cfd_b in _YAHOO_ONLY_ETFS:
                continue
            if cfd_b in ("UKO", "UKBRENT", "USWTI", "USDCNH", "GAUUSD"):
                continue
            if _fetch_mt5_non_binance_quote(cfd_b) is None:
                res.append(cfd_b)
    except Exception:
        return []
    _UNAVAIL_CFD_CACHE["server"] = srv_name
    _UNAVAIL_CFD_CACHE["ts"] = now_m
    _UNAVAIL_CFD_CACHE["syms"] = list(res)
    return res


def _active_dry_filter_syms(store: LiveTradeStore | None = None) -> frozenset[str] | None:
    """Return enabled canonical symbols when JSON narrative mode is active, minus dry_blocked_classes."""
    try:
        from liquidation_terminal.engine.macro_narrative import load_macro_narrative, narrative_enabled_symbols

        raw_blk = store.get_kv("dry_blocked_classes", None) if (store is not None and hasattr(store, "get_kv")) else None
        blocked = frozenset(str(c).upper().strip() for c in raw_blk) if isinstance(raw_blk, (list, tuple, set)) else frozenset()
        return narrative_enabled_symbols(load_macro_narrative(), blocked_classes=blocked)
    except Exception:
        return None


def build_live_engine_payload(store: LiveTradeStore | None = None) -> Dict[str, Any]:
    """Serve live/dry closed-candle P3 setups, SQLite persistent PnL, trades, toggle switch & logs."""
    st_store = store or get_live_store()
    active_dry_syms = _active_dry_filter_syms(st_store)
    db_snap = st_store.get_dashboard_snapshot(log_limit=80, trade_limit=150, active_dry_syms=active_dry_syms)
    state: Dict[str, Any] = dict(db_snap.get("latest_snapshot") or {})
    if not state:
        companion_state = st_store.db_path.with_suffix(".state.json")
        cand_path = companion_state if companion_state.exists() else (DEFAULT_STATE_PATH if DEFAULT_STATE_PATH.exists() else None)
        if cand_path is not None:
            try:
                state = json.loads(cand_path.read_text(encoding="utf-8"))
            except Exception:
                state = {}
    mi = state.get("model_info", {}) or {}
    exec_on = bool(db_snap.get("execution_enabled", False))
    mt5_st = state.get("mt5_status") or {}
    try:
        raw_eq = float(state.get("equity_usd") or 0.0)
    except (TypeError, ValueError):
        raw_eq = 0.0
    raw_eq = raw_eq if math.isfinite(raw_eq) and raw_eq > 0 else 0.0
    paper_eq = float(db_snap.get("paper_equity_usd") or state.get("paper_equity_usd") or 10000.0)
    try:
        sizing_eq = float(state.get("sizing_equity_usd") or (raw_eq if raw_eq > 0 else paper_eq))
    except (TypeError, ValueError):
        sizing_eq = raw_eq if raw_eq > 0 else paper_eq
    sizing_eq = sizing_eq if math.isfinite(sizing_eq) and sizing_eq > 0 else paper_eq
    scan_mode = str(state.get("mode") or "DRY")
    equity_verified = bool(
        mt5_st.get("connected")
        and mt5_st.get("account_match") is True
        and scan_mode != "SIMULATE_REPLAY"
    )
    verified_eq = raw_eq if equity_verified else 0.0
    exp_univ = build_expanded_universe()
    from liquidation_terminal.engine.macro_narrative import is_narrative_json_mode, load_macro_narrative

    narr_cfg = load_macro_narrative()
    narr_active = is_narrative_json_mode(narr_cfg)
    dry_profile = str(st_store.get_kv("dry_profile") or ("NARRATIVE_JSON_Z2_BOS" if narr_active else "DUAL_Z2_SQZ_V2")) if hasattr(st_store, "get_kv") else ("NARRATIVE_JSON_Z2_BOS" if narr_active else "DUAL_Z2_SQZ_V2")
    latest_kv = st_store.get_kv("latest_snapshot") if hasattr(st_store, "get_kv") else None
    z2_watches = list(latest_kv.get("watches") or []) if isinstance(latest_kv, dict) else []
    z2_snap = st_store.get_z2_state_snapshot(limit=2000, setup_type=Z2_SETUP_TYPE, active_syms=active_dry_syms) if hasattr(st_store, "get_z2_state_snapshot") else {"z2_trades": [], "z2_asset_stats": []}
    unavailable_broker_syms = _get_unavailable_broker_syms(mt5_st)
    phase_start_balance = None
    if equity_verified and "fundednext" in f"{mt5_st.get('company')} {mt5_st.get('server')}".lower():
        try:
            baseline = float(os.getenv("Z2_FUNDEDNEXT_PHASE_START_BALANCE_USD", ""))
            phase_start_balance = baseline if math.isfinite(baseline) and baseline > 0 else None
        except ValueError:
            pass
    asset_sl_report = None
    try:
        from liquidation_terminal.engine.per_asset_sl_audit import audit_all_assets
        from liquidation_terminal.engine.z2_live_executor import _symbol_asset_class
        if getattr(st_store, "_conn", None) is not None:
            with st_store._lock:
                asset_sl_report = audit_all_assets(st_store._conn, class_resolver=_symbol_asset_class)
    except Exception:
        asset_sl_report = None

    return {
        "ok": True,
        "v3_active": bool(mi.get("version") == "liq_fp_ensemble_v3"),
        "unavailable_broker_syms": unavailable_broker_syms,
        "shadow_symbols": ["XAUUSDT"],
        "execution_enabled": exec_on,
        "execution_toggled_ts": db_snap.get("execution_toggled_ts", 0),
        "delta_execution_enabled": _is_delta_exec_enabled(st_store),
        "delta_risk_inr_band": [50, 60],
        "delta_risk_usd_band": [0.59, 0.71],
        "delta_symbol_map": _delta_symbol_map_copy(),
        "delta_last_status": dict(_DELTA_LAST_STATUS),
        "breaker_state": db_snap.get("breaker_state", {}),
        "dd_limit_pct": state.get("dd_limit_pct"),
        "prop_firm": {"phase_start_balance_usd": phase_start_balance, "profit_target_usd": 200.0},
        "signal_telemetry": state.get("signal_telemetry") or [],
        "mode": "LIVE" if exec_on else "DRY",
        "last_scan_mode": scan_mode,
        "dry_profile": dry_profile,
        "strategy_profile": state.get(
            "strategy_profile",
            f"Z2_BOS_NARRATIVE (JSON Only · MIXED Blocked · PM288 Day-VWAP · Z2 2.25A / 5.0R · STEP3)"
            if narr_active
            else f"{Z2_SETUP_TYPE} (All {len(ALL_Z2_SYMBOLS)} Assets L+S · 4H E233 · PM288 Day-VWAP · Z2 2.25A + SQZ 1.75A / 5.0R · STEP3)",
        ),
        "narrative_config": narr_cfg if narr_active else None,
        "mt5_status": mt5_st,
        "updated_at": state.get("updated_at", ""),
        "equity_usd": verified_eq,
        "sizing_equity_usd": sizing_eq,
        "paper_equity_usd": paper_eq,
        "paper_net_equity_usd": db_snap.get("paper_net_equity_usd", paper_eq),
        "equity_verified": equity_verified,
        "book_risk_usd": state.get("book_risk_usd", 0.0),
        "dry_book_risk_usd": db_snap.get("dry_book_risk_usd", 0.0),
        "min_trade_risk_usd": float(state.get("min_trade_risk_usd") or 15.0),
        "per_trade_risk_usd": float(state.get("per_trade_risk_usd") or 20.0),
        "allow_min_lot_fallback": bool(state.get("allow_min_lot_fallback", True)),
        "min_lot_max_risk_usd": float(state.get("min_lot_max_risk_usd") or 45.0),
        "max_open_positions": int(state["max_open_positions"]) if state.get("max_open_positions") is not None else 4,
        "spread_gate": state.get("spread_gate") or {"enabled": True, "max_sl_ratio": 0.20},
        "sl_monitor": state.get("sl_monitor") or {},
        "max_book_risk_usd": (
            round(float(state["max_book_risk_usd"]), 2)
            if (equity_verified and state.get("max_book_risk_usd") is not None)
            else max(float(HARD_CAP_USD), round(paper_eq * 0.03, 2))
        ),
        "core_universe": CORE_UNIVERSE,
        "universe": exp_univ,
        "asset_tfs": state.get("asset_tfs", {}),
        "model_info": mi,
        "scan_summary": state.get("scan_summary") or {},
        "active_setups": state.get("active_setups", []),
        "closed_signals": state.get("closed_signals", []),
        "recent_actions": state.get("recent_actions", []),
        "trail_edits": state.get("trail_edits", []),
        "open_positions": state.get("open_positions", []),
        "mt5_open_floating_usd": round(
            float(
                (mt5_st.get("floating_profit") if mt5_st.get("floating_profit") is not None else (db_snap.get("pnl_summary") or {}).get("mt5_floating_pnl_usd"))
                or sum(float(p.get("pnl") or p.get("profit") or 0.0) for p in (state.get("open_positions") or []))
            ),
            2,
        ),
        "mt5_closed_pnl_usd": round(float((db_snap.get("pnl_summary") or {}).get("mt5_closed_pnl_usd") or mt5_st.get("closed_pnl") or 0.0), 2),
        "pending_orders": state.get("pending_orders", []),
        "trades": state.get("trades", []),
        "db_trades": db_snap.get("db_trades", []),
        "pnl_summary": db_snap.get("pnl_summary", {}),
        "strategy_breakdown": db_snap.get("strategy_breakdown", []),
        "z2_trades": z2_snap.get("z2_trades", []),
        "z2_watches": z2_watches,
        "z2_asset_stats": z2_snap.get("z2_asset_stats", []),
        "ledger_revision": int(z2_snap.get("ledger_revision") or 0),
        "log_counts": db_snap.get("log_counts", {}),
        "trading_logs": db_snap.get("trading_logs", []),
        "replay_stats": state.get("replay_stats", {}),
        "strategy_sleeves": {},
        "asset_sl_audit": {
            "updated_at": asset_sl_report.get("updated_at"),
            "summary": asset_sl_report.get("summary") or {},
            "assets": asset_sl_report.get("assets") or [],
        } if isinstance(asset_sl_report, dict) else None,
    }


_ORIG_BUILD_LIVE_ENGINE_PAYLOAD = build_live_engine_payload

SYM_RE = re.compile(r"^[A-Za-z0-9]{1,15}$")
START_TIME = time.time()


# --- Dry-PnL live tick (1s UI heartbeat) -------------------------------------
_DRY_MARK_CACHE: Dict[str, tuple[float, float]] = {}  # sym -> (ts, last_px)
_BULK_MARKS_BOX: Dict[str, Any] = {"ts": 0.0, "marks": {}}
_DRY_MARK_LOCK = threading.Lock()


def _fetch_bulk_market_marks() -> Dict[str, float]:
    """Batch-fetch live marks for crypto + Hyperliquid xyz TradFi markets in <= 3 HTTP requests."""
    now_t = time.time()
    with _DRY_MARK_LOCK:
        if now_t - float(_BULK_MARKS_BOX.get("ts") or 0.0) < 2.0 and _BULK_MARKS_BOX.get("marks"):
            return dict(_BULK_MARKS_BOX["marks"])

    out: Dict[str, float] = {}
    if not _liq_engine_mod.is_outbound_exchange_reachable():
        return out

    def _get_bn_all() -> Dict[str, float]:
        res_m: Dict[str, float] = {}
        try:
            rows = _liq_engine_mod._http_get_json(
                "https://fapi.binance.com/fapi/v1/ticker/price",
                ttl_s=1.5,
                timeout=2.0,
            )
            if isinstance(rows, list):
                for r in rows:
                    s = str(r.get("symbol") or "").upper()
                    px = float(r.get("price") or 0.0)
                    if px > 0 and s.endswith("USDT"):
                        base = s[:-4]
                        res_m[base] = px
                        res_m[s] = px
                        if base == "XAUT":
                            res_m["XAU"] = px
                        elif base == "XAG":
                            res_m["XAG"] = px
        except Exception:
            pass
        return res_m

    def _get_hl_mids(dex: str) -> Dict[str, float]:
        res_m: Dict[str, float] = {}
        try:
            from liquidation_terminal.server.inhouse_whale_tracker import _http_post_info
            payload = {"type": "allMids"} if not dex else {"type": "allMids", "dex": dex}
            j = _http_post_info(payload, timeout=2.0)
            if isinstance(j, dict):
                for k, v in j.items():
                    try:
                        fv = float(v)
                    except (TypeError, ValueError):
                        continue
                    if not (math.isfinite(fv) and fv > 0):
                        continue
                    ku = str(k).upper().replace("XYZ:", "")
                    if ku == "GOLD":
                        res_m.setdefault("XAU", fv)
                    elif ku == "SILVER":
                        res_m.setdefault("XAG", fv)
                    elif ku == "PLATINUM":
                        res_m.setdefault("XPT", fv)
                    elif ku == "PALLADIUM":
                        res_m.setdefault("XPD", fv)
                    elif ku == "BRENTOIL":
                        res_m.setdefault("UKO", fv)
                        res_m.setdefault("BZ", fv)
                    elif ku == "XYZ100":
                        res_m.setdefault("NDX100", fv)
                    elif ku.startswith("K") and ku in ("KPEPE", "KSHIB", "KBONK", "KFLOKI"):
                        res_m.setdefault("1000" + ku[1:], fv)
                    res_m.setdefault(ku, fv)
        except Exception:
            pass
        return res_m

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            f_bn = pool.submit(_get_bn_all)
            f_hl0 = pool.submit(_get_hl_mids, "")
            f_hl1 = pool.submit(_get_hl_mids, "xyz")
            for k, v in f_hl0.result().items():
                out[k] = v
            for k, v in f_hl1.result().items():
                out[k] = v
            for k, v in f_bn.result().items():
                out[k] = v
    except Exception:
        pass

    if out:
        now_f = time.time()
        with _DRY_MARK_LOCK:
            _BULK_MARKS_BOX["ts"] = now_f
            _BULK_MARKS_BOX["marks"] = dict(out)
            for sym_k, px_v in out.items():
                _DRY_MARK_CACHE[sym_k] = (now_f, px_v)
    return out


def _resolve_dry_marks(store: "LiveTradeStore") -> Dict[str, float]:
    """Best-effort live mark per symbol carrying open/pending DRY exposure plus bulk live tickers."""
    open_syms: Dict[str, float] = {}
    for tr in store.get_trades(limit=400):
        if str(tr.get("status")) not in ("DRY_OPEN", "DRY_PENDING"):
            continue
        try:
            open_syms[str(tr.get("sym") or "").upper()] = float(tr.get("mark_price") or tr.get("entry_price") or 0.0)
        except (TypeError, ValueError):
            open_syms[str(tr.get("sym") or "").upper()] = 0.0

    bulk = _fetch_bulk_market_marks()
    out: Dict[str, float] = dict(bulk)
    if not open_syms:
        return out

    now_i = time.time()
    pending: Dict[str, float] = {}
    with _DRY_MARK_LOCK:
        for sym, last_px in open_syms.items():
            if sym in out and out[sym] > 0:
                continue
            ts_px = _DRY_MARK_CACHE.get(sym)
            if ts_px and now_i - ts_px[0] < 2.5 and ts_px[1] > 0:
                out[sym] = ts_px[1]
            else:
                pending[sym] = last_px
    if not pending:
        return out

    def _fetch_sym(kv: tuple[str, float]) -> tuple[str, float]:
        sym, last_px = kv
        px = 0.0
        try:
            from liquidation_terminal.server.inhouse_fx_engine import (
                fetch_mt5_fx_snapshot,
                get_fx_spec,
                is_fx_symbol,
            )
            if is_fx_symbol(sym):
                snap = fetch_mt5_fx_snapshot(get_fx_spec(sym)["pair"])
                if snap:
                    bid = float(snap.get("bid") or 0.0)
                    ask = float(snap.get("ask") or 0.0)
                    mid = 0.5 * (bid + ask) if bid > 0 and ask > 0 else float(snap.get("mid") or 0.0)
                    if math.isfinite(mid) and mid > 0:
                        px = mid
        except Exception:
            px = 0.0
        if px <= 0:
            try:
                st = fetch_binance_live_stats(sym)
                cand = float(st.get("lastPrice") or st.get("markPrice") or 0.0)
                if math.isfinite(cand) and cand > 0:
                    px = cand
            except Exception:
                px = 0.0
        if px <= 0:
            try:
                from liquidation_terminal.server.inhouse_fx_engine import fetch_yahoo_series
                yr = fetch_yahoo_series(sym, interval="15m", rng="5d")
                if yr and float(yr[-1].get("c") or 0.0) > 0:
                    px = float(yr[-1]["c"])
            except Exception:
                px = 0.0
        if px <= 0:
            px = last_px if last_px > 0 else 0.0
        return sym, px

    workers = min(6, max(1, len(pending)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for sym, px in pool.map(_fetch_sym, list(pending.items())):
            if px > 0:
                out[sym] = px
                with _DRY_MARK_LOCK:
                    _DRY_MARK_CACHE[sym] = (time.time(), px)
    return out


CACHE = TTLCache(max_items=2048)


def _valid_authority(authority: str) -> bool:
    """Accept only loopback or Arena preview hosts, never userinfo/prefix matches."""
    try:
        parsed = urlparse(f"//{authority}")
        host = parsed.hostname or ""
        port = parsed.port  # Validate malformed/out-of-range ports too.
        return bool(
            authority and not parsed.username and not parsed.password
            and not parsed.path and not parsed.query and not parsed.fragment
            and (port is None or 1 <= port <= 65535)
            and (host in ("localhost", "127.0.0.1", "::1") or host.endswith(".e2b.app"))
        )
    except ValueError:
        return False


def _require_market_price(payload: Dict[str, Any], price_key: str) -> Dict[str, Any]:
    """A successful transport with no usable quote is not a healthy market feed."""
    price = float(payload.get(price_key) or 0.0)
    if not math.isfinite(price) or price <= 0:
        raise RuntimeError(f"Market feed unavailable: no valid {price_key}; check upstream connectivity")
    return payload


class LiqHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 75.0

    def _send_bytes(self, code: int, content_type: str, body: bytes) -> None:
        try:
            use_gzip = (
                len(body) >= 1024
                and "gzip" in str(getattr(self, "headers", {}).get("Accept-Encoding") or "").lower()
                and content_type.startswith(("application/json", "text/", "application/javascript", "image/svg+xml"))
            )
            if use_gzip:
                body = gzip.compress(body, compresslevel=4)
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            if code >= 400:
                self.close_connection = True
                self.send_header("Connection", "close")
            else:
                self.send_header("Keep-Alive", "timeout=65, max=200")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            return

    def _send_json(self, code: int, obj: Any) -> None:
        # Explicit source coverage is distinct from a legitimate zero-event feed or unsupported asset class.
        if code == 200 and isinstance(obj, dict) and obj.get("available") is False and obj.get("supported") is not False and "sourceHealth" in obj:
            code = 502
            obj = {**obj, "ok": False, "error": obj.get("reason") or "Market feed unavailable"}
        # Arena's *.e2b.app proxy intercepts HTTP 502 and replaces JSON bodies with an HTML error page.
        host_only = str(getattr(self, "headers", {}).get("Host") or "").lower().split(":", 1)[0].strip()
        if code == 502 and host_only.endswith(".e2b.app") and isinstance(obj, dict):
            code = 200
            obj = {**obj, "ok": False, "upstreamStatus": 502}
        try:
            body = json.dumps(obj, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except ValueError:
            def finite_json(value: Any) -> Any:
                if isinstance(value, float) and not math.isfinite(value):
                    return None
                if isinstance(value, dict):
                    return {k: finite_json(v) for k, v in value.items()}
                if isinstance(value, (list, tuple)):
                    return [finite_json(v) for v in value]
                return value

            body = json.dumps(finite_json(obj), separators=(",", ":"), allow_nan=False).encode("utf-8")
        self._send_bytes(code, "application/json; charset=utf-8", body)

    def do_GET(self) -> None:  # noqa: N802
        if not _valid_authority(str(self.headers.get("Host") or "")):
            self._send_json(403, {"ok": False, "error": "Disallowed Host header"})
            return
        parsed = urlparse(self.path)

        if parsed.path in ("/", "/index.html"):
            self._send_bytes(200, "text/html; charset=utf-8", _render_index_html())
            return

        if parsed.path in ("/favicon.ico", "/favicon.svg"):
            svg_icon = (
                b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                b'<rect width="32" height="32" rx="8" fill="#060913"/>'
                b'<rect x="1.5" y="1.5" width="29" height="29" rx="6.5" fill="none" stroke="#38bdf8" stroke-opacity="0.45"/>'
                b'<path d="M7 21L13 13L18 17L25 8" fill="none" stroke="#00e5a8" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round"/>'
                b'<circle cx="25" cy="8" r="2.6" fill="#22d3ee"/>'
                b'</svg>'
            )
            self._send_bytes(200, "image/svg+xml", svg_icon)
            return

        if parsed.path in ("/assets/app.css", "/assets/app.js", "/assets/liq_alert.mp3"):
            asset_map = {
                "/assets/app.css": (UI_DIR / "dist" / "app.css", "text/css; charset=utf-8"),
                "/assets/app.js": (UI_DIR / "dist" / "app.js", "application/javascript; charset=utf-8"),
                "/assets/liq_alert.mp3": (UI_DIR / "assets" / "liq_alert.mp3", "audio/mpeg"),
            }
            asset_path, ctype = asset_map[parsed.path]
            try:
                self._send_bytes(200, ctype, asset_path.read_bytes())
            except OSError:
                self._send_json(404, {"ok": False, "error": f"Static asset unavailable: {parsed.path}"})
            return

        if parsed.path == "/health":
            from liquidation_terminal.server.inhouse_whale_tracker import DEFAULT_LB_CACHE_PATH, KNOWN_WALLET_SEEDS
            whale_addrs = list(KNOWN_WALLET_SEEDS.keys())
            try:
                if DEFAULT_LB_CACHE_PATH.is_file():
                    lb_disk = json.loads(DEFAULT_LB_CACHE_PATH.read_text(encoding="utf-8"))
                    for w in (lb_disk.get("wallets") or [])[:14]:
                        addr_w = str(w.get("address") or "").strip().lower()
                        if addr_w and addr_w not in whale_addrs:
                            whale_addrs.append(addr_w)
            except Exception:
                pass
            try:
                from liquidation_terminal.server.client_bridge_cache import has_recent_bridge_activity
                bridge_recent = has_recent_bridge_activity()
            except Exception:
                bridge_recent = False
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "inhouse-liq-legend-pro",
                    "uptime_s": round(time.time() - START_TIME, 1),
                    "cache_entries": CACHE.count(),
                    "outbound_exchange_reachable": _liq_engine_mod.is_outbound_exchange_reachable(),
                    "bridge_recent": bridge_recent,
                    "whale_seed_addresses": whale_addrs[:12],
                },
            )
            return

        if parsed.path == "/api/liq/institutions":
            self._send_json(200, institutional_flows.registry())
            return

        if parsed.path == "/api/liq/institutional-flows":
            identifier = parse_qs(parsed.query).get("id", [""])[0]
            try:
                payload = institutional_flows.monitor(identifier)
                self._send_json(200 if payload.get("ok") else 502, payload)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        qs = parse_qs(parsed.query)
        try:
            if "min_usd" in qs:
                floor = float(qs["min_usd"][0])
                if not math.isfinite(floor) or not 0 <= floor <= 1e15:
                    raise ValueError("min_usd must be a finite non-negative value <= 1e15")
            for name, lower, upper in (("limit", 1, 300), ("levels", 1, 200)):
                if name in qs and not lower <= int(qs[name][0]) <= upper:
                    raise ValueError(f"{name} must be between {lower} and {upper}")
            for name in ("tick_mult", "imb_ratio"):
                if name in qs and not math.isfinite(float(qs[name][0])):
                    raise ValueError(f"{name} must be finite")
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return
        sym = qs.get("sym", qs.get("symbol", ["SOL"]))[0].upper().strip()
        if not SYM_RE.match(sym):
            self._send_json(400, {"ok": False, "error": f"Invalid symbol: {sym}"})
            return

        if parsed.path == "/api/liq/live":
            try:
                payload = CACHE.get_or_build(
                    ("live", sym),
                    ttl_s=0.8,
                    builder=lambda: _require_market_price({"ok": True, **fetch_binance_live_stats(sym)}, "lastPrice"),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/dry-tick":
            # High-frequency dry-PnL heartbeat: tick mark-to-market every open/pending
            # 30M_LIQ_Z2_F3_SH DRY trade so UI dry PnL and per-card outcomes move continuously.
            store = get_live_store()
            try:
                active_dry_syms = _active_dry_filter_syms(store)
                marks = _resolve_dry_marks(store)
                tick_trades = store.mark_dry_ticks(marks, evaluate_z2=not self.server.z2_backend_authoritative)
                z2_snap = store.get_z2_state_snapshot(limit=2000, setup_type=Z2_SETUP_TYPE, active_syms=active_dry_syms) if hasattr(store, "get_z2_state_snapshot") else {}
                latest_kv = store.get_kv("latest_snapshot", {}) or {} if hasattr(store, "get_kv") else {}
                self._send_json(200, {
                    "ok": True,
                    "ts": int(time.time()),
                    "marks": {k: round(v, 8) for k, v in marks.items()},
                    "trades": tick_trades,
                    "summary": store.get_dry_pnl_summary(active_syms=active_dry_syms),
                    "open_positions": list(latest_kv.get("open_positions") or []),
                    "pending_orders": list(latest_kv.get("pending_orders") or []),
                    "mt5_status": dict(latest_kv.get("mt5_status") or {}),
                    "z2_trades": z2_snap.get("z2_trades", []),
                    "z2_asset_stats": z2_snap.get("z2_asset_stats", []),
                    "ledger_revision": int(z2_snap.get("ledger_revision") or 0),
                })
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/narrative-config":
            from liquidation_terminal.engine.macro_narrative import load_macro_narrative

            self._send_json(200, load_macro_narrative())
            return

        if parsed.path == "/api/liq/spike-feed":
            from liquidation_terminal.engine.macro_narrative import get_asset_narrative
            from liquidation_terminal.server.inhouse_fx_engine import is_fx_symbol
            from liquidation_terminal.server.inhouse_liq_engine import load_hybrid_klines_and_oi

            fx_mode = is_fx_symbol(sym)
            narr_meta = get_asset_narrative(sym)
            narr_key = f"{narr_meta['narrativeOnly']}:{narr_meta['narrative']}:{int(narr_meta.get('enabled', True))}:{int(narr_meta['allowSqz'])}:{int(bool(narr_meta.get('markovBidir')))}"
            try:
                now_i = int(time.time())
                bar_30m = now_i // 1800
                bar_4h = now_i // 14400

                def _build_sf():
                    with _SPIKE_FEED_SEM:
                        trend: Optional[List[Dict[str, float]]] = None
                        trend_fallback = False
                        try:
                            def _build_4h_trend():
                                _liq_engine_mod.clear_last_kline_fetch_meta()
                                if fx_mode:
                                    kl4, _oi4, meta4 = load_hybrid_klines_and_oi(sym, "4h", "180d", include_live_stats=False)
                                    fb_4h = bool(meta4.get("klineFallback"))
                                else:
                                    kl4 = fetch_binance_klines(sym, "4h", 1000)
                                    meta4 = _liq_engine_mod.get_last_kline_fetch_meta()
                                    fb_4h = bool(meta4.get("fallback"))
                                rows4 = [
                                    {
                                        "time": int(c["ts"]),
                                        "open": float(c.get("o") or c["c"]),
                                        "high": float(c.get("h") or c["c"]),
                                        "low": float(c.get("l") or c["c"]),
                                        "close": float(c["c"]),
                                        "qvol": float(c.get("qvol") or 0.0),
                                    }
                                    for c in kl4
                                    if float(c.get("c") or 0.0) > 0.0
                                ]
                                return {"candles": rows4, "klineFallback": fb_4h}

                            trend_box = CACHE.get_or_build(
                                ("spike-feed-4h", sym, bar_4h),
                                ttl_s=300.0,
                                builder=_build_4h_trend,
                            )
                            if isinstance(trend_box, dict):
                                trend = trend_box.get("candles")
                                trend_fallback = bool(trend_box.get("klineFallback"))
                            elif isinstance(trend_box, list):
                                trend = trend_box
                        except Exception:
                            trend = None
                        payload_sf = build_spike_feed_payload(sym, trend_candles=trend, tf="30m", window="14d")
                        if trend_fallback:
                            payload_sf["klineFallback"] = True
                        return payload_sf

                payload = CACHE.get_or_build(
                    ("spike-feed-30m", sym, bar_30m, narr_key),
                    ttl_s=20.0 if time.time() % 1800 < 120 else 45.0,
                    builder=_build_sf,
                )
                self._send_json(200, payload)
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/chart":
            tf = qs.get("tf", ["15m"])[0].lower().strip()
            win = qs.get("window", ["7d"])[0].lower().strip()
            mode = qs.get("mode", ["coin"])[0].lower().strip()
            refresh = qs.get("refresh", ["0"])[0].lower().strip() in ("1", "true")
            try:
                model = int(qs.get("model", ["1"])[0])
            except ValueError:
                model = 0
            if tf not in TF_MINUTES or win not in WINDOW_DAYS or model not in MODEL_SPECS or mode not in ("coin", "pair"):
                self._send_json(400, {"ok": False, "error": "Invalid tf/window/model/mode parameter"})
                return
            ttl = 4.0 if win in ("12h", "24h", "1d", "3d", "5d", "7d", "14d", "30d") else 30.0
            try:
                payload = CACHE.get_or_build(
                    ("chart", sym, tf, win, model, mode),
                    ttl_s=ttl,
                    builder=lambda: build_chart_payload(sym, tf=tf, window=win, model_id=model, mode=mode),
                    force=refresh,
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/signals":
            tf = qs.get("tf", ["15m"])[0].lower().strip()
            win = qs.get("window", ["7d"])[0].lower().strip()
            mode = qs.get("mode", ["coin"])[0].lower().strip()
            refresh = qs.get("refresh", ["0"])[0].lower().strip() in ("1", "true")
            try:
                model = int(qs.get("model", ["1"])[0])
            except ValueError:
                model = 0
            if tf not in TF_MINUTES or win not in WINDOW_DAYS or model not in MODEL_SPECS or mode not in ("coin", "pair"):
                self._send_json(400, {"ok": False, "error": "Invalid tf/window/model/mode parameter"})
                return
            ttl = 20.0 if win in ("12h", "24h", "1d", "3d", "5d", "7d", "14d", "30d") else 60.0
            try:
                def _build_sigs():
                    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                        chart_fut = pool.submit(
                            CACHE.get_or_build,
                            ("chart", sym, tf, win, model, mode),
                            ttl_s=ttl,
                            builder=lambda: build_chart_payload(sym, tf=tf, window=win, model_id=model, mode=mode),
                            force=refresh,
                        )
                        htf_fut = (
                            pool.submit(
                                _get_htf_bos_context,
                                sym,
                                tf,
                                0,
                                True,
                                True,
                            )
                            if TF_MINUTES.get(tf, 15) <= 60
                            else None
                        )
                        chart_p = chart_fut.result()
                        if chart_p.get("stale"):
                            raise RuntimeError("Chart data is stale; signals refresh withheld")
                        base_candles = chart_p["candles"]
                        h1_c, h4_c = (
                            htf_fut.result()
                            if htf_fut is not None
                            else _get_htf_bos_context(
                                sym, tf, base_bar_count=len(base_candles), fetch_external_h1=True, fetch_external_h4=True,
                            )
                        )
                    sig_res = compute_signals_and_study(
                        sym,
                        base_candles,
                        chart_p["barMinutes"],
                        chart_p.get("walls"),
                        h1_candles=h1_c,
                        h4_candles=h4_c,
                    )
                    return sig_res

                payload = CACHE.get_or_build(("sigs", sym, tf, win, model, mode), ttl_s=ttl, builder=_build_sigs, force=refresh)
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path in ("/api/liq/fp", "/api/liq/footprint"):
            tf = qs.get("tf", ["15m"])[0].lower().strip()
            win = qs.get("window", ["7d"])[0].lower().strip()
            mode = qs.get("mode", ["coin"])[0].lower().strip()
            refresh = qs.get("refresh", ["0"])[0].lower().strip() in ("1", "true")
            try:
                model = int(qs.get("model", ["1"])[0])
                start_ts = int(qs["start"][0]) if "start" in qs else None
                end_ts = int(qs["end"][0]) if "end" in qs else None
                tick_mult = float(qs.get("tick_mult", ["1.0"])[0])
                imb_raw = qs.get("imb_ratio", qs.get("imb", ["3.0"]))[0]
                imb_ratio = float(imb_raw)
            except ValueError:
                model, start_ts, end_ts, tick_mult, imb_ratio = 0, None, None, 1.0, 3.0
            tick_mult = 1.0 if tick_mult <= 0 else max(0.25, min(25.0, tick_mult))
            imb_ratio = max(1.2, min(10.0, imb_ratio))
            if tf not in TF_MINUTES or win not in WINDOW_DAYS or model not in MODEL_SPECS or mode not in ("coin", "pair"):
                self._send_json(400, {"ok": False, "error": "Invalid tf/window/model/mode parameter"})
                return
            ttl = 4.0
            try:
                def _build_fp():
                    chart_p = None if refresh else CACHE.peek(("chart", sym, tf, win, model, mode), ttl_s=20.0)
                    stale_src: Dict[str, Any] = {}
                    if isinstance(chart_p, dict) and chart_p.get("candles"):
                        fp_candles = chart_p["candles"]
                        fp_bar_min = int(chart_p["barMinutes"])
                        if chart_p.get("stale"):
                            stale_src = chart_p
                    else:
                        kl_fp, _oi_fp, src_meta_fp = _liq_engine_mod.load_hybrid_klines_and_oi(
                            sym, tf, win, include_live_stats=False,
                        )
                        fp_bar_min = TF_MINUTES[tf]
                        fp_candles = [
                            {
                                "time": int(c["ts"]),
                                "open": float(c["o"]),
                                "high": float(c["h"]),
                                "low": float(c["l"]),
                                "close": float(c["c"]),
                                "qvol": float(c.get("qvol") or 0.0),
                                "volBase": float(c.get("vol_base") or c.get("vol") or 0.0),
                                "takerBuyQvol": float(c.get("taker_buy_qvol") or 0.0),
                            }
                            for c in kl_fp
                        ]
                        if src_meta_fp.get("stale"):
                            stale_src = src_meta_fp
                    fp_out = build_footprint_bars(
                        sym,
                        fp_candles,
                        fp_bar_min,
                        start_ts=start_ts,
                        end_ts=end_ts,
                        max_bars=180,
                        tick_mult=tick_mult,
                        imb_ratio=imb_ratio,
                    )
                    if stale_src.get("stale") and isinstance(fp_out, dict):
                        fp_out = {
                            **fp_out,
                            "stale": True,
                            "staleAgeSec": stale_src.get("staleAgeSec", 0.0),
                            "degraded": True,
                            "reason": stale_src.get("reason"),
                        }
                    return fp_out

                payload = CACHE.get_or_build(
                    ("fp", sym, tf, win, model, mode, start_ts, end_ts, round(tick_mult, 2), round(imb_ratio, 2)),
                    ttl_s=ttl,
                    builder=_build_fp,
                    force=refresh,
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/confluence":
            mode = qs.get("mode", ["coin"])[0].lower().strip()
            try:
                model = int(qs.get("model", ["1"])[0])
            except ValueError:
                model = 0
            if model not in MODEL_SPECS or mode not in ("coin", "pair"):
                self._send_json(400, {"ok": False, "error": "Invalid model/mode parameter"})
                return
            try:
                payload = CACHE.get_or_build(
                    ("conf", sym, model, mode),
                    ttl_s=60.0,
                    builder=lambda: build_multi_tf_confluence(sym, model_id=model, mode=mode),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path in ("/api/liq/live-engine", "/api/live/engine"):
            global _LIVE_ENGINE_HTTP_CACHE
            base_pay: Optional[Dict[str, Any]] = None
            if build_live_engine_payload is _ORIG_BUILD_LIVE_ENGINE_PAYLOAD:
                now_m = time.monotonic()
                with _LIVE_ENGINE_HTTP_CACHE_LOCK:
                    if _LIVE_ENGINE_HTTP_CACHE is not None and (now_m - _LIVE_ENGINE_HTTP_CACHE[0]) < 2.0:
                        base_pay = _LIVE_ENGINE_HTTP_CACHE[1]
                if base_pay is None:
                    base_pay = build_live_engine_payload()
                    with _LIVE_ENGINE_HTTP_CACHE_LOCK:
                        _LIVE_ENGINE_HTTP_CACHE = (time.monotonic(), base_pay)
            else:
                base_pay = build_live_engine_payload()
            self._send_json(200, {**base_pay, "execution_control_available": self.server.execution_control_enabled,
                                  "z2SignalWriter": "backend" if self.server.z2_backend_authoritative else "legacy"})
            return

        if parsed.path == "/api/liq/asset-sl-audit":
            try:
                from liquidation_terminal.engine.per_asset_sl_audit import audit_all_assets
                from liquidation_terminal.engine.z2_live_executor import _symbol_asset_class

                def _build_audit():
                    st = get_live_store()
                    with st._lock:
                        res = audit_all_assets(st._conn, class_resolver=_symbol_asset_class)
                    return {"ok": True, "updated_at": res.get("updated_at"), "summary": res.get("summary"), "assets": res.get("assets")}

                payload = CACHE.get_or_build(("asset-sl-audit",), ttl_s=30.0, builder=_build_audit)
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/tape":
            try:
                limit = int(qs.get("limit", ["120"])[0])
            except ValueError:
                limit = 120
            try:
                min_usd = float(qs.get("min_usd", ["0"])[0])
            except ValueError:
                min_usd = 0.0
            try:
                payload = CACHE.get_or_build(
                    ("tape", sym, limit, int(min_usd)),
                    ttl_s=1.5,
                    builder=lambda: fetch_live_liq_tape(sym=sym, limit=limit, min_usd=min_usd),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/icebergs":
            try:
                limit = int(qs.get("limit", ["100"])[0])
            except ValueError:
                limit = 100
            try:
                min_usd = float(qs.get("min_usd", ["5000"])[0])
            except ValueError:
                min_usd = 5000.0
            try:
                payload = CACHE.get_or_build(
                    ("icebergs", sym, limit, int(min_usd)),
                    ttl_s=1.5,
                    builder=lambda: fetch_live_icebergs(sym=sym, limit=limit, min_usd=min_usd),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/dom":
            try:
                levels = int(qs.get("levels", ["24"])[0])
            except ValueError:
                levels = 24
            try:
                payload = CACHE.get_or_build(
                    ("dom", sym, levels),
                    ttl_s=1.0,
                    builder=lambda: _require_market_price(fetch_live_dom_snapshot(sym=sym, levels=levels), "midPrice"),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/deep-trades":
            try:
                limit = int(qs.get("limit", ["100"])[0])
            except ValueError:
                limit = 100
            try:
                min_usd = float(qs.get("min_usd", ["15000"])[0])
            except ValueError:
                min_usd = 15000.0
            try:
                payload = CACHE.get_or_build(
                    ("deep-trades", sym, limit, int(min_usd)),
                    ttl_s=1.5,
                    builder=lambda: fetch_live_deep_trades(sym=sym, limit=limit, min_usd=min_usd),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/gex":
            try:
                payload = CACHE.get_or_build(
                    ("gex", sym),
                    ttl_s=25.0,
                    builder=lambda: fetch_live_gex_levels(sym=sym),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/sweep-timing":
            from liquidation_terminal.server.inhouse_sweep_hazard import fetch_live_sweep_timing

            tf = qs.get("tf", ["15m"])[0].lower().strip()
            win = qs.get("window", ["7d"])[0].lower().strip()
            mode = qs.get("mode", ["coin"])[0].lower().strip()
            try:
                model = int(qs.get("model", ["1"])[0])
            except ValueError:
                model = 1
            if tf not in TF_MINUTES:
                tf = "15m"
            if win not in WINDOW_DAYS:
                win = "7d"
            if model not in MODEL_SPECS:
                model = 1
            if mode not in ("coin", "pair"):
                mode = "coin"

            refresh = qs.get("refresh", ["0"])[0].lower().strip() in ("1", "true")
            try:
                def _build_st():
                    cp = None
                    try:
                        cp = CACHE.get_or_build(
                            ("chart", sym, tf, win, model, mode),
                            ttl_s=20.0 if win in ("12h", "24h", "1d", "3d", "5d", "7d", "14d", "30d") else 60.0,
                            builder=lambda: build_chart_payload(sym, tf=tf, window=win, model_id=model, mode=mode),
                            force=refresh,
                        )
                    except Exception:
                        cp = None
                    st_out = fetch_live_sweep_timing(sym=sym, chart_payload=cp)
                    if isinstance(cp, dict) and cp.get("stale") and isinstance(st_out, dict):
                        st_out = {
                            **st_out,
                            "stale": True,
                            "staleAgeSec": cp.get("staleAgeSec", 0.0),
                            "degraded": True,
                            "reason": cp.get("reason"),
                        }
                    return st_out

                payload = CACHE.get_or_build(
                    ("sweep-timing", sym, tf, win, model, mode),
                    ttl_s=20.0,
                    builder=_build_st,
                    force=refresh,
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/universe":
            from liquidation_terminal.server.inhouse_sweep_hazard import DEFAULT_RADAR_SYMS, RADAR_PACKS

            self._send_json(
                200,
                {
                    "ok": True,
                    "default_radar_syms": list(DEFAULT_RADAR_SYMS),
                    "packs": {k: list(v) for k, v in RADAR_PACKS.items()},
                },
            )
            return

        if parsed.path == "/api/liq/sweep-radar":
            from liquidation_terminal.server.inhouse_sweep_hazard import DEFAULT_RADAR_SYMS, RADAR_PACKS, fetch_multi_asset_sweep_radar

            pack = qs.get("pack", [""])[0].lower().strip()
            pack_syms = RADAR_PACKS.get(pack)
            raw_syms = qs.get("syms", [",".join(pack_syms or DEFAULT_RADAR_SYMS)])[0]
            syms_list = [x.strip().upper() for x in raw_syms.split(",") if x.strip() and SYM_RE.match(x.strip().upper())][:20]
            if not syms_list:
                syms_list = list(pack_syms or DEFAULT_RADAR_SYMS)
            mode = qs.get("mode", ["coin"])[0].lower().strip()
            if mode not in ("coin", "pair"):
                mode = "coin"
            try:
                model = int(qs.get("model", ["1"])[0])
            except ValueError:
                model = 1
            if model not in MODEL_SPECS:
                model = 1

            try:
                payload = CACHE.get_or_build(
                    ("sweep-radar", pack, tuple(syms_list), model, mode),
                    ttl_s=75.0,
                    builder=lambda: fetch_multi_asset_sweep_radar(syms=syms_list, model_id=model, mode=mode),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/bos-radar":
            raw_syms = qs.get("syms", [",".join(DEFAULT_BOS_RADAR_SYMS)])[0]
            syms_list = [x.strip().upper() for x in raw_syms.split(",") if x.strip() and SYM_RE.match(x.strip().upper())][:14]
            if not syms_list:
                syms_list = list(DEFAULT_BOS_RADAR_SYMS)
            tf = qs.get("tf", ["15m"])[0].lower().strip()
            win = qs.get("window", ["3d"])[0].lower().strip()
            mode = qs.get("mode", ["coin"])[0].lower().strip()
            if mode not in ("coin", "pair"):
                mode = "coin"
            try:
                model = int(qs.get("model", ["1"])[0])
            except ValueError:
                model = 1
            if tf not in TF_MINUTES or win not in WINDOW_DAYS or model not in MODEL_SPECS:
                self._send_json(400, {"ok": False, "error": "Invalid tf/window/model parameter"})
                return
            try:
                payload = CACHE.get_or_build(
                    ("bos-radar", tuple(syms_list), tf, win, model, mode),
                    ttl_s=75.0,
                    builder=lambda: _build_bos_radar(syms_list, tf, win, model, mode),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/whale-bookmap":
            tf = str(qs.get("tf", ["15m"])[0]).lower().strip()
            win = str(qs.get("window", ["3d"])[0]).lower().strip()
            try:
                min_usd = float(qs.get("min_usd", ["250000"])[0])
            except ValueError:
                min_usd = 250000.0
            mkt = str(qs.get("market", ["all"])[0]).lower().strip()
            exch = str(qs.get("exchange", ["all"])[0]).strip()
            try:
                band_pct = float(qs.get("band_pct", ["2.0"])[0])
            except ValueError:
                band_pct = 2.0
            try:
                payload = CACHE.get_or_build(
                    ("whale-bookmap", sym, tf, win, int(min_usd), mkt, exch, round(band_pct, 2)),
                    ttl_s=8.0,
                    builder=lambda: build_whale_bookmap_payload(
                        sym=sym,
                        tf=tf,
                        window=win,
                        min_usd=min_usd,
                        market=mkt,
                        exchange=exch,
                        band_pct=band_pct,
                    ),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/whales":
            scope = str(qs.get("scope", ["sym"])[0]).lower()
            if scope not in ("sym", "all"):
                scope = "sym"
            try:
                limit = int(qs.get("limit", ["120"])[0])
            except ValueError:
                limit = 120
            try:
                min_usd = float(qs.get("min_usd", ["25000"])[0])
            except ValueError:
                min_usd = 25000.0
            named_only = str(qs.get("named_only", ["0"])[0]).strip().lower() in ("1", "true", "yes")
            smart_only = str(qs.get("smart_only", ["0"])[0]).strip().lower() in ("1", "true", "yes")
            custom_raw = str(qs.get("custom", [""])[0])
            try:
                payload = CACHE.get_or_build(
                    ("whales", sym, scope, limit, int(min_usd), named_only, smart_only, custom_raw[:256]),
                    ttl_s=10.0,
                    builder=lambda: fetch_live_whale_orders(
                        sym=sym,
                        scope=scope,
                        min_usd=min_usd,
                        limit=limit,
                        named_only=named_only,
                        smart_only=smart_only,
                        custom_raw=custom_raw,
                    ),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/entity-flow":
            include_pos = str(qs.get("include_pos", ["1"])[0]).strip().lower() not in ("0", "false", "no")
            try:
                payload = CACHE.get_or_build(
                    ("entity-flow", sym, include_pos),
                    ttl_s=12.0,
                    builder=lambda: build_entity_flow_payload(sym=sym, include_hl_positions=include_pos),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/ladders":
            gran = str(qs.get("granularity", ["fine"])[0]).lower().strip()
            if gran not in ("fine", "medium", "coarse"):
                gran = "fine"
            tf = str(qs.get("tf", ["30m"])[0]).lower().strip()
            win = str(qs.get("window", ["24h"])[0]).lower().strip()
            try:
                model_id = int(qs.get("model", ["1"])[0])
            except ValueError:
                model_id = 1
            if model_id not in MODEL_SPECS:
                model_id = 1
            mode = str(qs.get("mode", ["coin"])[0]).lower().strip()
            if mode not in ("coin", "pair"):
                mode = "coin"
            try:
                payload = CACHE.get_or_build(
                    ("ladders", sym, gran, tf, win, model_id, mode),
                    ttl_s=10.0,
                    builder=lambda: build_ladders_payload(
                        sym=sym,
                        granularity=gran,
                        tf=tf,
                        window=win,
                        model_id=model_id,
                        mode=mode,
                        include_whales=True,
                    ),
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/quant":
            tf = qs.get("tf", ["15m"])[0].lower().strip()
            win = qs.get("window", ["7d"])[0].lower().strip()
            refresh = qs.get("refresh", ["0"])[0].lower().strip() in ("1", "true")
            if tf not in TF_MINUTES or win not in WINDOW_DAYS:
                self._send_json(400, {"ok": False, "error": "Invalid tf or window parameter"})
                return
            try:
                eng_state = build_live_engine_payload()
                mt5_st = eng_state.get("mt5_status") or {}
                eq_verified = bool(
                    eng_state.get("equity_verified")
                    or (mt5_st.get("connected") and mt5_st.get("account_match") is True and eng_state.get("last_scan_mode") != "SIMULATE_REPLAY")
                )
                eq = float(eng_state.get("equity_usd") or 0.0) if eq_verified else 0.0
                eq = eq if math.isfinite(eq) and eq > 0 else 0.0
                warm_chart = None if refresh else CACHE.peek(("chart", sym, tf, win, 1, "coin"), ttl_s=35.0)
                if warm_chart is None and not refresh:
                    try:
                        warm_chart = CACHE.get_or_build(
                            ("chart", sym, tf, win, 1, "coin"),
                            ttl_s=20.0,
                            builder=lambda: build_chart_payload(sym, tf=tf, window=win, model_id=1, mode="coin"),
                        )
                    except Exception:
                        warm_chart = None

                def _build_q():
                    try:
                        return build_quant_telemetry(
                            sym=sym, tf=tf, window=win, equity_usd=eq, preloaded_chart=warm_chart,
                        )
                    except TypeError:
                        return build_quant_telemetry(sym=sym, tf=tf, window=win, equity_usd=eq)

                payload = CACHE.get_or_build(
                    ("quant", sym, tf, win, eq),
                    ttl_s=12.0,
                    builder=_build_q,
                    force=refresh,
                )
                self._send_json(200, payload)
            except Exception as exc:
                self._send_json(502, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/strategy-sleeves":
            self._send_json(200, {
                "ok": True,
                "disabled": True,
                "sym": sym,
                "sleeveCount": 0,
                "confirmedSignals": [],
                "armedWatches": [],
                "symbolCriteriaMatrix": [],
            })
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def _read_protected_post_json(self, max_bytes: int = 4096) -> Dict[str, Any] | None:
        host_hdr = str(self.headers.get("Host") or "").lower().strip()
        if not _valid_authority(host_hdr):
            self._send_json(403, {"ok": False, "error": "Disallowed Host header"})
            return None
        origin_hdr = str(self.headers.get("Origin") or "").strip().lower()
        # Compare complete authorities, including the port, not hostname prefixes.
        # The Arena preview proxy forwards Host: 127.0.0.1:3057 while the browser's
        # Origin (and X-Forwarded-Host) stay on the *.e2b.app target, so the Origin
        # must also be allowed to match X-Forwarded-Host — otherwise every
        # browser-side client-bridge POST is rejected as cross-origin and the
        # whole terminal degrades to "Market feed unavailable".
        if origin_hdr:
            allowed = _origin_authority_matches(origin_hdr, host_hdr)
            if not allowed:
                xfh = str(self.headers.get("X-Forwarded-Host") or "").lower().strip()
                if xfh and _valid_authority(xfh):
                    allowed = _origin_authority_matches(origin_hdr, xfh)
            if not allowed:
                self._send_json(403, {"ok": False, "error": "Disallowed cross-origin request"})
                return None
        ctype = str(self.headers.get("Content-Type") or "").lower()
        if ctype.split(";", 1)[0].strip() != "application/json":
            self._send_json(415, {"ok": False, "error": "Content-Type must be application/json"})
            return None
        tok_hdr = str(self.headers.get("X-Terminal-Token") or "").strip()
        if not tok_hdr or not hmac.compare_digest(tok_hdr, _SESSION_CSRF_TOKEN):
            self._send_json(403, {"ok": False, "error": "Invalid or missing X-Terminal-Token"})
            return None
        if self.headers.get("Transfer-Encoding"):
            self._send_json(400, {"ok": False, "error": "Transfer-Encoding is not supported"})
            return None
        try:
            clen = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
            return None
        if clen <= 0:
            self._send_json(400, {"ok": False, "error": "A JSON body is required"})
            return None
        if clen > max_bytes:
            self._send_json(413, {"ok": False, "error": f"Request body exceeds {max_bytes} bytes"})
            return None
        try:
            req = json.loads(self.rfile.read(clen).decode("utf-8"))
        except Exception as exc:
            self._send_json(400, {"ok": False, "error": f"Invalid JSON body: {exc}"})
            return None
        if not isinstance(req, dict):
            self._send_json(400, {"ok": False, "error": "JSON body must be an object"})
            return None
        return req

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/liq/narrative-toggle":
            req = self._read_protected_post_json(max_bytes=2048)
            if req is None:
                return
            try:
                from liquidation_terminal.engine.macro_narrative import (
                    clean_narrative_symbol,
                    set_asset_enabled,
                )

                raw_sym = str(req.get("sym") or "").strip().upper()
                sk = clean_narrative_symbol(raw_sym)
                if not sk or not SYM_RE.match(sk):
                    self._send_json(400, {"ok": False, "error": "Invalid symbol"})
                    return
                if type(req.get("enabled")) is not bool:
                    self._send_json(400, {"ok": False, "error": "'enabled' must be a JSON boolean"})
                    return
                updated_cfg = set_asset_enabled(sk, req["enabled"])
                st = get_live_store()
                active_dry_syms = _active_dry_filter_syms(st)
                if hasattr(st, "update_kv_dict") and hasattr(st, "get_dry_pnl_summary"):
                    st.update_kv_dict("latest_snapshot", {
                        "pnl_summary": st.get_dry_pnl_summary(active_syms=active_dry_syms),
                    })
                invalidate_live_engine_cache()
                self._send_json(200, {
                    "ok": True,
                    "sym": sk,
                    "enabled": bool(req["enabled"]),
                    "config": updated_cfg,
                })
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/delta-engine/toggle":
            if not self.server.execution_control_enabled:
                self._send_json(403, {"ok": False, "error": "Execution controls are disabled in UI-only mode"})
                return
            req = self._read_protected_post_json(max_bytes=4096)
            if req is None:
                return
            try:
                if type(req.get("enabled")) is not bool:
                    self._send_json(400, {"ok": False, "error": "'enabled' must be a JSON boolean"})
                    return
                _set_delta_exec_enabled(get_live_store(), bool(req["enabled"]), actor=str(req.get("actor", "ui"))[:40])
                invalidate_live_engine_cache()
                self._send_json(200, {"ok": True, **build_live_engine_payload(), "execution_control_available": bool(self.server.execution_control_enabled)})
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/live-engine/toggle":
            if not self.server.execution_control_enabled:
                self._send_json(403, {"ok": False, "error": "Execution controls are disabled in UI-only mode"})
                return
            req = self._read_protected_post_json(max_bytes=4096)
            if req is None:
                return
            try:
                if type(req.get("enabled")) is not bool:
                    self._send_json(400, {"ok": False, "error": "'enabled' must be a JSON boolean"})
                    return
                res = get_live_store().set_execution_enabled(
                    req["enabled"],
                    actor=str(req.get("actor", "ui"))[:40],
                )
                invalidate_live_engine_cache()
                self._send_json(200, {**res, **build_live_engine_payload(), "execution_control_available": bool(self.server.execution_control_enabled)})
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/live-engine/dry-action":
            req = self._read_protected_post_json(max_bytes=8192)
            if req is None:
                return
            action = str(req.get("action") or "").strip().lower()
            actor = str(req.get("actor") or "ui")[:40]
            store = get_live_store()
            pure_allow = {"WT_LIQ_TREND_CONT", "WT_LIQ_1H_CONT", "EMA_SHELF_LIQ_BOUNCE"}

            try:
                if action == "scan":
                    prof = str(req.get("profile") or (store.get_kv("dry_profile") if hasattr(store, "get_kv") else "") or "P3_PURE").strip().upper()
                    if prof not in ("P3_PURE", "ALL_V3"):
                        self._send_json(400, {"ok": False, "error": "profile must be P3_PURE or ALL_V3"})
                        return
                    if hasattr(store, "set_kv"):
                        store.set_kv("dry_profile", prof)
                    allow = pure_allow if prof == "P3_PURE" else None
                    with _DRY_ACTION_LOCK:
                        eng = LiqFpLiveEngine(
                            state_path=DEFAULT_STATE_PATH,
                            live=False,
                            universe=build_expanded_universe(),
                            store=store,
                            setup_allowlist=allow,
                            runner_mode=True,
                            live_shelf_fetch=False,
                        )
                        eng.step_once(dry=True, force_log=True)
                    invalidate_live_engine_cache()
                    payload = build_live_engine_payload(store)
                    payload["execution_control_available"] = bool(self.server.execution_control_enabled)
                    self._send_json(200, payload)
                    return

                if action == "replay_sim":
                    prof = str(req.get("profile") or "ALL_V3").strip().upper()
                    if prof not in ("P3_PURE", "ALL_V3"):
                        self._send_json(400, {"ok": False, "error": "profile must be P3_PURE or ALL_V3"})
                        return
                    days = int(req.get("days") or 14)
                    if not (3 <= days <= 60):
                        self._send_json(400, {"ok": False, "error": "days must be between 3 and 60"})
                        return
                    clear_first = bool(req.get("clear_first", False))
                    if hasattr(store, "set_kv"):
                        store.set_kv("dry_profile", prof)
                    allow = pure_allow if prof == "P3_PURE" else None
                    with _DRY_ACTION_LOCK:
                        rep = run_dry_replay_to_store(
                            store,
                            state_path=DEFAULT_STATE_PATH,
                            days=days,
                            allowlist=allow,
                            clear_first=clear_first,
                        )
                    invalidate_live_engine_cache()
                    payload = build_live_engine_payload(store)
                    payload["execution_control_available"] = bool(self.server.execution_control_enabled)
                    payload["replay_result"] = rep
                    self._send_json(200, payload)
                    return

                if action == "set_paper_equity":
                    eq_val = float(req.get("paper_equity_usd") or 0.0)
                    res_eq = store.set_paper_equity_usd(eq_val, actor=actor)
                    invalidate_live_engine_cache()
                    payload = build_live_engine_payload(store)
                    payload["execution_control_available"] = bool(self.server.execution_control_enabled)
                    self._send_json(200, {**res_eq, **payload})
                    return

                if action == "close_trade":
                    tid = int(req.get("trade_id") or 0)
                    if tid <= 0:
                        self._send_json(400, {"ok": False, "error": "trade_id must be a positive integer"})
                        return
                    ex_px_raw = req.get("exit_price")
                    ex_px = float(ex_px_raw) if ex_px_raw is not None else None
                    res_cl = store.manual_close_dry_trade(tid, exit_price=ex_px, actor=actor)
                    invalidate_live_engine_cache()
                    payload = build_live_engine_payload(store)
                    payload["execution_control_available"] = bool(self.server.execution_control_enabled)
                    self._send_json(200, {**res_cl, **payload})
                    return

                if action == "clear_dry_trades":
                    res_clr = store.clear_dry_ledger(actor=actor)
                    invalidate_live_engine_cache()
                    payload = build_live_engine_payload(store)
                    payload["execution_control_available"] = bool(self.server.execution_control_enabled)
                    self._send_json(200, {**res_clr, **payload})
                    return

                if action == "stage_paper":
                    raw_sym = str(req.get("sym") or "").strip().upper()
                    if not raw_sym or not SYM_RE.match(raw_sym):
                        self._send_json(400, {"ok": False, "error": "Invalid symbol"})
                        return
                    exp_u = build_expanded_universe()
                    bsym = raw_sym if raw_sym in exp_u else (f"{raw_sym}USDT" if f"{raw_sym}USDT" in exp_u else raw_sym)
                    mt5_sym = str((exp_u.get(bsym) or {}).get("mt5") or bsym)
                    tf_s = str(req.get("tf") or "1H").strip().upper()
                    side_s = str(req.get("side") or "").strip().lower()
                    if side_s in ("buy", "bull"):
                        side_s = "long"
                    elif side_s in ("sell", "bear"):
                        side_s = "short"
                    if side_s not in ("long", "short"):
                        self._send_json(400, {"ok": False, "error": "side must be long/short or buy/sell"})
                        return
                    entry_v = float(req.get("entry") or 0.0)
                    sl_v = float(req.get("sl") or 0.0)
                    tp_v = float(req.get("tp") or 0.0)
                    if not (math.isfinite(entry_v) and math.isfinite(sl_v) and math.isfinite(tp_v) and entry_v > 0 and sl_v > 0 and tp_v > 0):
                        self._send_json(400, {"ok": False, "error": "entry, sl, and tp must be positive numbers"})
                        return
                    if side_s == "long" and not (sl_v < entry_v < tp_v):
                        self._send_json(400, {"ok": False, "error": "Long bracket requires sl < entry < tp"})
                        return
                    if side_s == "short" and not (tp_v < entry_v < sl_v):
                        self._send_json(400, {"ok": False, "error": "Short bracket requires tp < entry < sl"})
                        return
                    styp_s = str(req.get("setup_type") or "MANUAL_PAPER").strip()[:48]
                    ord_s = str(req.get("order_type") or "MARKET").strip().upper()
                    if ord_s not in ("MARKET", "LIMIT"):
                        ord_s = "MARKET"
                    paper_eq = store.get_paper_equity_usd(10000.0) if hasattr(store, "get_paper_equity_usd") else 10000.0
                    risk_req = float(req.get("risk_usd") or max(10.0, round(paper_eq * 0.005, 2)))
                    risk_v = round(max(1.0, min(risk_req, float(HARD_CAP_USD) * 2.0)), 2)
                    rr_est = round(abs(tp_v - entry_v) / max(abs(entry_v - sl_v), 1e-9), 2)
                    now_i = int(time.time())
                    t_key = f"DRY_MANUAL:{bsym}:{tf_s}:{styp_s}:{now_i}"
                    tid_new = store.record_trade_entry(
                        trade_key=t_key,
                        mode="DRY",
                        sym=bsym,
                        mt5_symbol=mt5_sym,
                        tf=tf_s,
                        setup_type=styp_s,
                        side=side_s,
                        lots=0.01,
                        entry_price=entry_v,
                        sl_price=sl_v,
                        tp_price=tp_v,
                        risk_usd=risk_v,
                        expected_r=rr_est,
                        opened_ts=now_i,
                        order_type=ord_s,
                        trail_rule=str(req.get("trail_rule") or "CHANDELIER_35")[:32],
                        notes=f"PAPER_STAGED_BY_{actor.upper()}",
                        closed_atr=abs(entry_v - sl_v) * 0.35,
                        opened_bar_cts=now_i,
                    )
                    store.append_log(
                        "TRADE",
                        "DRY",
                        "DRY_STAGE",
                        f"PAPER STAGED #{tid_new} {bsym} {tf_s} {side_s.upper()} {styp_s} ({ord_s}) @ {entry_v:.6g} SL={sl_v:.6g} TP={tp_v:.6g} (R:R {rr_est:.2f} · risk=${risk_v:.2f})",
                        sym=bsym,
                        tf=tf_s,
                        setup_type=styp_s,
                        payload={"id": tid_new, "entry": entry_v, "sl": sl_v, "tp": tp_v, "risk_usd": risk_v, "rr": rr_est, "actor": actor},
                        ts=now_i,
                    )
                    invalidate_live_engine_cache()
                    payload = build_live_engine_payload(store)
                    payload["execution_control_available"] = bool(self.server.execution_control_enabled)
                    payload["staged_trade_id"] = tid_new
                    self._send_json(200, payload)
                    return

                self._send_json(400, {"ok": False, "error": f"Unsupported dry action: {action}"})
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/z2-sync":
            req = self._read_protected_post_json(max_bytes=1_500_000)
            if req is None:
                return
            store = get_live_store()
            try:
                sigs = req.get("signals")
                if not isinstance(sigs, list):
                    self._send_json(400, {"ok": False, "error": "'signals' must be a JSON array"})
                    return
                active_dry_syms = _active_dry_filter_syms(store)
                if self.server.z2_backend_authoritative:
                    snapshot = store.get_z2_state_snapshot(limit=2000, setup_type=Z2_SETUP_TYPE, active_syms=active_dry_syms)
                    self._send_json(200, {"ok": True, "z2SignalWriter": "backend", **snapshot})
                    return
                with _DRY_ACTION_LOCK:
                    store.archive_legacy_non_z2_dry_trades(keep_setup=Z2_SETUP_TYPE)
                    if Z2_ALLOWLIST_ENABLED:
                        store.archive_disallowed_z2_trades(Z2_ALLOWLIST_PAIRS, keep_setup=Z2_SETUP_TYPE)
                    sync_res = store.sync_z2_trades(
                        sigs[:500],
                        setup_type=Z2_SETUP_TYPE,
                        allowed_pairs=Z2_ALLOWLIST_PAIRS if Z2_ALLOWLIST_ENABLED else None,
                    )
                marks = _resolve_dry_marks(store)
                tick_trades = store.mark_dry_ticks(marks)
                z2_snap = store.get_z2_state_snapshot(limit=2000, setup_type=Z2_SETUP_TYPE, active_syms=active_dry_syms)
                invalidate_live_engine_cache()
                self._send_json(200, {
                    "ok": True,
                    "ts": int(time.time()),
                    "sync": sync_res,
                    "marks": {k: round(v, 8) for k, v in marks.items()},
                    "trades": tick_trades,
                    "summary": store.get_dry_pnl_summary(active_syms=active_dry_syms),
                    "z2_trades": z2_snap.get("z2_trades", []),
                    "z2_asset_stats": z2_snap.get("z2_asset_stats", []),
                    "ledger_revision": int(z2_snap.get("ledger_revision") or 0),
                })
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        if parsed.path == "/api/liq/client-bridge":
            req = self._read_protected_post_json(max_bytes=2_500_000)
            if req is None:
                return
            try:
                from liquidation_terminal.server.client_bridge_cache import store_bridge_payload
                res_b = store_bridge_payload(req)
                dropped = CACHE.invalidate_degraded()
                if res_b.get("accepted", {}).get("institutional"):
                    try:
                        institutional_flows._PROBES._data.clear()
                    except Exception:
                        pass
                self._send_json(200, {"ok": True, **res_b, "invalidatedCacheEntries": dropped})
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return

        self._send_json(404, {"ok": False, "error": "Not found"})

    def log_message(self, format: str, *args: Any) -> None:
        return


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    execution_control_enabled = True
    z2_backend_authoritative = False
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

    def finish_request(self, request, client_address) -> None:
        import socket
        try:
            request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            request.settimeout(75.0)
        except Exception:
            pass
        super().finish_request(request, client_address)

    def handle_error(self, request, client_address) -> None:
        import sys
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def main() -> int:
    ap = argparse.ArgumentParser(description="In-House Liquidation Legend Server")
    # Default 0.0.0.0 so sandbox/preview proxies (and LAN desk clients) can reach the
    # terminal; request-level _valid_authority() still restricts accepted Host headers
    # to loopback and Arena preview hosts. Pass --host 127.0.0.1 for a locked-down run.
    ap.add_argument("--host", default=os.environ.get("LIQ_BIND_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=3057)
    args = ap.parse_args()
    srv = ReusableThreadingHTTPServer((args.host, args.port), LiqHandler)
    maybe_resume_delta_exec(get_live_store())
    print(f"[InHouseLiqLegend] Listening on http://{args.host}:{args.port} (Tailwind v4 + TS + Signals Pro)", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Isolated Delta Exchange India Z2+BOS Executor (`--dry-run` default).

Reuses production building blocks without modifying MT5 `:3057`:
  - `historical_data/delta_exchange/delta_pa_live_trader.py`: `DeltaClient`, `load_env_config`,
    `parse_ip_block`, `detect_public_ip`, `round_to_tick`, `compute_safe_contracts`, `send_alert`.
  - `liquidation_terminal/engine/z2_live_executor.py`: `compute_z2_runner_trail_sl` (`STEP3_PRO50`).
  - `liquidation_terminal/engine/liq_z2_tracker.py`: `Z2_SL_ATR_MULT` & causal Z2+BOS signal contract.

Default safety profile ($3,000 Delta India wallet):
  - `--dry-run` default; real orders require `--live --i-understand-live-risk`.
  - Post-only Maker limit default (`--order-mode maker|taker`).
  - `ETHUSD` excluded by default (paper/shadow only unless `--include-eth`).
  - `$15-$20` risk per trade (never compresses SL if 1-contract risk exceeds cap).
  - `max 2 crypto + 1 metal` concurrent positions, `1` position/order per symbol.
  - `$90` daily loss halt (`3%`), `$240` peak drawdown halt (`8%`).
  - Mandatory server-side `mark_price` SL/TP brackets (`TP=3.0R`) + monotonic `STEP3_PRO50` trail.
  - Auto server-time offset sync on startup and on `expired_signature` retry.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import importlib.util
import json
import math
from pathlib import Path
import sys
import time
import types
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.engine.z2_live_executor import compute_z2_runner_trail_sl  # noqa: E402

RUNTIME_DATA_DIR = ROOT / "coinglass_live_3058" / "data" / "runtime"
DELTA_PA_PATH = Path(__file__).resolve().parent / "delta_pa_live_trader.py"
STATE_PATH = RUNTIME_DATA_DIR / "delta_z2_state.json"
DRY_STATE_PATH = RUNTIME_DATA_DIR / "delta_z2_dry_state.json"

DELTA_SYMBOL_MAP: dict[str, str] = {
    "BTC": "BTCUSD",
    "ETH": "ETHUSD",
    "SOL": "SOLUSD",
    "XRP": "XRPUSD",
    "XAU": "XAUTUSD",
    "XAG": "SILVERUSD",
    "LINK": "LINKUSD",
    "AAVE": "AAVEUSD",
    "UNI": "UNIUSD",
    "LTC": "LTCUSD",
    "BCH": "BCHUSD",
    "DOT": "DOTUSD",
    "TRX": "TRXUSD",
    "ADA": "ADAUSD",
    "AVAX": "AVAXUSD",
    "FIL": "FILUSD",
    "DOGE": "DOGEUSD",
    "BNB": "BNBUSD",
}
METALS_BASE: frozenset[str] = frozenset(("XAU", "XAG", "XPT", "XPD"))
METALS_DELTA: frozenset[str] = frozenset(("XAUTUSD", "SILVERUSD"))
TF_SECONDS: dict[str, int] = {"15M": 900, "30M": 1800, "1H": 3600}

DEFAULT_MAKER_RT_BPS = 4.0
METAL_MAKER_RT_BPS = 2.0
DEFAULT_TAKER_RT_BPS = 12.5
METAL_TAKER_RT_BPS = 4.0
MAX_COST_SL_RATIO = 0.18
INR_PER_USD = 85.0

STEP3_PRO50_KWARGS: dict[str, float] = {
    "be_trigger_r": 1.50,
    "be_lock_r": -0.65,
    "mid_trigger_r": 2.00,
    "mid_lock_r": 0.35,
    "runner_trigger_r": 3.00,
    "runner_floor_r": 1.50,
    "runner_atr_mult": 1.50,
}

_DELTA_MOD: Any = None


def load_delta_pa_helpers() -> Any:
    """Load `delta_pa_live_trader.py` cleanly without altering it or colliding with repo `scripts/`."""
    global _DELTA_MOD
    if _DELTA_MOD is not None:
        return _DELTA_MOD
    had_stub = "scripts.delta_pa_trend_optimizer" in sys.modules
    if not had_stub:
        stub = types.ModuleType("scripts.delta_pa_trend_optimizer")
        sys.modules["scripts.delta_pa_trend_optimizer"] = stub
    try:
        spec = importlib.util.spec_from_file_location("delta_pa_live_trader_shared", str(DELTA_PA_PATH))
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot load {DELTA_PA_PATH}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _DELTA_MOD = mod
        return mod
    finally:
        if not had_stub:
            sys.modules.pop("scripts.delta_pa_trend_optimizer", None)


def default_state() -> dict[str, Any]:
    return {
        "peak_equity_usd": 0.0,
        "day_key": "",
        "day_start_equity_usd": 0.0,
        "halted_reason": "",
        "last_signals": {},
        "managed_trades": {},
        "last_blocked_ip": "",
        "last_ip_alert_ts": 0,
    }


def load_z2_state(path: Path = STATE_PATH) -> dict[str, Any]:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                out = default_state()
                out.update(data)
                return out
        except Exception:
            pass
    return default_state()


def save_z2_state(state: dict[str, Any], path: Path = STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(path)


def check_circuit_breakers(
    state: dict[str, Any],
    equity_usd: float,
    *,
    daily_halt_usd: float = 90.0,
    dd_halt_usd: float = 240.0,
    now_utc: datetime | None = None,
) -> tuple[bool, str]:
    """Update peak/day-start equity and enforce `$90` daily loss & `$240` peak DD halts."""
    now_d = now_utc or datetime.now(timezone.utc)
    day_k = now_d.strftime("%Y-%m-%d")
    if equity_usd <= 0.0:
        return False, "UNFUNDED_WALLET"
    if state.get("day_key") != day_k or float(state.get("day_start_equity_usd") or 0.0) <= 0.0:
        state["day_key"] = day_k
        state["day_start_equity_usd"] = float(equity_usd)
    peak = max(float(state.get("peak_equity_usd") or 0.0), float(equity_usd))
    state["peak_equity_usd"] = peak

    day_drop = float(state["day_start_equity_usd"]) - float(equity_usd)
    dd_drop = peak - float(equity_usd)
    if dd_drop >= float(dd_halt_usd):
        reason = f"DD_HALT(${dd_drop:.2f}>=${dd_halt_usd:.2f})"
        state["halted_reason"] = reason
        return False, reason
    if day_drop >= float(daily_halt_usd):
        reason = f"DAILY_HALT(${day_drop:.2f}>=${daily_halt_usd:.2f})"
        state["halted_reason"] = reason
        return False, reason
    state["halted_reason"] = ""
    return True, "OK"


def check_portfolio_slot(
    occupied_delta_syms: set[str],
    delta_sym: str,
    *,
    max_crypto: int = 2,
    max_metal: int = 1,
) -> tuple[bool, str]:
    """Enforce `1` pos/sym and `max 2 crypto + 1 metal` concurrent cap."""
    if delta_sym in occupied_delta_syms:
        return False, "SYMBOL_OCCUPIED"
    is_m = delta_sym in METALS_DELTA
    metal_cnt = sum(1 for s in occupied_delta_syms if s in METALS_DELTA)
    crypto_cnt = len(occupied_delta_syms) - metal_cnt
    if is_m and metal_cnt >= max_metal:
        return False, f"METAL_CAP({metal_cnt}/{max_metal})"
    if (not is_m) and crypto_cnt >= max_crypto:
        return False, f"CRYPTO_CAP({crypto_cnt}/{max_crypto})"
    return True, "OK"


def active_universe(include_eth: bool = False) -> list[str]:
    return [b for b in DELTA_SYMBOL_MAP if include_eth or b != "ETH"]


def _wallet_equity_usd(wb_resp: dict[str, Any]) -> tuple[float, float]:
    tot = 0.0
    free = 0.0
    for b in wb_resp.get("result", []) or []:
        sym = str(b.get("asset_symbol", "")).upper()
        bal = float(b.get("balance") or 0.0)
        avail = float(b.get("available_balance") or 0.0)
        if sym == "USD":
            tot += bal
            free += avail
        elif sym == "INR":
            tot += bal / INR_PER_USD
            free += avail / INR_PER_USD
    capped_free = min(free, max(0.0, tot * 0.80 - (tot - free)))
    return tot, capped_free


def _fetch_best_quote(client: Any, delta_sym: str) -> tuple[float | None, float | None]:
    """Fetch top-of-book `(best_bid, best_ask)` from Delta India public ticker."""
    try:
        resp = client.get_public(f"/v2/tickers/{delta_sym}")
        res = resp.get("result") if isinstance(resp, dict) else None
        if isinstance(res, dict):
            q = res.get("quotes") or {}
            bid = float(q.get("best_bid") or 0.0)
            ask = float(q.get("best_ask") or 0.0)
            if bid > 0.0 and ask > 0.0:
                return bid, ask
    except Exception:
        pass
    return None, None


def _default_signal_provider(
    base_sym: str,
    tf: str,
    *,
    sides: tuple[str, ...] = ("short",),
    max_bos_delay: int = 2,
) -> dict[str, Any] | None:
    """Pull latest confirmed closed Z2+BOS signal from local `inhouse_liq_engine` (TF/BOS-delay/side-aware)."""
    try:
        from liquidation_terminal.engine.liq_z2_tracker import scan_candles_z2_state
        from liquidation_terminal.server.inhouse_liq_engine import build_spike_feed_payload

        tf_u = tf.upper().strip()
        bar_sec = TF_SECONDS[tf_u]
        feed = build_spike_feed_payload(base_sym, tf=tf_u.lower(), window="14d")
        if not feed.get("ok") or feed.get("stale") or feed.get("klineFallback"):
            return None
        candles = feed.get("candles") or []
        trend_raw = feed.get("trendCandles") or []
        cutoff = min(int(feed.get("generatedAt") or time.time()), int(time.time()))

        if tf_u == "30M":
            res = scan_candles_z2_state(
                base_sym, candles, trend_raw, cutoff,
                scan_sides=sides, markov_bidir=True, tp_r_mult=3.0, trail_kwargs=STEP3_PRO50_KWARGS,
            )
            sigs = res.get("signals") or []
            for s in reversed(sigs):
                if s.get("setupTag") != "Z2":
                    continue
                sd_l = str(s.get("side", "")).lower()
                if sd_l not in sides:
                    continue
                if float(s.get("bosDelayBars") or 999.0) > float(max_bos_delay):
                    continue
                if sd_l == "short" and not bool(s.get("rescue1h", False)):
                    cu_raw = s.get("cusumUp")
                    vc_raw = s.get("volComp")
                    cu_v = float(cu_raw) if cu_raw is not None else 0.0
                    vc_v = float(vc_raw) if vc_raw is not None else 9.9
                    if (cu_raw is not None or vc_raw is not None) and cu_v < 2.5 and vc_v > 0.85:
                        continue
                age = int(time.time()) - int(s.get("confirmedAt") or 0)
                if 0 <= age <= max(bar_sec + 300, 2700):
                    return s
            return None

        # TF-aware causal path for 15M / 1H (matches z2_delta_mtf_backtest._detect_signals)
        import numpy as np
        import pandas as pd
        from liquidation_terminal.engine.z2_scores import score_z2_batch
        from liquidation_terminal.scripts.z2_delta_mtf_backtest import _detect_signals

        closed = [c for c in candles if c.get("isClosed") is not False and int(c.get("time") or 0) + bar_sec <= cutoff]
        if len(closed) < 60 or len(trend_raw) < 233:
            return None
        h4_closes = np.array([float(x.get("close") or 0.0) for x in trend_raw if x.get("isClosed") is not False], dtype=np.float64)
        h4_ts = np.array([int(x.get("time") or 0) + 14400 for x in trend_raw if x.get("isClosed") is not False], dtype=np.int64)
        if len(h4_closes) < 233:
            return None
        alpha = 2.0 / 234.0
        ema = np.full(len(h4_closes), np.nan, dtype=np.float64)
        ema[232] = float(np.mean(h4_closes[:233]))
        for i in range(233, len(h4_closes)):
            ema[i] = alpha * h4_closes[i] + (1.0 - alpha) * ema[i - 1]
        scores = score_z2_batch(closed, bar_sec=bar_sec, allow_forming=False)
        rows = []
        for c, sc in zip(closed, scores):
            ts_v = int(c["time"])
            cl_v = float(c["close"])
            hi_v = float(c["high"])
            lo_v = float(c["low"])
            vol_v = float(c.get("volume") or c.get("volBase") or 0.0)
            dl = sc.get("long") or {}
            ds = sc.get("short") or {}
            rows.append({
                "ts": ts_v, "open": float(c["open"]), "high": hi_v, "low": lo_v, "close": cl_v,
                "volume": vol_v,
                "long_liq_usd": float(c.get("synthLongLiqUsd") or 0.0),
                "short_liq_usd": float(c.get("synthShortLiqUsd") or 0.0),
                "long_z": float(dl["z"]) if "z" in dl else np.nan,
                "short_z": float(ds["z"]) if "z" in ds else np.nan,
                "long_eligible": bool(dl.get("eligible", False)),
                "short_eligible": bool(ds.get("eligible", False)),
                "vwz": float(c.get("vwz") or 0.0),
            })
        df = pd.DataFrame(rows)
        prev_c = np.roll(df["close"].to_numpy(), 1)
        prev_c[0] = df["open"].iloc[0]
        tr = np.maximum(df["high"] - df["low"], np.maximum(np.abs(df["high"] - prev_c), np.abs(df["low"] - prev_c)))
        df["atr14"] = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean()
        df["atr_pct"] = df["atr14"] / np.maximum(df["close"], 1e-9)
        vol_s = pd.Series(np.log1p(np.maximum(df["volume"].to_numpy(dtype=np.float64), 0.0)))
        vol_mu = vol_s.shift(1).rolling(48, min_periods=12).mean()
        vol_sd = vol_s.shift(1).rolling(48, min_periods=12).std().clip(lower=1e-6)
        df["vol_z"] = ((vol_s - vol_mu) / vol_sd).fillna(0.0)
        df = pd.merge_asof(
            df.assign(_cts=df["ts"] + bar_sec).sort_values("_cts"),
            pd.DataFrame({"_h4cts": h4_ts, "h4_ema233": ema}).sort_values("_h4cts"),
            left_on="_cts", right_on="_h4cts", direction="backward", allow_exact_matches=True,
        ).drop(columns=["_cts", "_h4cts"])
        sigs = _detect_signals(df, base_sym, bar_sec, sides=sides, max_bos_delay=max_bos_delay, legend_trap_veto=True)
        for s in reversed(sigs):
            age = int(time.time()) - int(s["confirm_ts"])
            if 0 <= age <= max(bar_sec + 300, 2700):
                return {
                    "side": s["side"], "confirmClose": s["entry"], "sl": s["sl"],
                    "atr": s["atr"], "confirmedAt": s["confirm_ts"], "zScore": s["z"],
                }
    except Exception:
        return None
    return None


def compute_sl_safe_leverage(
    prod: dict[str, Any],
    sl_pct: float,
    *,
    cushion_mult: float = 1.45,
    fee_buf: float = 0.005,
    max_lev_cap: int = 50,
) -> tuple[int, float]:
    """Compute highest Delta leverage keeping isolated liquidation strictly outside SL (`1.45x*SL + MM + 0.5%`)."""
    ex_im = float(prod.get("initial_margin") or 5.0)
    if not math.isfinite(ex_im) or ex_im <= 0.0:
        ex_im = 5.0
    mm_raw = prod.get("maintenance_margin")
    mm_pct = float(mm_raw) if (mm_raw is not None and float(mm_raw) >= 0.0) else (0.5 * ex_im)
    ex_max_lev = max(1, int(round(100.0 / max(0.2, ex_im))))
    req_im_frac = max(
        ex_im / 100.0,
        float(cushion_mult) * max(float(sl_pct), 1e-4) + (mm_pct / 100.0) + float(fee_buf),
    )
    safe_lev = max(1, min(ex_max_lev, int(max_lev_cap), int(math.floor(1.0 / req_im_frac))))
    im_pct = max(ex_im, 100.0 / float(safe_lev))
    return safe_lev, round(im_pct, 4)


def compute_order_plan(
    *,
    base_sym: str,
    delta_sym: str,
    signal: dict[str, Any],
    prod: dict[str, Any],
    equity_usd: float,
    free_margin_usd: float,
    order_mode: str = "maker",
    best_bid: float | None = None,
    best_ask: float | None = None,
    target_risk_usd: float = 18.0,
    max_risk_usd: float = 20.0,
    max_equity_pct: float = 0.01,
    tp_r: float = 3.0,
    anchor_to_venue: bool = False,
    max_basis_pct: float = 0.0,
    allow_min_over_risk: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """Validate risk, cost/SL, min-notional (never compressing SL!), leverage, and build `/v2/orders` payload."""
    d_mod = load_delta_pa_helpers()
    side = str(signal.get("side", "")).lower()
    if side not in ("short", "long"):
        return None, "INVALID_SIDE"
    is_long = side == "long"
    sgn = 1.0 if is_long else -1.0

    raw_entry = float(signal.get("confirmClose") or signal.get("entry") or 0.0)
    raw_sl = float(signal.get("sl") or 0.0)
    atr = float(signal.get("atr") or 0.0)
    if raw_entry <= 0.0 or raw_sl <= 0.0 or abs(raw_entry - raw_sl) <= 1e-12:
        return None, "INVALID_BRACKET"

    raw_sl_dist = abs(raw_entry - raw_sl)
    if anchor_to_venue:
        if not (best_bid and best_bid > 0.0 and best_ask and best_ask > 0.0 and best_ask >= best_bid):
            return None, "DELTA_QUOTE_MISSING"
        delta_mid = 0.5 * (float(best_bid) + float(best_ask))
        basis_pct = abs(delta_mid - raw_entry) / raw_entry
        if max_basis_pct > 0.0 and basis_pct > max_basis_pct:
            return None, f"DELTA_BASIS_REJECT({basis_pct*100:.2f}%>{max_basis_pct*100:.2f}%)"
        if order_mode == "maker":
            entry_px = float(best_bid) if is_long else float(best_ask)
        else:
            entry_px = float(best_ask) if is_long else float(best_bid)
        # Preserve exact % stop distance across structural proxy basis (e.g. XAUTUSD vs XAUUSDT)
        sl_dist = raw_sl_dist * (entry_px / raw_entry)
    elif order_mode == "maker":
        if is_long and best_bid and best_bid > 0.0:
            entry_px = min(raw_entry, best_bid)
        elif (not is_long) and best_ask and best_ask > 0.0:
            entry_px = max(raw_entry, best_ask)
        else:
            entry_px = raw_entry
        sl_dist = raw_sl_dist
    else:
        entry_px = (best_ask if (is_long and best_ask) else (best_bid if ((not is_long) and best_bid) else raw_entry))
        sl_dist = raw_sl_dist

    sl_px = entry_px - sgn * sl_dist
    tp_px = entry_px + sgn * tp_r * sl_dist
    sl_pct = sl_dist / max(entry_px, 1e-9)

    is_metal = base_sym in METALS_BASE
    rt_bps = (METAL_MAKER_RT_BPS if is_metal else DEFAULT_MAKER_RT_BPS) if order_mode == "maker" else (METAL_TAKER_RT_BPS if is_metal else DEFAULT_TAKER_RT_BPS)
    cost_sl = (rt_bps / 10_000.0) / max(sl_pct, 1e-9)
    if cost_sl > MAX_COST_SL_RATIO:
        return None, f"COST_SL_REJECT({cost_sl:.3f}>{MAX_COST_SL_RATIO:.2f})"

    cv = float(prod.get("contract_value") or 0.0)
    tick = float(prod.get("tick_size") or 0.0)
    prod_id = int(prod.get("id") or 0)
    if cv <= 0.0 or tick <= 0.0 or prod_id <= 0:
        return None, "PRODUCT_META_MISSING"

    safe_lev, im_pct = compute_sl_safe_leverage(prod, sl_pct)
    eff_risk_cap = min(float(max_risk_usd), float(target_risk_usd), float(equity_usd) * float(max_equity_pct))

    cts, reason = d_mod.compute_safe_contracts(
        equity_usd=float(equity_usd),
        free_margin_usd=float(free_margin_usd),
        entry_px=entry_px,
        sl_dist=sl_dist,
        contract_value=cv,
        initial_margin_pct=im_pct,
        risk_pct=float(max_equity_pct) * 100.0,
        max_risk_usd=eff_risk_cap,
        max_margin_usd=max(0.0, float(equity_usd) * 0.80),
        stress_bps=max(rt_bps * 1.25, 4.0),
        max_risk_pct=float(max_equity_pct) * 100.0,
        allow_min_over_risk=allow_min_over_risk,
    )
    if cts <= 0:
        # Strict non-compression invariant: NEVER shrink SL to fit 1 contract.
        return None, f"RISK_REJECT({reason})"

    sl_str = d_mod.round_to_tick(sl_px, tick)
    tp_str = d_mod.round_to_tick(tp_px, tick)
    lim_str = d_mod.round_to_tick(entry_px, tick)
    # Guard post_only rounding so lim_str never crosses opposite L1 quote
    if order_mode == "maker" and tick > 0.0:
        if is_long and best_ask and best_ask > 0.0 and float(lim_str) >= float(best_ask):
            lim_str = d_mod.round_to_tick(float(best_ask) - tick, tick)
        elif (not is_long) and best_bid and best_bid > 0.0 and float(lim_str) <= float(best_bid):
            lim_str = d_mod.round_to_tick(float(best_bid) + tick, tick)
    cid = f"z2d_{base_sym}_{int(signal.get('confirmedAt') or time.time())}"

    payload: dict[str, Any] = {
        "product_id": prod_id,
        "product_symbol": delta_sym,
        "size": int(cts),
        "side": "buy" if is_long else "sell",
        "bracket_stop_loss_price": sl_str,
        "bracket_take_profit_price": tp_str,
        "bracket_stop_trigger_method": "mark_price",
        "client_order_id": cid,
    }
    if order_mode == "maker":
        payload.update({
            "order_type": "limit_order",
            "limit_price": lim_str,
            "post_only": True,
            "time_in_force": "gtc",
        })
    else:
        payload.update({
            "order_type": "market_order",
            "time_in_force": "ioc",
        })

    plan = {
        "base_sym": base_sym,
        "delta_sym": delta_sym,
        "side": side,
        "contracts": int(cts),
        "risk_override": reason if reason.startswith("min_ct_over_risk") else "",
        "leverage": safe_lev,
        "im_pct": im_pct,
        "entry_px": float(lim_str),
        "sl_px": float(sl_str),
        "tp_px": float(tp_str),
        "sl_dist": sl_dist,
        "atr": atr if atr > 0.0 else sl_dist / 2.25,
        "risk_usd": round(cts * cv * sl_dist, 4),
        "stressed_risk_usd": round(
            cts * cv * (
                1.15 * abs(float(sl_str) - float(lim_str))
                + float(lim_str) * max(rt_bps * 1.25, 4.0) / 10000.0
            ),
            4,
        ),
        "notional_usd": round(cts * cv * entry_px, 2),
        "cost_sl_ratio": round(cost_sl, 4),
        "order_mode": order_mode,
        "payload": payload,
    }
    return plan, "OK"


def manage_z2_trailing_stops(
    client: Any,
    live_pos_map: dict[str, dict[str, Any]],
    open_orders: list[dict[str, Any]],
    prod_map: dict[str, dict[str, Any]],
    state: dict[str, Any],
    cfg: dict[str, str],
    *,
    live_mode: bool,
) -> list[dict[str, Any]]:
    """Monotonic `STEP3_PRO50` SL ratchet reusing `z2_live_executor.compute_z2_runner_trail_sl`."""
    d_mod = load_delta_pa_helpers()
    managed = state.setdefault("managed_trades", {})
    for sym in list(managed.keys()):
        if sym not in live_pos_map:
            managed.pop(sym, None)

    updates: list[dict[str, Any]] = []
    for sym, m in list(managed.items()):
        pos = live_pos_map[sym]
        mark = float(pos.get("mark_price") or m.get("entry_px") or 0.0)
        if mark <= 0.0:
            continue
        cur_sl = float(m["current_sl"])
        new_sl, max_r, best_px, phase = compute_z2_runner_trail_sl(
            m["side"],
            float(m["entry_px"]),
            float(m["sl_orig"]),
            cur_sl,
            float(m.get("best_px") or m["entry_px"]),
            float(m.get("atr") or abs(float(m["entry_px"]) - float(m["sl_orig"])) / 2.25),
            mark,
            max_r_seen=float(m.get("max_r") or 0.0),
            **STEP3_PRO50_KWARGS,
        )
        m["max_r"] = round(max_r, 4)
        m["best_px"] = best_px
        m["phase"] = phase
        is_long = str(m["side"]).lower() in ("long", "buy", "1")
        improved = (new_sl > cur_sl + 1e-12 and new_sl < mark) if is_long else (new_sl < cur_sl - 1e-12 and new_sl > mark)
        if not improved:
            continue
        tick = float(prod_map.get(sym, {}).get("tick_size") or 0.01)
        sl_str = d_mod.round_to_tick(new_sl, tick)
        sl_ord = next(
            (
                o for o in open_orders
                if o.get("product_symbol") == sym
                and str(o.get("stop_order_type") or "").lower() == "stop_loss_order"
                and bool(o.get("reduce_only", False))
            ),
            None,
        )
        upd_rec = {"sym": sym, "old_sl": cur_sl, "new_sl": float(sl_str), "phase": phase, "applied": False}
        if live_mode and sl_ord:
            res = client.request("PUT", "/v2/orders", body_obj={"id": sl_ord["id"], "product_id": sl_ord["product_id"], "stop_price": sl_str})
            if res.get("success"):
                m["current_sl"] = float(sl_str)
                upd_rec["applied"] = True
                d_mod.send_alert("DELTA_Z2_TRAIL", f"{sym} SL Ratchet ({phase})", f"SL {cur_sl} -> {sl_str} (Mark {mark})", cfg, toast=False)
        elif not live_mode:
            m["current_sl"] = float(sl_str)
            upd_rec["applied"] = True
        updates.append(upd_rec)
    return updates


def run_cycle(
    client: Any,
    cfg: dict[str, str],
    state: dict[str, Any],
    *,
    tf: str = "30M",
    live_mode: bool = False,
    include_eth: bool = False,
    order_mode: str = "maker",
    sim_equity_usd: float | None = None,
    target_risk_usd: float = 18.0,
    max_risk_usd: float = 20.0,
    max_equity_pct: float = 0.01,
    daily_halt_usd: float = 90.0,
    dd_halt_usd: float = 240.0,
    max_crypto: int = 2,
    max_metal: int = 1,
    signal_provider: Callable[[str, str], dict[str, Any] | None] = _default_signal_provider,
    state_path: Path = STATE_PATH,
) -> dict[str, Any]:
    """Execute one idempotent check/trail/scan cycle."""
    d_mod = load_delta_pa_helpers()
    summary: dict[str, Any] = {"ok": False, "mode": "LIVE" if live_mode else "DRY_RUN", "actions": [], "skips": []}

    wb = client.request("GET", "/v2/wallet/balances")
    blocked, ctx_ip = d_mod.parse_ip_block(wb)
    if blocked:
        ip = ctx_ip or d_mod.detect_public_ip()
        now_i = int(time.time())
        if ip != state.get("last_blocked_ip") or (now_i - int(state.get("last_ip_alert_ts", 0))) >= 900:
            d_mod.send_alert("DELTA_Z2_IP_BLOCK", "Delta Z2 IP Blocked", f"Whitelist IP: {ip}", cfg, severity="CRITICAL", extra={"client_ip": ip}, toast=False)
            state["last_blocked_ip"] = ip
            state["last_ip_alert_ts"] = now_i
            save_z2_state(state, state_path)
        summary["halt"] = f"IP_BLOCKED:{ip}"
        return summary

    if not wb.get("success"):
        summary["halt"] = f"WALLET_READ_FAILED:{wb.get('status')}"
        return summary

    eq_usd, free_usd = _wallet_equity_usd(wb)
    summary["wallet_equity_usd"] = round(eq_usd, 6)
    summary["wallet_free_usd"] = round(free_usd, 6)
    eff_eq = eq_usd
    eff_free = free_usd
    if (not live_mode) and sim_equity_usd is not None and eq_usd < 10.0:
        eff_eq = float(sim_equity_usd)
        eff_free = eff_eq * 0.80
        summary["simulated_dry_equity_usd"] = eff_eq

    ok_cb, cb_rsn = check_circuit_breakers(state, eff_eq, daily_halt_usd=daily_halt_usd, dd_halt_usd=dd_halt_usd)
    if not ok_cb:
        summary["halt"] = cb_rsn
        save_z2_state(state, state_path)
        return summary

    prod_map: dict[str, dict[str, Any]] = {}
    try:
        for p in client.get_public("/v2/products").get("result", []) or []:
            sym = str(p.get("symbol", ""))
            if sym in DELTA_SYMBOL_MAP.values():
                prod_map[sym] = {
                    "id": int(p.get("id") or 0),
                    "contract_value": float(p.get("contract_value") or 0.0),
                    "tick_size": float(p.get("tick_size") or 0.0),
                    "initial_margin": float(p.get("initial_margin") or 5.0),
                    "maker_commission_rate": float(p.get("maker_commission_rate") or 0.0002),
                    "taker_commission_rate": float(p.get("taker_commission_rate") or 0.0005),
                }
    except Exception:
        pass
    summary["products_loaded"] = len(prod_map)

    pos_r = client.request("GET", "/v2/positions/margined")
    ord_r = client.request("GET", "/v2/orders", query="?states=open,pending&page_size=100")
    if not pos_r.get("success") or not ord_r.get("success"):
        summary["halt"] = "POSITION_OR_ORDER_READBACK_FAILED"
        return summary

    live_pos = [p for p in (pos_r.get("result") or []) if abs(float(p.get("size") or 0.0)) > 0.0]
    open_orders = ord_r.get("result") or []
    live_pos_map = {str(p.get("product_symbol")): p for p in live_pos}
    occupied = set(live_pos_map.keys()) | {str(o.get("product_symbol")) for o in open_orders if not o.get("reduce_only")}

    summary["trails"] = manage_z2_trailing_stops(client, live_pos_map, open_orders, prod_map, state, cfg, live_mode=live_mode)
    summary["ok"] = True

    for base_sym in active_universe(include_eth=include_eth):
        delta_sym = DELTA_SYMBOL_MAP[base_sym]
        slot_ok, slot_rsn = check_portfolio_slot(occupied, delta_sym, max_crypto=max_crypto, max_metal=max_metal)
        if not slot_ok:
            summary["skips"].append({"sym": delta_sym, "reason": slot_rsn})
            continue
        # Narrative v2 shadow/blackout hook (never blocks proven 30M SHORT BOS<=2 unless Tier-1 event blackout ±20m)
        narr_info: dict[str, Any] = {}
        try:
            from liquidation_terminal.engine.macro_narrative import get_asset_narrative
            narr_info = get_asset_narrative(base_sym)
            if narr_info.get("eventBlackout"):
                summary["skips"].append({"sym": delta_sym, "reason": f"EVENT_BLACKOUT:{narr_info.get('eventBlackoutReason', '')}"})
                continue
        except Exception as exc:
            summary["skips"].append({"sym": delta_sym, "reason": f"EVENT_BLACKOUT_CHECK_ERROR:{exc}"})
            continue
        sig = signal_provider(base_sym, tf)
        if not sig:
            continue
        cfm_ts = int(sig.get("confirmedAt") or 0)
        if int(state["last_signals"].get(delta_sym, 0)) >= cfm_ts:
            continue
        prod = prod_map.get(delta_sym)
        if not prod:
            summary["skips"].append({"sym": delta_sym, "reason": "PRODUCT_NOT_FOUND"})
            continue
        bid, ask = _fetch_best_quote(client, delta_sym)
        plan, p_rsn = compute_order_plan(
            base_sym=base_sym,
            delta_sym=delta_sym,
            signal=sig,
            prod=prod,
            equity_usd=eff_eq,
            free_margin_usd=eff_free,
            order_mode=order_mode,
            best_bid=bid,
            best_ask=ask,
            target_risk_usd=target_risk_usd,
            max_risk_usd=max_risk_usd,
            max_equity_pct=max_equity_pct,
        )
        if plan is None:
            summary["skips"].append({"sym": delta_sym, "reason": p_rsn})
            state["last_signals"][delta_sym] = cfm_ts
            continue

        if live_mode:
            lev_r = client.request("POST", f"/v2/products/{int(prod['id'])}/orders/leverage", body_obj={"leverage": int(plan["leverage"])})
            if not lev_r.get("success"):
                summary["skips"].append({"sym": delta_sym, "reason": f"LEVERAGE_SET_FAILED:{lev_r.get('status')}"})
                continue
            res = client.request("POST", "/v2/orders", body_obj=plan["payload"])
            if res.get("success"):
                state["managed_trades"][delta_sym] = {
                    "side": plan["side"],
                    "entry_px": plan["entry_px"],
                    "sl_orig": plan["sl_px"],
                    "current_sl": plan["sl_px"],
                    "tp_px": plan["tp_px"],
                    "best_px": plan["entry_px"],
                    "atr": plan["atr"],
                    "max_r": 0.0,
                    "phase": "INITIAL",
                    "opened_ts": cfm_ts,
                    "size": plan["contracts"],
                }
                occupied.add(delta_sym)
                eff_free = max(0.0, eff_free - plan["notional_usd"] * (float(plan.get("im_pct") or max(float(prod.get("initial_margin") or 5.0), 100.0 / plan["leverage"])) / 100.0))
                state["last_signals"][delta_sym] = cfm_ts
                summary["actions"].append({"status": "LIVE_SUBMITTED", **plan})
                d_mod.send_alert("DELTA_Z2_ENTRY", f"Delta LIVE {plan['side'].upper()} {delta_sym}", f"{plan['contracts']}ct @ {plan['entry_px']} SL={plan['sl_px']} TP={plan['tp_px']} Risk=${plan['risk_usd']}", cfg, severity="TRADE", toast=False)
            else:
                b_ip, ip_s = d_mod.parse_ip_block(res)
                summary["skips"].append({"sym": delta_sym, "reason": f"ORDER_FAILED:{res.get('status')}:{ip_s}" if b_ip else f"ORDER_FAILED:{res.get('error')}"})
        else:
            state["last_signals"][delta_sym] = cfm_ts
            occupied.add(delta_sym)
            summary["actions"].append({
                "status": "DRY_SIGNAL",
                "narrative_score": narr_info.get("narrativeScore"),
                "narrative_bias": narr_info.get("narrative"),
                "flash_reversal": narr_info.get("flashReversal", False),
                **plan,
            })

    save_z2_state(state, state_path)
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="Delta Exchange India isolated Z2+BOS executor.")
    ap.add_argument("--tf", default="30M", choices=sorted(TF_SECONDS.keys()))
    ap.add_argument("--order-mode", default="maker", choices=("maker", "taker"))
    ap.add_argument("--include-eth", action="store_true", help="Include ETHUSD (excluded by default).")
    ap.add_argument("--allow-long", action="store_true", help="Also scan long Z>3 setups (default: SHORT-only champion).")
    ap.add_argument("--max-bos-delay", type=int, default=2, help="Max BOS confirmation lag in bars (default: 2 = champion).")
    ap.add_argument("--dry-run", action="store_true", help="Run in safe dry-run mode (default).")
    ap.add_argument("--live", action="store_true", help="Submit real orders (also requires --i-understand-live-risk).")
    ap.add_argument("--i-understand-live-risk", action="store_true")
    ap.add_argument("--sim-equity", type=float, default=3000.0, help="Simulated equity ONLY in --dry-run when wallet <$10.")
    ap.add_argument("--risk-usd", type=float, default=10.0)
    ap.add_argument("--max-risk-usd", type=float, default=12.0)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()

    if args.live and args.dry_run:
        raise SystemExit("Pass either --dry-run or --live, not both.")
    live_mode = bool(args.live and args.i_understand_live_risk)
    if args.live and not args.i_understand_live_risk:
        raise SystemExit("Refusing --live without --i-understand-live-risk safety flag.")

    scan_sides: tuple[str, ...] = ("short", "long") if args.allow_long else ("short",)
    sig_prov: Callable[[str, str], dict[str, Any] | None] = (
        lambda sym, tf_s: _default_signal_provider(sym, tf_s, sides=scan_sides, max_bos_delay=args.max_bos_delay)
    )

    d_mod = load_delta_pa_helpers()
    cfg = d_mod.load_env_config()
    if not cfg.get("DELTA_API_KEY") or not cfg.get("DELTA_API_SECRET"):
        raise SystemExit("Missing DELTA_API_KEY / DELTA_API_SECRET in env or .env")

    client = d_mod.DeltaClient(cfg["DELTA_API_KEY"], cfg["DELTA_API_SECRET"])
    eff_state_path = STATE_PATH if live_mode else DRY_STATE_PATH
    state = load_z2_state(eff_state_path)
    print(
        f"[DELTA-Z2] base={d_mod.BASE_URL} clock_offset_sec={client.time_offset:+.2f} "
        f"mode={'LIVE' if live_mode else 'DRY_RUN'} tf={args.tf} sides={scan_sides} bos<={args.max_bos_delay} "
        f"order_mode={args.order_mode} risk=${args.risk_usd:.0f}/${args.max_risk_usd:.0f} "
        f"state={eff_state_path.name} universe={active_universe(args.include_eth)}",
        flush=True,
    )
    res = run_cycle(
        client, cfg, state,
        tf=args.tf,
        live_mode=live_mode,
        include_eth=args.include_eth,
        order_mode=args.order_mode,
        sim_equity_usd=(None if live_mode else args.sim_equity),
        target_risk_usd=args.risk_usd,
        max_risk_usd=args.max_risk_usd,
        signal_provider=sig_prov,
        state_path=eff_state_path,
    )
    print(json.dumps(res, indent=2), flush=True)
    if args.once:
        return 0 if res.get("ok") or str(res.get("halt", "")).startswith(("UNFUNDED", "DAILY_HALT", "DD_HALT")) else 1

    step = TF_SECONDS[args.tf]
    while True:
        time.sleep(20)
        if int(time.time()) % step < 45:
            res = run_cycle(
                client, cfg, state,
                tf=args.tf, live_mode=live_mode, include_eth=args.include_eth,
                order_mode=args.order_mode, sim_equity_usd=(None if live_mode else args.sim_equity),
                target_risk_usd=args.risk_usd, max_risk_usd=args.max_risk_usd,
                signal_provider=sig_prov,
                state_path=eff_state_path,
            )
            print(f"[{datetime.now(timezone.utc):%H:%M:%S}Z] ok={res.get('ok')} actions={len(res.get('actions', []))} halt={res.get('halt','')}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())

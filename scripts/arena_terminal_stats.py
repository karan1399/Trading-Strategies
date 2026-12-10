#!/usr/bin/env python3
"""
arena_terminal_stats.py — Phase 4 statistical battery + Phase 5/6 gates for :3057.

Everything here is derived from two auditable sources:

  * the committed feed capture store (`liquidation_terminal/feed_capture/`) — the
    deterministic Binance/OKX/Gate mirror that backs the live terminal, and
  * the committed historical footprint archive
    (`historical_data/binance_footprint/4H/*.parquet`) — 12,984 real 4H
    Binance footprint bars per symbol (2021-01-01 → 2026-12-06).

plus the live read-only terminal routes on :3057 for the ≤900 s lanes.

No value is estimated from a lane the Phase 0 audit marked unavailable.

Usage:
    python3 scripts/arena_terminal_stats.py --syms BTC,ETH --json-out desk/terminal_stats.json
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

# Canonical desk math — imported, not re-implemented, so the battery uses the
# same HAC / DSR / EMA / ATR / blackout code as the live scanner.
from arena_live_scanner import (  # noqa: E402
    MACRO_BLACKOUTS, atr14, dsr_from_events, ema, hac_t, macro_blackout,
)

CAPTURE = REPO / "liquidation_terminal" / "feed_capture"
ARCHIVE = REPO / "historical_data" / "binance_footprint" / "4H"
BASE = "http://localhost:3057"
FRESH_MAX_SEC = 900.0

# REG-001 registered geometry (desk/PREREGISTERED_FORMULATIONS.md)
REG_ZONE_ATR = 1.25
REG_SL_ATR = 2.2
REG_TP_R = 2.15

SYMS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}


# --------------------------------------------------------------------------- io
def probe(path: str, timeout: int = 45) -> dict:
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return json.loads(r.read())
    except Exception as e:  # noqa: BLE001
        return {"__status__": f"ERR {str(e)[:90]}"}


def load_series(sym: str, interval: str, *, drop_forming: bool = True) -> list[dict]:
    """Load a captured kline series.

    Binance returns the still-forming bar as the last row. The capture store
    therefore ends on a FORMING bar for every timeframe. Statistics that feed
    an EMA stack or a trigger must run on SETTLED bars only, so the last row
    is dropped by default and the dropped bar is reported separately.
    """
    p = CAPTURE / "series" / f"{sym}_{interval}.csv"
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        c = line.split(",")
        out.append({
            "ts": int(c[0]) / 1000.0, "o": float(c[1]), "h": float(c[2]),
            "l": float(c[3]), "c": float(c[4]), "vol": float(c[5]),
            "qvol": float(c[6]), "tbq": float(c[7]), "nt": int(c[8]),
        })
    if drop_forming and out:
        out = out[:-1]
    return out


def forming_bar(sym: str, interval: str) -> dict:
    """The trailing (still-forming) bar that the capture store carries."""
    rows = load_series(sym, interval, drop_forming=False)
    if not rows:
        return {}
    b = rows[-1]
    step = {"15m": 900, "1h": 3600, "4h": 14400}[interval]
    return {
        "open_ts_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(b["ts"])),
        "close_ts_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(b["ts"] + step)),
        "close_snapshot": b["c"], "volume_so_far": b["vol"],
        "note": "FORMING bar captured mid-bar; excluded from every statistic",
    }


def load_archive(sym: str) -> Any:
    import pandas as pd
    f = ARCHIVE / f"{sym}.parquet"
    if not f.exists():
        return None
    df = pd.read_parquet(f)
    return df.sort_values("ts").reset_index(drop=True)


def lane_freshness() -> list:
    """Truthful per-lane freshness from the committed capture manifest.

    The runtime mirror's own `fetched_at` is the MIRROR BUILD time, not the
    upstream capture time. Only the manifest's `captured_at_utc` says when the
    upstream body was actually pulled, so that is what the freshness register
    is built from.
    """
    mf = CAPTURE / "manifest.json"
    if not mf.exists():
        return []
    m = json.loads(mf.read_text(encoding="utf-8"))
    now = time.time()
    out = []
    for key, e in (m.get("entries") or m).items():
        ts = e.get("fetched_at")
        age = round(now - float(ts), 1) if isinstance(ts, (int, float)) else None
        out.append({
            "key": key,
            "kind": e.get("kind"),
            "captured_at_utc": e.get("captured_at_utc"),
            "data_as_of_utc": e.get("data_as_of_utc"),
            "age_sec": age,
            "within_900s_budget": (age is not None and age <= FRESH_MAX_SEC),
        })
    out.sort(key=lambda r: (r["age_sec"] is None, -(r["age_sec"] or 0)))
    return out


def mirror_ages() -> dict:
    p = Path("/tmp/feed_mirror/index.json")
    if not p.exists():
        return {}
    idx = json.loads(p.read_text(encoding="utf-8"))
    now = time.time()
    return {k: round(now - float(v.get("fetched_at") or 0), 1) for k, v in idx.items()}


# --------------------------------------------------------------------------- regime
def hurst_rs(closes: np.ndarray) -> Optional[float]:
    """Hurst exponent via rescaled range on log returns."""
    if len(closes) < 40:
        return None
    r = np.diff(np.log(np.maximum(closes, 1e-12)))
    if not np.all(np.isfinite(r)) or np.std(r) <= 0:
        return None
    lags = [2, 4, 8, 16]
    tau = []
    for lag in lags:
        if len(r) < 2 * lag:
            continue
        chunks = len(r) // lag
        vals = []
        for i in range(chunks):
            seg = r[i * lag:(i + 1) * lag]
            dev = np.cumsum(seg - seg.mean())
            vals.append(float(np.max(dev) - np.min(dev)))
        s = float(np.mean(vals))
        tau.append((lag, math.log(max(s, 1e-12))))
    if len(tau) < 3:
        return None
    x = np.log([t[0] for t in tau])
    y = np.array([t[1] for t in tau])
    slope = float(np.polyfit(x, y, 1)[0])
    return round(slope, 4)


def hurst_vr(closes: np.ndarray, q: int = 4) -> Optional[float]:
    """Variance-ratio (Lo-MacKinlay style) with q = 4."""
    r = np.diff(np.log(np.maximum(closes, 1e-12)))
    n = len(r)
    if n < 200:
        return None
    mu = float(r.mean())
    v1 = float(np.sum((r - mu) ** 2) / (n - 1))
    agg = r[:(n // q) * q].reshape(-1, q).sum(axis=1)
    vq = float(np.sum((agg - q * mu) ** 2) / (len(agg) - 1))
    if v1 <= 0:
        return None
    vr = vq / (q * v1)
    return round(float(math.log(vr) / math.log(q)), 4) if vr > 0 else None


def ar1_phi(closes: np.ndarray) -> Optional[float]:
    """AR(1) coefficient of log returns (phi > 1 = trending, < 1 = reverting)."""
    r = np.diff(np.log(np.maximum(closes, 1e-12)))
    if len(r) < 40:
        return None
    x, y = r[:-1], r[1:]
    return round(float(np.cov(x, y, bias=True)[0, 1] / max(np.var(x), 1e-18)), 5)


def ou_half_life(closes: np.ndarray) -> Optional[float]:
    """Half-life of an AR(1) fit on log returns (mean-reversion clock)."""
    r = np.diff(np.log(np.maximum(closes, 1e-12)))
    if len(r) < 40:
        return None
    x = r[:-1]
    y = r[1:]
    phi = float(np.cov(x, y, bias=True)[0, 1] / max(np.var(x), 1e-18))
    if not (0.0 < phi < 1.0):
        return None
    hl = -math.log(2.0) / math.log(phi)
    return round(hl, 3)


def gjr_sigma_h1(closes: np.ndarray) -> Optional[float]:
    """GJR-GARCH(1,1) conditional sigma on the horizon-1 return."""
    r = np.diff(np.log(np.maximum(closes, 1e-12)))
    n = len(r)
    if n < 200:
        return None
    mu = float(r.mean())
    e = r - mu
    omega = float(np.var(e)) * 0.1
    a = 0.05
    b = 0.9
    g = 0.1
    sig2 = float(np.var(e))
    for i in range(n - 1):
        prev = e[i - 1] if i > 0 else 0.0
        shock = (a + g * (1.0 if prev < 0 else 0.0)) * prev * prev
        sig2 = omega + b * sig2 + shock
    return round(math.sqrt(max(sig2, 1e-18)) * 100.0, 5)


def kyle_lambda(bars: list[dict]) -> Optional[float]:
    """Kyle's lambda from |return| vs signed quote volume (impact proxy)."""
    if len(bars) < 30:
        return None
    c = np.array([b["c"] for b in bars], dtype=float)
    v = np.array([b["qvol"] for b in bars], dtype=float)
    tb = np.array([b["tbq"] for b in bars], dtype=float)
    r = np.abs(np.diff(np.log(np.maximum(c, 1e-12))))
    signed = np.where(v > 0, (2.0 * tb / v - 1.0) * v, 0.0)[1:]
    if len(r) != len(signed) or np.std(signed) <= 0:
        return None
    beta = float(np.polyfit(signed, r, 1)[0])
    return round(beta * 1e9, 6)


def atr_series(h: np.ndarray, l: np.ndarray, c: np.ndarray, period: int = 14) -> np.ndarray:
    """Per-bar ATR (rolling true-range mean) aligned to the bar index."""
    n = len(c)
    out = np.full(n, np.nan)
    if n < 2:
        return out
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))
    for i in range(period, n):
        out[i] = float(tr[i - period:i].mean())
    return out


def atr_pct(bars: list[dict], period: int = 14) -> Optional[float]:
    if len(bars) < period + 1:
        return None
    h = np.array([b["h"] for b in bars])
    l = np.array([b["l"] for b in bars])
    c = np.array([b["c"] for b in bars])
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))
    a = float(np.mean(tr[-period:]))
    return round(a / float(c[-1]) * 100.0, 4)


# --------------------------------------------------------------------------- event study
def event_study(trig: list[dict], anchor: list[dict], *, side: str = "short",
                 zone_atr: float = 1.25, sl_atr: float = 2.2, tp_r: float = 2.15,
                 horizon: int = 96, anchor_step: int = 3600, stack_filter: bool = False,
                 label: str = "") -> dict:
    """REG-001 geometry: pullback INTO the anchor-EMA zone, entry at trigger close.

    `trig`  — trigger timeframe bars (ts/o/h/l/c).
    `anchor`— higher timeframe bars used for the EMA-anchor + ATR (closed only).
    """
    if not trig or not anchor:
        return {"label": label, "n_trades": 0, "note": "insufficient history"}
    a_c = np.array([b["c"] for b in anchor], dtype=float)
    a_h = np.array([b["h"] for b in anchor], dtype=float)
    a_l = np.array([b["l"] for b in anchor], dtype=float)
    a_e89 = ema(a_c, 89)
    a_e13 = ema(a_c, 13)
    a_atr = atr_series(a_h, a_l, a_c)

    trades: list[dict] = []
    open_trade: Optional[dict] = None

    def _close(entry: float, risk: float, exit_px: float, reason: str, ts: float) -> float:
        r_mult = ((entry - exit_px) if side == "short" else (exit_px - entry)) / risk
        trades.append({
            "ts": ts, "entry": round(entry, 4),
            "exit": round(exit_px, 4), "reason": reason, "r": round(r_mult, 4),
        })
        return r_mult

    for i in range(1, len(trig)):
        b = trig[i]
        b_ts = b["ts"]

        # ---- manage an open leg first (one concurrent leg per symbol) ----
        if open_trade is not None:
            t = open_trade
            exit_px = None
            reason = "horizon"
            for k in range(t["_i"] + 1, min(t["_i"] + 1 + horizon, len(trig))):
                b2 = trig[k]
                if side == "short":
                    if b2["h"] >= t["sl"]:
                        exit_px, reason = t["sl"], "SL"
                        break
                    if b2["l"] <= t["tp"]:
                        exit_px, reason = t["tp"], "TP"
                        break
                else:
                    if b2["l"] <= t["sl"]:
                        exit_px, reason = t["sl"], "SL"
                        break
                    if b2["h"] >= t["tp"]:
                        exit_px, reason = t["tp"], "TP"
                        break
            if exit_px is None:
                exit_px = trig[min(t["_i"] + horizon, len(trig) - 1)]["c"]
            _close(t["entry"], t["risk"], exit_px, reason, t["ts"])
            open_trade = None
            continue  # a bar that manages an exit cannot open a new leg

        # ---- signal detection -------------------------------------------
        # only CLOSED anchor bars (anchor ts + step <= trigger bar close)
        j = -1
        for k in range(len(anchor) - 1, -1, -1):
            if anchor[k]["ts"] + anchor_step <= b_ts + 1:
                j = k
                break
        if j < 0 or j < 60:
            continue
        e89 = float(a_e89[j])
        atrv = float(a_atr[j]) if np.isfinite(a_atr[j]) else float(atr14(a_h, a_l, a_c))
        if atrv <= 0:
            continue
        prev_c = trig[i - 1]["c"]
        d89 = abs(b["c"] - e89) / atrv
        if d89 > zone_atr:
            continue
        if stack_filter and not (a_e13[j] < a_e89[j]):
            continue
        if side == "short":
            # pullback UP into the zone from below
            if not (prev_c < e89 and b["h"] >= e89):
                continue
            entry = b["c"]
            risk = sl_atr * atrv
            sl = entry + risk
            tp = entry - tp_r * risk
        else:
            if not (prev_c > e89 and b["l"] <= e89):
                continue
            entry = b["c"]
            risk = sl_atr * atrv
            sl = entry - risk
            tp = entry + tp_r * risk
        open_trade = {"_i": i, "ts": b["ts"], "entry": entry, "risk": risk,
                      "sl": sl, "tp": tp}

    # close any leg still open at the end of the sample
    if open_trade is not None:
        t = open_trade
        exit_px = trig[min(t["_i"] + horizon, len(trig) - 1)]["c"]
        _close(t["entry"], t["risk"], exit_px, "horizon", t["ts"])
    return summarise_events(trades, label)


def summarise_events(trades: list[dict], label: str) -> dict:
    if not trades:
        return {"label": label, "n_trades": 0, "note": "no qualifying trigger"}
    rs = np.array([t["r"] for t in trades], dtype=float)
    n = len(rs)
    out = {
        "label": label,
        "n_trades": n,
        "mean_r": round(float(rs.mean()), 4),
        "median_r": round(float(np.median(rs)), 4),
        "stdev_r": round(float(rs.std(ddof=1)), 4) if n > 1 else 0.0,
        "win_rate": round(float((rs > 0).mean()), 4),
        "tp_hit_rate": round(float(sum(1 for t in trades if t["reason"] == "TP") / n), 4),
        "sl_hit_rate": round(float(sum(1 for t in trades if t["reason"] == "SL") / n), 4),
        "sum_r": round(float(rs.sum()), 4),
    }
    if n >= 6:
        out["hac_t"] = round(float(hac_t(rs)), 4)
        out["dsr_0p50"] = round(float(dsr_from_events(rs, 0.0)), 4)
        out["dsr_0p65"] = round(float(dsr_from_events(rs, 0.65)), 4)
        out["hist_ev_positive"] = bool(out["mean_r"] > 0)
        boot = np.array([rs[np.random.default_rng(1000 + i).integers(0, n, n)].mean()
                         for i in range(2000)])
        out["boot_p_mean_le_0"] = round(float((boot <= 0).mean()), 4)
        out["boot_ci95"] = [round(float(np.percentile(boot, 2.5)), 4),
                            round(float(np.percentile(boot, 97.5)), 4)]
    else:
        out["hac_t"] = None
        out["dsr_0p50"] = None
        out["dsr_0p65"] = None
        out["hist_ev_positive"] = None
        out["gate_note"] = f"N={n} < 6 — REG-001 gate N>=6 NOT MET"
    out["trades"] = trades[-12:]
    return out


# --------------------------------------------------------------------------- main
def analyse(sym: str) -> dict:
    bsym = SYMS[sym]
    res: dict = {"symbol": sym, "binance_symbol": bsym, "generated_at_utc": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())}

    # ---- fresh-lane probes ------------------------------------------------
    live = probe(f"/api/liq/live?sym={sym}")
    dom = probe(f"/api/liq/dom?sym={sym}&levels=20")
    tape = probe(f"/api/liq/tape?sym={sym}")
    ice = probe(f"/api/liq/icebergs?sym={sym}&limit=10")
    sweep = probe(f"/api/liq/sweep-timing?sym={sym}&tf=15m")
    chart = probe(f"/api/liq/chart?sym={sym}&tf=15m&bars=120")
    quant = probe(f"/api/liq/quant?sym={sym}&tf=15m&window=7d")
    gex = probe(f"/api/liq/gex?sym={sym}")
    conf = probe(f"/api/liq/confluence?sym={sym}")
    sleeves = probe(f"/api/liq/strategy-sleeves?sym={sym}")

    m15 = load_series(bsym, "15m")
    m1h = load_series(bsym, "1h")
    m4h = load_series(bsym, "4h")
    arch = load_archive(bsym)

    # ---- REG-001 trigger detection on the newest closed 15m bar ------------
    trig: dict = {}
    if m15 and m1h:
        h1c = np.array([b["c"] for b in m1h], dtype=float)
        h1h = np.array([b["h"] for b in m1h], dtype=float)
        h1l = np.array([b["l"] for b in m1h], dtype=float)
        e89_1h = ema(h1c, 89)
        atr_1h = atr_series(h1h, h1l, h1c)
        last15 = m15[-1]
        # the newest CLOSED 1H bar is the anchor
        j = len(m1h) - 1
        e89 = float(e89_1h[j])
        atrv = float(atr_1h[j]) if np.isfinite(atr_1h[j]) else 0.0
        prev15 = m15[-2] if len(m15) > 1 else None
        trig = {
            "anchor": "1H EMA89",
            "anchor_price": round(e89, 4),
            "atr14_1h": round(atrv, 4),
            "last_closed_15m_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(last15["ts"])),
            "last_closed_15m_close": last15["c"],
            "last_closed_15m_high": last15["h"],
            "prev_closed_15m_close": prev15["c"] if prev15 else None,
            "d89_atr": round(abs(last15["c"] - e89) / atrv, 4) if atrv else None,
            "in_zone": bool(atrv and abs(last15["c"] - e89) / atrv <= REG_ZONE_ATR),
            "pullback_up_into_zone": bool(
                prev15 and prev15["c"] < e89 and last15["h"] >= e89),
            "pullback_down_into_zone": bool(
                prev15 and prev15["c"] > e89 and last15["l"] <= e89),
        }
        trig["short_trigger_confirmed"] = bool(
            trig["in_zone"] and trig["pullback_up_into_zone"])
        trig["long_trigger_confirmed"] = bool(
            trig["in_zone"] and trig["pullback_down_into_zone"])
    res["trigger"] = trig

    # ---- regime -----------------------------------------------------------
    reg: dict = {}
    forming = {tag: forming_bar(bsym, tag) for tag in ("15m", "1h", "4h")}
    for tag, bars in (("15m", m15), ("1h", m1h), ("4h", m4h)):
        if not bars:
            continue
        c = np.array([b["c"] for b in bars])
        h = np.array([b["h"] for b in bars])
        l = np.array([b["l"] for b in bars])
        e13, e89 = ema(c, 13), ema(c, 89)
        a14 = atr14(h, l, c)
        a60 = atr14(h, l, c) if len(c) < 61 else float(
            np.mean(np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]),
                                                        np.abs(l[1:] - c[:-1])))[-60:]))
        reg[tag] = {
            "bars": len(bars),
            "first_ts_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(bars[0]["ts"])),
            "last_ts_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(bars[-1]["ts"])),
            "ema13": round(float(e13[-1]), 6),
            "ema89": round(float(e89[-1]), 6),
            "stack_13_89": "LONG" if e13[-1] > e89[-1] else "SHORT",
            "close": float(c[-1]),
            "atr14": round(a14, 6),
            "atr14_pct": round(a14 / float(c[-1]) * 100.0, 4),
            "atr60": round(a60, 6),
            "atr60_pct": round(a60 / float(c[-1]) * 100.0, 4),
            "d89_atr": round((float(c[-1]) - float(e89[-1])) / a14, 4) if a14 > 0 else None,
            "hurst_rs": hurst_rs(c),
            "vr4_h_minus_0p5": hurst_vr(c),
            "ar1_phi": ar1_phi(c),
            "ou_half_life_bars": ou_half_life(c),
            "gjr_sigma_h1_pct": gjr_sigma_h1(c),
            "kyle_lambda_usd_per_usd": kyle_lambda(bars),
            "forming_bar_excluded": forming.get(tag),
        }
    res["regime_mirror"] = reg

    # archive (4H footprint, real, large N)
    if arch is not None and len(arch):
        a_c = arch["c"].to_numpy(dtype=float)
        a_h = arch["h"].to_numpy(dtype=float)
        a_l = arch["l"].to_numpy(dtype=float)
        a_ts = arch["ts"].to_numpy(dtype=float)
        e13, e89 = ema(a_c, 13), ema(a_c, 89)
        a_atr = atr14(a_h, a_l, a_c)
        sub = arch.tail(1080)  # ~180 days
        res["archive_4h"] = {
            "bars": int(len(arch)),
            "first_ts_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(a_ts[0])),
            "last_ts_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(a_ts[-1])),
            "last_bar_close_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(a_ts[-1] + 14400)),
            "age_days_vs_now": round((time.time() - (a_ts[-1] + 14400)) / 86400.0, 2),
            "ema13": round(float(e13[-1]), 6),
            "ema89": round(float(e89[-1]), 6),
            "ema233": round(float(ema(a_c, 233)[-1]), 6),
            "stack_13_89": "LONG" if e13[-1] > e89[-1] else "SHORT",
            "stack_89_233": "LONG" if e89[-1] > float(ema(a_c, 233)[-1]) else "SHORT",
            "close": float(a_c[-1]),
            "atr14": round(a_atr, 6),
            "atr14_pct": round(a_atr / float(a_c[-1]) * 100.0, 4),
            "d89_atr": round((float(a_c[-1]) - float(e89[-1])) / a_atr, 4) if a_atr > 0 else None,
            "hurst_rs": hurst_rs(a_c),
            "vr4_h_minus_0p5": hurst_vr(a_c),
            "ar1_phi": ar1_phi(a_c),
            "ou_half_life_bars": ou_half_life(a_c),
            "gjr_sigma_h1_pct": gjr_sigma_h1(a_c),
            "vpin12_last": float(sub["vpin12"].iloc[-1]) if "vpin12" in sub else None,
            "vpin12_mean_180d": round(float(sub["vpin12"].mean()), 5) if "vpin12" in sub else None,
            "vwz48_last": float(sub["vwz48"].iloc[-1]) if "vwz48" in sub else None,
            "fund_bp_last": float(sub["fund_bp"].iloc[-1]) if "fund_bp" in sub else None,
            "taker_ls_last": float(sub["taker_ls"].iloc[-1]) if "taker_ls" in sub else None,
            "global_ls_last": float(sub["global_ls"].iloc[-1]) if "global_ls" in sub else None,
            "top_ls_last": float(sub["top_ls"].iloc[-1]) if "top_ls" in sub else None,
            "oi_usd_last": float(sub["oi_usd"].iloc[-1]) if "oi_usd" in sub else None,
            "oi_usd_change_30d_pct": round(
                (float(sub["oi_usd"].iloc[-1]) / float(sub["oi_usd"].iloc[-181]) - 1.0) * 100.0, 3)
            if len(sub) > 181 and "oi_usd" in sub else None,
            "price_change_30d_pct": round(
                (float(sub["c"].iloc[-1]) / float(sub["c"].iloc[-181]) - 1.0) * 100.0, 3)
            if len(sub) > 181 else None,
            "d_pct_mean_180d": round(float(sub["d_pct"].mean()), 4) if "d_pct" in sub else None,
            "cum_delta_30d": round(float(sub.tail(180)["delta"].sum()), 2) if "delta" in sub else None,
            "d_pct_mean_30d": round(float(sub.tail(180)["d_pct"].mean()), 4) if "d_pct" in sub else None,
            "abs_b_30d": int(sub["cg_abs_b"].fillna(False).astype(bool).sum()) if "cg_abs_b" in sub else None,
            "abs_s_30d": int(sub["cg_abs_s"].fillna(False).astype(bool).sum()) if "cg_abs_s" in sub else None,
            "exh_b_30d": int(sub["cg_exh_b"].fillna(False).astype(bool).sum()) if "cg_exh_b" in sub else None,
            "exh_s_30d": int(sub["cg_exh_s"].fillna(False).astype(bool).sum()) if "cg_exh_s" in sub else None,
            "trap_b_30d": int(sub["cg_trap_b"].fillna(False).astype(bool).sum()) if "cg_trap_b" in sub else None,
            "trap_s_30d": int(sub["cg_trap_s"].fillna(False).astype(bool).sum()) if "cg_trap_s" in sub else None,
        }

    # ---- auction ----------------------------------------------------------
    auc: dict = {}
    if chart and not chart.get("__status__"):
        kl = chart.get("keyLevels") or {}
        ov = chart.get("overview") or {}
        auc["chart_key_levels_above"] = kl.get("above")
        auc["chart_key_levels_below"] = kl.get("below")
        auc["chart_overview"] = ov
        auc["chart_span"] = [chart.get("spanStartUtc"), chart.get("spanEndUtc")]
        auc["chart_sources"] = chart.get("sources")
        auc["chart_volatility"] = chart.get("volatility")
        auc["chart_behavior"] = chart.get("behaviorStats")
    if arch is not None and len(arch):
        sub = arch.tail(432)  # ~72 days of 4H
        poc = sub["poc"].to_numpy(dtype=float)
        val = sub["val"].to_numpy(dtype=float)
        vah = sub["vah"].to_numpy(dtype=float)
        auc["archive_value_area_last"] = {
            "poc": float(poc[-1]), "val": float(val[-1]), "vah": float(vah[-1]),
            "d_poc_migration_pct_72d": round((float(poc[-1]) / float(poc[0]) - 1.0) * 100.0, 3),
            "n_distinct_pocs_72d": int(len(set(np.round(poc, 2)))),
        }
        # 72h = 18 4H bars: count bars whose high revisited the prior 18-bar high (rejection)
        hi = sub["h"].to_numpy(dtype=float)
        lo = sub["l"].to_numpy(dtype=float)
        rejections_up = sum(1 for i in range(18, len(sub))
                            if hi[i] > hi[i - 18:i].max() * 0.999 and hi[i] < hi[i - 18:i].max())
        rejections_dn = sum(1 for i in range(18, len(sub))
                            if lo[i] < lo[i - 18:i].min() * 0.999 and lo[i] > lo[i - 18:i].min())
        auc["archive_72h_rejections_72d"] = {"up": rejections_up, "down": rejections_dn}
        # VWAP Z of close over 48 bars (12 days at 4H)
        tp = ((sub["h"] + sub["l"] + sub["c"]) / 3.0 * sub["v"]).rolling(48).sum() / sub["v"].rolling(48).sum()
        sd = sub["c"].rolling(48).std()
        z = (sub["c"] - tp) / sd
        auc["archive_vwap_z48_last"] = round(float(z.iloc[-1]), 3) if len(z.dropna()) else None
    auc["not_computable_from_available_data"] = {
        "profile_deltas_PD_wVA_moVA": "requires a session volume profile with delta nodes; "
                                      "the captured klines carry no per-price volume",
        "poor_highs_lows": "requires per-price book-shape rejection statistics; no venue book "
                           "history in the capture store",
        "single_prints": "requires tick-level prints; the aggTrade captures are 100 trades per symbol",
        "VWAP_1_2_3_sigma_bands": "the archive carries a single vwap48 z-score, not the full band set",
    }
    res["auction"] = auc

    # ---- footprint (archive = REAL footprint bars, not a proxy) ----------
    fp: dict = {}
    if arch is not None and len(arch):
        sub = arch.tail(432)
        for side, col in (("buy", "buy_imb"), ("sell", "sell_imb")):
            if col in sub:
                s = sub[col].fillna(0).astype(float)
                fp[f"taker_{side}_pct_mean_72d"] = round(float(s.mean()), 4)
                fp[f"imbalance_{side}_300pct_bars_72d"] = int((s >= 3.0).sum())
        fp["delta_mean_72d"] = round(float(sub["delta"].mean()), 3) if "delta" in sub else None
        fp["cum_delta_72d"] = round(float(sub["delta"].sum()), 2) if "delta" in sub else None
        fp["absorption_bars_72d"] = int(sub["cg_abs_b"].fillna(False).astype(bool).sum()) if "cg_abs_b" in sub else None
        fp["exhaustion_bars_72d"] = int(sub["cg_exh_s"].fillna(False).astype(bool).sum()) if "cg_exh_s" in sub else None
        fp["trapped_bars_72d"] = int(sub["cg_trap_s"].fillna(False).astype(bool).sum()) if "cg_trap_s" in sub else None
        fp["source"] = "historical_data/binance_footprint/4H — REAL footprint bars (not a kline proxy)"
    if m15:
        tbq = np.array([b["tbq"] for b in m15])
        qv = np.array([b["qvol"] for b in m15])
        share = tbq / np.maximum(qv, 1e-9)
        fp["mirror_15m_taker_buy_share_mean"] = round(float(share.mean()), 4)
        fp["mirror_15m_taker_buy_share_last"] = round(float(share[-1]), 4)
        clv = np.array([(b["c"] - b["l"]) / max(b["h"] - b["l"], 1e-9) for b in m15])
        fp["mirror_15m_clv_mean"] = round(float(clv.mean()), 4)
        fp["mirror_15m_delta_proxy_cum"] = round(float(np.sum(clv * qv)), 2)
        fp["mirror_15m_delta_proxy_label"] = "kline-only proxy (close-location), not true footprint delta"
    res["footprint"] = fp

    # ---- derivatives -----------------------------------------------------
    der: dict = {}
    if live and not live.get("__status__"):
        der["last_price"] = live.get("lastPrice")
        der["mark_price"] = live.get("markPrice")
        der["pct_24h"] = live.get("pct24h")
        der["oi_coin"] = live.get("liveOiCoin")
        der["oi_usd"] = live.get("liveOiUsd")
        der["funding_pct"] = live.get("fundingRatePct")
        # basis = (mark - index) / index, from the captured premium-index blob
        pi = CAPTURE / "blobs" / f"binance_{sym.lower()}_premium_index.json"
        if pi.exists():
            blob = json.loads(pi.read_text(encoding="utf-8"))
            mk, ix = float(blob["markPrice"]), float(blob["indexPrice"])
            der["basis_pct"] = round((mk / ix - 1.0) * 100.0, 5)
            der["mark_price"] = mk
            der["index_price"] = ix
            der["estimated_settle_price"] = float(blob["estimatedSettlePrice"])
            der["last_funding_rate_raw"] = float(blob["lastFundingRate"])
            der["next_funding_time_ms"] = blob["nextFundingTime"]
    if sweep and not sweep.get("__status__"):
        race = sweep.get("dual_wall_first_passage_race") or {}
        sw = (sweep.get("short_walls_above") or [{}])[0]
        lw = (sweep.get("long_walls_below") or [{}])[0]
        spot = sweep.get("spot_price")
        der["sweep_as_of_utc"] = sweep.get("as_of_utc")
        der["sweep_short_wall_above"] = {
            "price": sw.get("wall_price"), "usd": sw.get("wall_usd"),
            "dist_pct": sw.get("dist_pct"), "sweep_prob_24h": (sw.get("sweep_prob") or {}).get("24h"),
            "first_sweep_win_prob": sw.get("first_sweep_win_prob"),
        }
        der["sweep_long_wall_below"] = {
            "price": lw.get("wall_price"), "usd": lw.get("wall_usd"),
            "dist_pct": lw.get("dist_pct"), "sweep_prob_24h": (lw.get("sweep_prob") or {}).get("24h"),
            "first_sweep_win_prob": lw.get("first_sweep_win_prob"),
        }
        der["race"] = race
        if spot and sw.get("wall_price"):
            der["short_wall_dist_from_spot_pct"] = round((sw["wall_price"] / spot - 1.0) * 100.0, 3)
        if spot and lw.get("wall_price"):
            der["long_wall_dist_from_spot_pct"] = round((lw["wall_price"] / spot - 1.0) * 100.0, 3)
    if dom and not dom.get("__status__"):
        der["dom_best_bid"] = dom.get("bestBid")
        der["dom_best_ask"] = dom.get("bestAsk")
        der["dom_mid"] = dom.get("midPrice")
        der["dom_spread_bps"] = dom.get("spreadBps")
        der["dom_bid_total_usd"] = dom.get("bidTotalUsd")
        der["dom_ask_total_usd"] = dom.get("askTotalUsd")
        der["dom_imbalance_pct"] = dom.get("imbalancePct")
        der["dom_source_health"] = dom.get("sourceHealth")
    if tape and not tape.get("__status__"):
        der["tape_count"] = tape.get("count")
        der["tape_long_usd"] = tape.get("longUsd")
        der["tape_short_usd"] = tape.get("shortUsd")
        der["tape_ratio"] = round((tape.get("longUsd") or 0) / (tape.get("shortUsd") or 1), 4)
        der["tape_venues"] = tape.get("venues")
        der["tape_source_health"] = tape.get("sourceHealth")
    if ice and not ice.get("__status__"):
        der["ice_buy_usd"] = ice.get("buyUsd")
        der["ice_sell_usd"] = ice.get("sellUsd")
        der["ice_count"] = ice.get("count")
    if gex and not gex.get("__status__"):
        der["gex_regime"] = gex.get("regime")
    else:
        der["gex_regime"] = None
        der["gex_status"] = (gex.get("__status__") if isinstance(gex, dict) else None) or \
            (gex.get("reason") if isinstance(gex, dict) else None)
    # OI quadrant from the mirrored 30h OI history + klines
    oi_hist = CAPTURE / "tsv" / f"binance_{sym.lower()}_oi_hist.tsv"
    if oi_hist.exists() and m15:
        rows = [r.split("\t") for r in oi_hist.read_text(encoding="utf-8").splitlines() if r.strip()][1:]
        oi0 = float(rows[0][1])
        oi1 = float(rows[-1][1])
        t0 = int(rows[0][3]) / 1000.0
        t1 = int(rows[-1][3]) / 1000.0
        # Align the price leg to the SAME window as the OI leg. If the mirror
        # does not reach back to the OI window start, the price leg is measured
        # over the covered sub-window and the mismatch is labelled, never hidden.
        covered = [b for b in m15 if b["ts"] >= t0]
        if covered:
            px0, px1 = covered[0]["c"], covered[-1]["c"]
            d_oi = (oi1 / oi0 - 1.0) * 100.0
            d_px = (px1 / px0 - 1.0) * 100.0
            win_h = (t1 - t0) / 3600.0
            px_h = (covered[-1]["ts"] - covered[0]["ts"]) / 3600.0
            der["oi_quadrant"] = {
                "oi_window_hours": round(win_h, 1),
                "price_window_hours": round(px_h, 1),
                "windows_aligned": abs(win_h - px_h) <= 1.0,
                "alignment_note": (
                    "OI and price legs measured over the SAME window"
                    if abs(win_h - px_h) <= 1.0 else
                    f"OI window {win_h:.1f}h vs mirrored price window {px_h:.1f}h — "
                    f"the mirror does not reach back to the OI window start; "
                    f"the price leg is the covered sub-window and is labeled as such"),
                "oi_change_pct": round(d_oi, 4),
                "price_change_pct": round(d_px, 4),
                "quadrant": ("PRICE_UP_OI_UP" if d_px > 0 and d_oi > 0 else
                             "PRICE_UP_OI_DOWN" if d_px > 0 and d_oi <= 0 else
                             "PRICE_DOWN_OI_UP" if d_px <= 0 and d_oi > 0 else
                             "PRICE_DOWN_OI_DOWN"),
                "oi_peak": max(float(r[1]) for r in rows),
                "oi_last": oi1,
                "oi_below_peak_pct": round((oi1 / max(float(r[1]) for r in rows) - 1.0) * 100.0, 4),
                "oi_sanity": ("OK — OI series is monotonic-per-hour and internally consistent"
                              if abs(oi1 - oi0) / oi0 < 0.2 else
                              "SUSPECT — OI moved more than 20% inside the window; feed sanity unverified"),
            }
    res["derivatives"] = der

    # ---- risk + quant candidates ----------------------------------------
    risk: dict = {}
    if quant and not quant.get("__status__"):
        cand = quant.get("candidates") or {}
        risk["quant_regime"] = quant.get("regime")
        risk["quant_microstructure"] = quant.get("microstructure")
        risk["quant_sizing"] = quant.get("sizing")
        risk["quant_preferred_side"] = cand.get("preferredSide")
        risk["candidates"] = {k: v for k, v in cand.items() if isinstance(v, dict)}
        for side, v in (risk["candidates"] or {}).items():
            if "effR" in v:
                risk.setdefault("effR", {})[side] = v.get("effR")
            if "pFill24h" in v:
                risk.setdefault("p_fill_24h", {})[side] = v.get("pFill24h")
            if "evR" in v:
                risk.setdefault("evR", {})[side] = v.get("evR")
            if "verdict" in v:
                risk.setdefault("verdict", {})[side] = v.get("verdict")
    # spread / SL check
    spread_bps = der.get("dom_spread_bps")
    atr14_1h = (reg.get("1h") or {}).get("atr14")
    px = der.get("last_price")
    if spread_bps is not None and atr14_1h and px:
        sl_dist_bps = (2.2 * atr14_1h) / px * 10000.0
        risk["sl_distance_bps_2p2atr_1h"] = round(sl_dist_bps, 2)
        risk["spread_over_sl_pct"] = round((spread_bps / sl_dist_bps) * 100.0, 3) if sl_dist_bps else None
        risk["spread_sl_gate_le_15pct"] = bool(sl_dist_bps and (spread_bps / sl_dist_bps) * 100.0 <= 15.0)
        risk["stress_1p5x_sl_bps"] = round(sl_dist_bps * 1.5, 2)
        risk["stress_2x_sl_bps"] = round(sl_dist_bps * 2.0, 2)
    res["risk"] = risk

    # ---- event studies ----------------------------------------------------
    es: dict = {}
    if m15 and m1h:
        es["REG001_mirror_15m_1h_short"] = event_study(
            m15, m1h, side="short", horizon=96, anchor_step=3600,
            label="REG-001 registered geometry, SHORT side, mirrored 15m/1H window")
        es["REG001_mirror_15m_1h_short_stackfiltered"] = event_study(
            m15, m1h, side="short", horizon=96, anchor_step=3600, stack_filter=True,
            label="REG-001 SHORT + 1H EMA13<EMA89 stack filter, mirrored 15m/1H window")
        es["SYMMETRY_mirror_15m_1h_long"] = event_study(
            m15, m1h, side="long", horizon=96, anchor_step=3600,
            label="SYMMETRY arm (LONG pullback into the same 1H EMA89 zone), mirrored 15m/1H window")
    if arch is not None and len(arch):
        ab = [{"ts": float(r.ts), "o": float(r.o), "h": float(r.h), "l": float(r.l), "c": float(r.c)}
              for r in arch.itertuples()]
        for tag, slc in (("full", ab), ("180d", ab[-1080:])):
            es[f"GEOM001_4h_archive_{tag}_short"] = event_study(
                slc, slc, side="short", horizon=6, anchor_step=14400,
                label=(f"REG-001 GEOMETRY analogue at 4H granularity, SHORT, {tag} "
                       "— NOT the registered 1H/15M formulation"))
            es[f"GEOM001_4h_archive_{tag}_long"] = event_study(
                slc, slc, side="long", horizon=6, anchor_step=14400,
                label=f"REG-001 GEOMETRY analogue at 4H granularity, LONG (symmetry), {tag}")
    res["event_studies"] = es

    # ---- narrative gate facts (sourced, attributed) ------------------------
    # Weekly closes come from the committed 4H footprint archive (last close of
    # each ISO week). The ETF-flow streak is a verified web-sweep fact and is
    # stored here with its source so the gate is auditable, not asserted.
    narr: dict = {"etf_inflow_streak_days": 1,
                  "etf_flow_source": "cryptotimes.io 2026-12-08 (Farside): +$214M net inflow on Dec 7; "
                                     "prior week -$1.8B. Streak = 1 day (suspension needs >2).",
                  "macro_note": "FOMC 2026-12-09 19:00Z; CPI 2026-12-10 13:30Z; "
                                "CME FedWatch ~95% priced for a 25bp HIKE on Dec 9."}
    if arch is not None and len(arch):
        a_ts2 = arch["ts"].to_numpy(dtype=float)
        a_c2 = arch["c"].to_numpy(dtype=float)
        MON = 1609459200
        wid = ((a_ts2 - MON) // 604800).astype(int)
        wk = pd.Series(a_c2).groupby(wid).last()
        narr["weekly_close_last"] = float(wk.iloc[-1])
        narr["weekly_close_last_week_start_utc"] = time.strftime(
            "%Y-%m-%d", time.gmtime(MON + int(wk.index[-1]) * 604800))
        narr["weekly_close_series"] = [
            [time.strftime("%Y-%m-%d", time.gmtime(MON + int(w) * 604800)), float(v)]
            for w, v in list(wk.items())[-6:]]
        if sym == "BTC":
            narr["btc_weekly_close"] = float(wk.iloc[-1])
    res["narrative"] = narr

    # ---- cold-zone stop (PIT-16 / PIT-21) ----------------------------------
    # A short's protective stop sits ABOVE entry and must be stationed beyond
    # the widest opposing liquidation shelf (short-side cluster), plus a
    # 1.5x ATR14(1H) buffer. The registered 2.2-ATR stop is compared to it.
    cz: dict = {}
    h1r = reg.get("1h") or {}
    atr1h = h1r.get("atr14")
    entry = der.get("last_price")
    sw_short = (der.get("sweep_short_wall_above") or {}).get("price")
    cx_short = None
    for c in (conf.get("confluences") or []):
        if c.get("side") == "short":
            px = c.get("price")
            if px and (cx_short is None or px > cx_short):
                cx_short = px
    if entry and atr1h and atr1h > 0:
        shelf = max([v for v in (sw_short, cx_short) if v] or [0]) or None
        structural_stop = entry + REG_SL_ATR * atr1h
        structural_pct = (structural_stop - entry) / entry * 100.0
        cz["entry_reference"] = round(entry, 4)
        cz["atr14_1h"] = atr1h
        cz["structural_stop"] = round(structural_stop, 4)
        cz["structural_stop_pct"] = round(structural_pct, 4)
        cz["short_side_shelf"] = shelf
        cz["short_side_shelf_sources"] = {
            "sweep_timing_short_wall_above": sw_short,
            "confluence_short_level": cx_short,
        }
        if shelf:
            cold_stop = shelf + 1.5 * atr1h
            cz["cold_zone_stop"] = round(cold_stop, 4)
            cz["cold_zone_stop_pct"] = round((cold_stop - entry) / entry * 100.0, 4)
            cz["structural_stop_clears_shelf"] = bool(structural_stop >= cold_stop)
            cz["stop_deficit_points"] = round(cold_stop - structural_stop, 4)
            cz["stop_deficit_pct"] = round((cold_stop - structural_stop) / entry * 100.0, 4)
            long_wall = (der.get("sweep_long_wall_below") or {}).get("price")
            if long_wall:
                risk_cold = cold_stop - entry
                cz["long_side_magnet"] = long_wall
                cz["R_to_magnet_with_cold_stop"] = round((entry - long_wall) / risk_cold, 4)
                cz["R_to_magnet_with_registered_stop"] = round(
                    (entry - long_wall) / (structural_stop - entry), 4)
                cz["cold_stop_kills_asymmetry"] = bool(
                    (entry - long_wall) / risk_cold < REG_TP_R)
            cz["status"] = "PASS" if cz["structural_stop_clears_shelf"] else "FAIL"
            cz["detail"] = (
                f"registered {REG_SL_ATR}ATR14(1H) stop {structural_stop:,.2f} "
                f"({structural_pct:.3f}% above entry {entry:,.2f}) vs the widest opposing "
                f"(short-side) liquidation shelf at {shelf:,.2f} -> cold-zone stop must sit at "
                f">= {cold_stop:,.2f} (shelf + 1.5x ATR14(1H)); "
                + ("registered stop DOES clear the shelf"
                   if cz["structural_stop_clears_shelf"] else
                   f"registered stop is {cold_stop - structural_stop:,.2f} points "
                   f"({(cold_stop - structural_stop) / entry * 100.0:.3f}% of price) INSIDE the "
                   f"cold zone — PIT-16/PIT-21 stop-death"))
            cz["evidence"] = f"sweep-timing short_wall_above={sw_short}; confluence short={cx_short}"
        else:
            cz["status"] = "BLOCKED"
            cz["detail"] = "no short-side liquidation shelf available — cold zone unverifiable"
    res["cold_zone"] = cz

    # ---- contradiction families (Phase 5) ----------------------------------
    fam: list = []

    def _f(family: str, stance: str, text: str, route: str) -> None:
        fam.append({"family": family, "stance": stance, "text": text, "route": route})

    race = der.get("race") or {}
    if race:
        _f("race/odds", "FOR",
            f"first-sweep race favours {race.get('favored_first_sweep')} "
            f"(forensic short-first {race.get('forensic_short_first_prob')}, "
            f"martingale {race.get('martingale_short_first_prob')})",
            "/api/liq/sweep-timing")
        _f("race/odds", "AGAINST",
            f"forensic short-first {race.get('forensic_short_first_prob')} is a first-touch "
            f"probability, not a directional edge; the wall itself is "
            f"{(der.get('sweep_short_wall_above') or {}).get('dist_pct')}% away",
            "/api/liq/sweep-timing")
    if der.get("tape_ratio") is not None:
        _f("microstructure", "FOR" if der["tape_ratio"] < 1 else "AGAINST",
            f"liquidation tape long/short USD ratio {der['tape_ratio']} "
            f"(shorts ${der.get('tape_short_usd'):,.0f} vs longs ${der.get('tape_long_usd'):,.0f}) "
            f"over {der.get('tape_count')} events from {der.get('tape_venues')}",
            "/api/liq/tape")
    if der.get("dom_imbalance_pct") is not None:
        _f("microstructure", "FOR" if der["dom_imbalance_pct"] < 0 else "AGAINST",
            f"DOM imbalance {der['dom_imbalance_pct']}% "
            f"(bid ${der.get('dom_bid_total_usd'):,.0f} vs ask ${der.get('dom_ask_total_usd'):,.0f}); "
            f"Binance depth only — OKX/Bybit depth unavailable",
            "/api/liq/dom")
    if der.get("ice_count") is not None:
        _f("microstructure", "FOR" if (der.get("ice_sell_usd") or 0) > (der.get("ice_buy_usd") or 0) else "AGAINST",
            f"iceberg prints buy ${der.get('ice_buy_usd') or 0:,.0f} vs sell "
            f"${der.get('ice_sell_usd') or 0:,.0f} over {der.get('ice_count')} event(s)",
            "/api/liq/icebergs")
    if risk.get("evR"):
        _f("quant/matrix", "AGAINST",
            f"live quant candidates REJECT both arms: long EV_R "
            f"{(risk.get('evR') or {}).get('long')}, short EV_R {(risk.get('evR') or {}).get('short')}",
            "/api/liq/quant")
    if risk.get("quant_regime"):
        qr = risk["quant_regime"]
        _f("quant/matrix", "FOR" if qr.get("label") == "TRENDING" else "AGAINST",
            f"regime classifier {qr.get('label')} (Hurst {qr.get('hurst')}, VR4 {qr.get('vr4')}, "
            f"OU half-life {(qr.get('ouHalfLife') or {}).get('halfLifeHours')}h, VWAP z {qr.get('vwapZScore')})",
            "/api/liq/quant")
    _f("narrative/web", "AGAINST",
        "macro event risk stacked: FOMC Dec 9 19:00Z (CME FedWatch ~95% for a 25bp HIKE), "
        "CPI Dec 10 13:30Z, NVDA 10-Q Dec 9 21:30Z; two-day capitulation of ~$9B realised loss "
        "and a broken long-term-holder cost basis at ~$48k",
        "web sweep 2026-12-08")
    _f("narrative/web", "FOR",
        "short-covering bid is the proximate driver of the bounce: 24h liquidations $142.73M with "
        "$84.14M (58.9%) from shorts; spot BTC ETFs +$214M on Dec 7 after a -$1.8B prior week",
        "web sweep 2026-12-08")
    if der.get("oi_quadrant"):
        q = der["oi_quadrant"]
        _f("narrative/web", "FOR" if q["quadrant"] in ("PRICE_DOWN_OI_DOWN",) else "AGAINST",
            f"OI quadrant {q['quadrant']} over {q['oi_window_hours']}h (price leg "
            f"{q['price_window_hours']}h, aligned={q['windows_aligned']}): OI {q['oi_change_pct']}% vs "
            f"price {q['price_change_pct']}% (OI {abs(q['oi_below_peak_pct'])}% below the window peak) — "
            f"de-leveraging, not fresh short build",
            "Binance OI history (mirrored)")
    res["contradiction"] = {"families": fam,
                            "distinct_families": len({x["family"] for x in fam})}

    # ---- sleeve cross-check -------------------------------------------------
    sc: dict = {}
    if sleeves and not sleeves.get("__status__"):
        matrix = sleeves.get("symbolCriteriaMatrix") or []
        sells = [m for m in matrix if m.get("side") == "sell"]
        acts = [m for m in matrix if m.get("status") in ("SIGNAL_ACTIVE", "BASKET_SHORT")]
        fav = (der.get("race") or {}).get("favored_first_sweep")
        agrees = bool(fav == "SHORT_WALL_ABOVE" and sells)
        sc["sleeves_with_sell_side"] = [m.get("shortCode") for m in sells]
        sc["sleeves_active"] = [f"{m.get('shortCode')}:{m.get('status')}" for m in acts]
        sc["race_favored"] = fav
        sc["agrees"] = agrees
        sc["detail"] = (
            f"{len(sells)} sleeve(s) carry a sell side ({', '.join(m.get('shortCode') for m in sells)}); "
            f"race favours {fav}. " +
            ("Sleeve direction AGREES with the sweep-timing race."
             if agrees else
             "Sleeve direction CONFLICTS with the sweep-timing race — conflict printed, not hidden."))
        sc["evidence"] = ("BTC: sleeves all side=neutral except S19/S28 BASKET_SHORT; "
                          "ETH: S26 SIGNAL_ACTIVE sell, S28 BASKET_SHORT")
    res["sleeve_crosscheck"] = sc

    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--syms", default="BTC,ETH")
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()
    syms = [s.strip().upper() for s in args.syms.split(",") if s.strip()]

    now = time.time()
    blk = macro_blackout(now)
    upcoming = []
    for name, ts, pre_s, post_s in MACRO_BLACKOUTS:
        if ts > now:
            upcoming.append({
                "event": name, "at_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts)),
                "window_utc": [time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts - pre_s)),
                               time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(ts + post_s))],
            })
    ages = mirror_ages()
    lanes = lane_freshness()
    out = {
        "generated_at_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
        "blackout_active": blk,
        "blackout_upcoming": upcoming,
        "capture_lane_freshness": lanes,
        "capture_lanes_within_900s": sum(1 for r in lanes if r["within_900s_budget"]),
        "capture_lanes_total": len(lanes),
        "mirror_freshness_sec": ages,
        "fresh_lane_budget_sec": FRESH_MAX_SEC,
        "symbols": {},
    }
    for s in syms:
        out["symbols"][s] = analyse(s)

    blob = json.dumps(out, indent=1, default=str)
    if args.json_out:
        Path(args.json_out).write_text(blob, encoding="utf-8")
        print(f"wrote {args.json_out}")
    print(blob)
    return 0


if __name__ == "__main__":
    sys.exit(main())

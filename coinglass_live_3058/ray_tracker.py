"""1D Naked Unbreached Liquidation Ray Tracker & Touch Alert Engine for :3058.

Exact parity with `scripts/coinglass_legend_1d_naked_lines.js`:
  - Completed UTC 1D candles built from 4H cache (`research/_hf_cache_407.pkl` `c4`)
    plus live Binance `fapi` completed 1D close breach-checking.
  - `detectMode=0` (`Rank% >= 72% OR posmed_Z >= 1.25`), `dom >= 1.50`, `lookbackDays=60`,
    `minWarmupDays=10`, `minAgeDays=2`, `breachMode=0` (1D close breach), `maxPerSide=4`,
    `dedupPct=0.35%`, `maxDistPct=35%`.
  - Evaluates all active CFT/BrightFunded assets in `:3058` using live `engine` prices
    and emits deduplicated touch/cross alerts for browser Web Audio sound alerts.
  - Strictly read-only relative to broker execution & `cg3058.db` (alerts stored in
    `data/runtime/ray_alerts.json` atomically).
"""
from __future__ import annotations

import concurrent.futures
import datetime
import json
import math
import os
import pickle
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CACHE_PATH = REPO_ROOT / "research" / "_hf_cache_407.pkl"
DEFAULT_ALERTS_PATH = Path(__file__).resolve().parent / "data" / "runtime" / "ray_alerts.json"

# Exact Legend `Day_Pivot_Levels` defaults
LOOKBACK_DAYS = 60
MIN_WARMUP_DAYS = 10
MIN_RANK_PCT = 72.0
MIN_LIQ_Z = 1.25
MIN_DOM_RATIO = 1.50
MIN_AGE_DAYS = 2
MAX_PER_SIDE = 4
MAX_DIST_PCT = 35.0
DEDUP_PCT = 0.35

# Commodities in :3058 (checked via :3058 price/ATR; no Binance USDT-M perp for breach fetch)
COMM_SYMS = frozenset({"BZ", "CL", "NATGAS", "XAG", "XAU", "XPD", "XPT"})


def posmed_z(raw: np.ndarray, idx: int, win: int = LOOKBACK_DAYS, min_w: int = MIN_WARMUP_DAYS) -> float:
    """Exact parity with `calcZ` in `coinglass_legend_1d_naked_lines.js`."""
    if idx < min_w:
        return float("nan")
    st = max(0, idx - win)
    seg = raw[st:idx]
    hc = 0
    pos: list[float] = []
    for v in seg:
        fv = float(v)
        if math.isfinite(fv) and fv >= 0.0:
            hc += 1
            if fv > 0.0:
                pos.append(fv)
    if hc < min_w or len(pos) < min(10, min_w):
        return float("nan")
    pos.sort()
    pm = len(pos) >> 1
    med = pos[pm] if (len(pos) & 1) else 0.5 * (pos[pm - 1] + pos[pm])
    inv_s = 1.0 / max(1.0, med)
    s1 = 0.0
    s2 = 0.0
    for pv in pos:
        y = math.log1p(pv * inv_s)
        s1 += y
        s2 += y * y
    mu = s1 / hc
    vr = s2 / hc - mu * mu
    sd = max(0.15, math.sqrt(vr if vr > 0.0 else 0.0))
    return (math.log1p(float(raw[idx]) * inv_s) - mu) / sd


def calc_rank_pct(y: np.ndarray, idx: int, win: int = LOOKBACK_DAYS, min_w: int = MIN_WARMUP_DAYS) -> float:
    if idx < min_w:
        return float("nan")
    st = max(0, idx - win)
    seg = y[st:idx]
    if len(seg) == 0:
        return float("nan")
    return float(np.sum(seg <= y[idx])) / len(seg) * 100.0


def compute_1d_naked_rays(
    dk_arr: np.ndarray,
    hi_arr: np.ndarray,
    lo_arr: np.ndarray,
    cl_arr: np.ndarray,
    llq_arr: np.ndarray,
    slq_arr: np.ndarray,
    *,
    now_dk: int | None = None,
    min_age_days: int = MIN_AGE_DAYS,
    lookback_days: int = LOOKBACK_DAYS,
    min_warmup_days: int = MIN_WARMUP_DAYS,
    min_rank_pct: float = MIN_RANK_PCT,
    min_liq_z: float = MIN_LIQ_Z,
    min_dom_ratio: float = MIN_DOM_RATIO,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build unbreached 1D Resistance (L-Liq High) & Support (S-Liq Low) rays from daily arrays."""
    d_len = len(dk_arr)
    if d_len < min_warmup_days + 2:
        return [], []
    if now_dk is None:
        now_dk = int(dk_arr[-1]) + 86400

    raw_l = np.nan_to_num(np.asarray(llq_arr, dtype=np.float64), nan=0.0)
    raw_s = np.nan_to_num(np.asarray(slq_arr, dtype=np.float64), nan=0.0)
    y_l = np.log1p(np.maximum(0.0, raw_l))
    y_s = np.log1p(np.maximum(0.0, raw_s))

    res_lvls: list[dict[str, Any]] = []
    sup_lvls: list[dict[str, Any]] = []
    for i in range(d_len):
        dk_i = int(dk_arr[i])
        hi_i = float(hi_arr[i])
        lo_i = float(lo_arr[i])
        cl_i = float(cl_arr[i])

        next_res = []
        for o in res_lvls:
            if cl_i <= o["lvl"]:
                if hi_i >= o["lvl"]:
                    o["tested"] = True
                next_res.append(o)
        res_lvls = next_res

        next_sup = []
        for o in sup_lvls:
            if cl_i >= o["lvl"]:
                if lo_i <= o["lvl"]:
                    o["tested"] = True
                next_sup.append(o)
        sup_lvls = next_sup

        if (now_dk - dk_i) < min_age_days * 86400:
            continue

        day_str = datetime.datetime.fromtimestamp(dk_i, tz=datetime.timezone.utc).strftime("%m-%d")
        if raw_l[i] > 0.0 and raw_l[i] >= raw_s[i] * min_dom_ratio:
            rk_l = calc_rank_pct(y_l, i, lookback_days, min_warmup_days)
            z_l = posmed_z(raw_l, i, lookback_days, min_warmup_days)
            if (math.isfinite(rk_l) and rk_l >= min_rank_pct) or (math.isfinite(z_l) and z_l >= min_liq_z):
                dom_l = round(float(raw_l[i] / raw_s[i]), 2) if raw_s[i] > 0.0 else None
                res_lvls.append({
                    "lvl": hi_i, "dk": dk_i, "day": day_str, "tested": False,
                    "rk": round(rk_l, 1) if math.isfinite(rk_l) else None,
                    "z": round(z_l, 2) if math.isfinite(z_l) else None,
                    "dom": dom_l,
                })

        if raw_s[i] > 0.0 and raw_s[i] >= raw_l[i] * min_dom_ratio:
            rk_s = calc_rank_pct(y_s, i, lookback_days, min_warmup_days)
            z_s = posmed_z(raw_s, i, lookback_days, min_warmup_days)
            if (math.isfinite(rk_s) and rk_s >= min_rank_pct) or (math.isfinite(z_s) and z_s >= min_liq_z):
                dom_s = round(float(raw_s[i] / raw_l[i]), 2) if raw_l[i] > 0.0 else None
                sup_lvls.append({
                    "lvl": lo_i, "dk": dk_i, "day": day_str, "tested": False,
                    "rk": round(rk_s, 1) if math.isfinite(rk_s) else None,
                    "z": round(z_s, 2) if math.isfinite(z_s) else None,
                    "dom": dom_s,
                })

    return res_lvls, sup_lvls


def pick_clean_rays(
    lvls: list[dict[str, Any]],
    px: float,
    want_above: bool,
    *,
    side_px: float | None = None,
) -> list[dict[str, Any]]:
    ref = float(side_px) if (side_px is not None and float(side_px) > 0.0) else float(px or 0.0)
    if ref <= 0.0:
        return []
    max_frac = MAX_DIST_PCT / 100.0
    dedup_frac = DEDUP_PCT / 100.0
    filt = [
        o for o in lvls
        if abs(o["lvl"] - ref) / ref <= max_frac
        and (o["lvl"] >= ref if want_above else o["lvl"] <= ref)
    ]
    filt.sort(key=lambda o: abs(o["lvl"] - ref))
    out: list[dict[str, Any]] = []
    for cand in filt:
        match_idx = -1
        for idx, cur in enumerate(out):
            if abs(cur["lvl"] - cand["lvl"]) / max(cand["lvl"], 1e-12) < dedup_frac:
                match_idx = idx
                break
        if match_idx >= 0:
            cur = out[match_idx]
            cand_dk = int(cand.get("dk", 0) or 0)
            cur_dk = int(cur.get("dk", 0) or 0)
            better = (
                (cand["lvl"] > cur["lvl"] or (cand["lvl"] == cur["lvl"] and cand_dk < cur_dk))
                if want_above
                else (cand["lvl"] < cur["lvl"] or (cand["lvl"] == cur["lvl"] and cand_dk < cur_dk))
            )
            if better:
                out[match_idx] = cand
        elif len(out) < MAX_PER_SIDE:
            out.append(cand)
    return out


class RayTracker:
    """Tracks 1D Naked Rays across active `:3058` assets and emits deduplicated touch alerts."""

    def __init__(
        self,
        engine: Any,
        *,
        cache_path: Path = DEFAULT_CACHE_PATH,
        alerts_path: Path = DEFAULT_ALERTS_PATH,
        touch_pct: float = 0.25,
        near_pct: float = 1.00,
        reset_pct: float = 0.60,
        cooldown_sec: float = 1800.0,
        refresh_sec: float = 900.0,
        max_alerts: int = 50,
    ) -> None:
        self.engine = engine
        self.cache_path = Path(cache_path)
        self.alerts_path = Path(alerts_path)
        self.touch_pct = float(touch_pct)
        self.near_pct = float(near_pct)
        self.reset_pct = float(reset_pct)
        self.cooldown_sec = float(cooldown_sec)
        self.refresh_sec = float(refresh_sec)
        self.max_alerts = int(max_alerts)

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._refresh_evt = threading.Event()
        self._thread: threading.Thread | None = None

        self._ready = False
        self._loading = False
        self._last_error: str | None = None
        self._updated_utc: str | None = None
        self._cache_last_day: str | None = None
        self._rays: dict[str, dict[str, Any]] = {}
        self._prev_px: dict[str, float] = {}
        self._cooldowns: dict[tuple[str, str, str], float] = {}
        self._armed_outside: dict[tuple[str, str, str], bool] = {}

        self._seq = 0
        self._alerts: list[dict[str, Any]] = []
        self._load_alerts()

    def _load_alerts(self) -> None:
        try:
            if self.alerts_path.exists():
                raw = json.loads(self.alerts_path.read_text(encoding="utf-8"))
                self._seq = int(raw.get("seq") or 0)
                alerts = raw.get("alerts") or []
                if isinstance(alerts, list):
                    self._alerts = alerts[: self.max_alerts]
        except Exception:
            self._seq = 0
            self._alerts = []

    def _save_alerts(self) -> None:
        try:
            self.alerts_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.alerts_path.with_suffix(".tmp")
            payload = {"seq": self._seq, "alerts": self._alerts[: self.max_alerts]}
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, self.alerts_path)
        except Exception:
            return

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="ray-tracker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._refresh_evt.set()
        if self._thread:
            self._thread.join(timeout=3.0)

    def request_refresh(self) -> None:
        self._refresh_evt.set()

    def _loop(self) -> None:
        last_refresh = 0.0
        while not self._stop.is_set():
            now = time.time()
            if self._refresh_evt.is_set() or (now - last_refresh) >= self.refresh_sec:
                self._refresh_evt.clear()
                self._rebuild_rays()
                last_refresh = time.time()
            try:
                self.evaluate_live_prices()
            except Exception as exc:
                with self._lock:
                    self._last_error = f"eval:{exc}"
            self._stop.wait(timeout=3.0)

    def _active_syms(self) -> list[str]:
        try:
            st = self.engine.status_payload()
            syms = [str(a.get("sym") or "").upper() for a in (st.get("assets") or []) if a.get("sym")]
            if syms:
                return sorted(set(syms))
        except Exception:
            pass
        return sorted(str(s).upper() for s in (getattr(self.engine, "assets", []) or []))

    def _fetch_binance_closed_1d(self, sym: str) -> list[tuple[int, float, float, float]]:
        url = f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}USDT&interval=1d&limit=15"
        rows = json.loads(urllib.request.urlopen(url, timeout=8).read())
        return [(int(r[0] // 1000), float(r[2]), float(r[3]), float(r[4])) for r in rows[:-1]]

    def _rebuild_rays(self) -> None:
        with self._lock:
            self._loading = True
        try:
            if not self.cache_path.exists():
                with self._lock:
                    self._last_error = f"missing_cache:{self.cache_path.name}"
                    self._loading = False
                return

            active = set(self._active_syms())
            with open(self.cache_path, "rb") as f:
                cache = pickle.load(f)
            c4 = cache.get("c4") or {}
            now_dk = int(time.time())
            now_dk -= now_dk % 86400

            built: dict[str, dict[str, Any]] = {}
            max_last_dk = 0
            for sym in sorted(active):
                val = c4.get(sym)
                if not isinstance(val, dict):
                    continue
                ts = np.asarray(val["ts"], dtype=np.int64)
                if len(ts) < 60:
                    continue
                if ts[-1] > 10**12:
                    ts = ts // 1000
                dk = ts - (ts % 86400)
                df = pd.DataFrame({
                    "dk": dk,
                    "hi": np.asarray(val["hi"], dtype=np.float64),
                    "lo": np.asarray(val["lo"], dtype=np.float64),
                    "cl": np.asarray(val["cl"], dtype=np.float64),
                    "llq": np.nan_to_num(np.asarray(val["llq"], dtype=np.float64), nan=0.0),
                    "slq": np.nan_to_num(np.asarray(val["slq"], dtype=np.float64), nan=0.0),
                })
                d = df.groupby("dk", sort=True).agg(
                    hi=("hi", "max"), lo=("lo", "min"), cl=("cl", "last"),
                    llq=("llq", "sum"), slq=("slq", "sum"), cnt=("cl", "count"),
                ).reset_index()
                d = d[d["cnt"] >= 5].reset_index(drop=True)
                if len(d) < MIN_WARMUP_DAYS + 2:
                    continue
                last_dk = int(d["dk"].iloc[-1])
                if last_dk > max_last_dk:
                    max_last_dk = last_dk
                res_lvls, sup_lvls = compute_1d_naked_rays(
                    d["dk"].values, d["hi"].values, d["lo"].values, d["cl"].values,
                    d["llq"].values, d["slq"].values, now_dk=now_dk,
                )
                built[sym] = {
                    "last_dk": last_dk,
                    "last_cl": float(d["cl"].iloc[-1]),
                    "res": res_lvls,
                    "sup": sup_lvls,
                }

            # Live breach check against completed Binance UTC 1D closes after cache last_dk
            crypto_syms = [s for s in built.keys() if s not in COMM_SYMS]
            closed_map: dict[str, list[tuple[int, float, float, float]]] = {}

            def _worker(sym: str):
                try:
                    return sym, self._fetch_binance_closed_1d(sym)
                except Exception:
                    return sym, None

            if crypto_syms:
                with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
                    for sym, rows in ex.map(_worker, crypto_syms):
                        if rows:
                            closed_map[sym] = rows

            for sym, entry in built.items():
                live_closed = closed_map.get(sym)
                if not live_closed:
                    continue
                last_dk = entry["last_dk"]
                res_ok = []
                for o in entry["res"]:
                    breached = False
                    tested = o["tested"]
                    for dk1, h1, _l1, c1 in live_closed:
                        if dk1 <= last_dk:
                            continue
                        if c1 > o["lvl"]:
                            breached = True
                            break
                        if h1 >= o["lvl"]:
                            tested = True
                    if not breached:
                        o["tested"] = tested
                        res_ok.append(o)
                sup_ok = []
                for o in entry["sup"]:
                    breached = False
                    tested = o["tested"]
                    for dk1, _h1, l1, c1 in live_closed:
                        if dk1 <= last_dk:
                            continue
                        if c1 < o["lvl"]:
                            breached = True
                            break
                        if l1 <= o["lvl"]:
                            tested = True
                    if not breached:
                        o["tested"] = tested
                        sup_ok.append(o)
                entry["res"] = res_ok
                entry["sup"] = sup_ok
                newest_closed = [r for r in live_closed if r[0] > last_dk]
                if newest_closed:
                    entry["last_cl"] = float(max(newest_closed, key=lambda r: r[0])[3])

            with self._lock:
                self._rays = built
                self._ready = True
                self._loading = False
                self._last_error = None
                self._updated_utc = datetime.datetime.now(tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")
                if max_last_dk > 0:
                    self._cache_last_day = datetime.datetime.fromtimestamp(max_last_dk, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
        except Exception as exc:
            with self._lock:
                self._last_error = f"rebuild:{exc}"
                self._loading = False

    def evaluate_live_prices(
        self,
        price_snapshot: dict[str, dict[str, Any]] | None = None,
        *,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """Check live prices against all unbreached rays; emit deduplicated touch alerts."""
        if now_ts is None:
            now_ts = time.time()
        if price_snapshot is None:
            st = self.engine.status_payload()
            price_snapshot = {}
            for a in st.get("assets") or []:
                sym = str(a.get("sym") or "").upper()
                px = a.get("price")
                if sym and px is not None:
                    price_snapshot[sym] = {
                        "price": float(px),
                        "ema233_4h": a.get("ema233_4h"),
                        "h4_atr": a.get("h4_atr"),
                        "atr": a.get("atr"),
                        "d_ema233_pct": a.get("d_ema233_pct"),
                        "delta_sym": a.get("delta_sym"),
                        "mt5_sym": a.get("mt5_sym"),
                    }

        new_alerts: list[dict[str, Any]] = []
        with self._lock:
            rays_copy = self._rays
            for sym, entry in rays_copy.items():
                info = price_snapshot.get(sym)
                if not info:
                    continue
                px = float(info["price"])
                if px <= 0.0:
                    continue
                prev = self._prev_px.get(sym)
                self._prev_px[sym] = px
                e233 = info.get("ema233_4h")
                regime = ("BULL" if px > float(e233) else "BEAR") if e233 else "N/A"

                for side, lvls in (("RES", entry["res"]), ("SUP", entry["sup"])):
                    for o in lvls:
                        lvl = float(o["lvl"])
                        dist_pct = abs(lvl - px) / px * 100.0
                        key = (sym, side, str(o["day"]))
                        crossed = (
                            prev is not None
                            and (
                                (side == "RES" and prev < lvl <= px)
                                or (side == "SUP" and prev > lvl >= px)
                            )
                        )
                        is_touch = (dist_pct <= self.touch_pct) or crossed

                        if dist_pct >= self.reset_pct:
                            self._armed_outside[key] = True
                        if not is_touch:
                            continue

                        last_t = self._cooldowns.get(key, 0.0)
                        re_armed = self._armed_outside.get(key, True)
                        if (now_ts - last_t) < self.cooldown_sec and not (re_armed and (now_ts - last_t) >= 60.0):
                            continue

                        self._cooldowns[key] = now_ts
                        self._armed_outside[key] = False
                        self._seq += 1
                        alert = {
                            "seq": self._seq,
                            "ts": now_ts,
                            "ts_utc": datetime.datetime.fromtimestamp(now_ts, tz=datetime.timezone.utc).strftime("%H:%M:%SZ"),
                            "sym": sym,
                            "side": side,
                            "ray": lvl,
                            "origin_day": o["day"],
                            "price": px,
                            "dist_pct": round(dist_pct, 3),
                            "crossed": bool(crossed),
                            "tested": bool(o.get("tested")),
                            "regime": regime,
                            "rk": o.get("rk"),
                            "z": o.get("z"),
                        }
                        self._alerts.insert(0, alert)
                        new_alerts.append(alert)

            if new_alerts:
                self._alerts = self._alerts[: self.max_alerts]
                self._save_alerts()
        return new_alerts

    def payload(self) -> dict[str, Any]:
        """Return compact JSON payload for `GET /api/rays`."""
        try:
            st = self.engine.status_payload()
            live_assets = {str(a.get("sym") or "").upper(): a for a in (st.get("assets") or []) if a.get("sym")}
        except Exception:
            live_assets = {}

        rows: list[dict[str, Any]] = []
        touch_cnt = 0
        near_cnt = 0
        with self._lock:
            for sym in sorted(live_assets.keys()):
                a = live_assets[sym]
                px_raw = a.get("price")
                if px_raw is None or float(px_raw) <= 0.0:
                    continue
                px = float(px_raw)
                e233 = a.get("ema233_4h")
                atr4 = a.get("h4_atr") or a.get("atr")
                regime = ("BULL" if px > float(e233) else "BEAR") if e233 else "N/A"
                entry = self._rays.get(sym)
                res_pick = pick_clean_rays(entry["res"], px, True, side_px=entry.get("last_cl")) if entry else []
                sup_pick = pick_clean_rays(entry["sup"], px, False, side_px=entry.get("last_cl")) if entry else []
                nr = res_pick[0] if res_pick else None
                ns = sup_pick[0] if sup_pick else None
                nr_pct = round(abs(nr["lvl"] - px) / px * 100.0, 2) if nr else None
                ns_pct = round(abs(ns["lvl"] - px) / px * 100.0, 2) if ns else None
                nr_atr = round(abs(nr["lvl"] - px) / float(atr4), 2) if (nr and atr4 and float(atr4) > 0) else None
                ns_atr = round(abs(ns["lvl"] - px) / float(atr4), 2) if (ns and atr4 and float(atr4) > 0) else None

                status = "CLEAR"
                best_pct = 999.0
                if nr_pct is not None and nr_pct <= self.touch_pct:
                    status = "TOUCH_RES"
                    best_pct = nr_pct
                elif ns_pct is not None and ns_pct <= self.touch_pct:
                    status = "TOUCH_SUP"
                    best_pct = ns_pct
                elif nr_pct is not None and nr_pct <= self.near_pct:
                    status = "NEAR_RES"
                    best_pct = nr_pct
                elif ns_pct is not None and ns_pct <= self.near_pct:
                    status = "NEAR_SUP"
                    best_pct = ns_pct
                else:
                    vals = [v for v in (nr_pct, ns_pct) if v is not None]
                    if vals:
                        best_pct = min(vals)

                if status.startswith("TOUCH_"):
                    touch_cnt += 1
                elif status.startswith("NEAR_"):
                    near_cnt += 1

                rows.append({
                    "sym": sym,
                    "is_comm": sym in COMM_SYMS,
                    "regime": regime,
                    "price": px,
                    "status": status,
                    "best_pct": None if best_pct >= 999.0 else round(best_pct, 2),
                    "nearest_res": {**nr, "dist_pct": nr_pct, "dist_atr": nr_atr} if nr else None,
                    "nearest_sup": {**ns, "dist_pct": ns_pct, "dist_atr": ns_atr} if ns else None,
                    "res_rays": res_pick,
                    "sup_rays": sup_pick,
                })

            rows.sort(key=lambda r: (
                0 if r["status"].startswith("TOUCH_") else (1 if r["status"].startswith("NEAR_") else 2),
                r["best_pct"] if r["best_pct"] is not None else 999.0,
                r["sym"],
            ))
            return {
                "ok": True,
                "ready": self._ready,
                "loading": self._loading,
                "error": self._last_error,
                "updated_utc": self._updated_utc,
                "cache_last_day": self._cache_last_day,
                "touch_pct": self.touch_pct,
                "near_pct": self.near_pct,
                "active_count": len(rows),
                "tracked_count": len(self._rays),
                "touch_count": touch_cnt,
                "near_count": near_cnt,
                "latest_seq": self._seq,
                "alerts": list(self._alerts[:25]),
                "rows": rows,
            }

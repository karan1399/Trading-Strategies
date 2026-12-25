#!/usr/bin/env python3
"""1m-resolution exit-geometry replay for the 6Y Z2+BOS panel (crypto, cost<=0.18).

Two fill conventions per signal:
  * TOUCH (production): long SL lo<=sl / TP hi>=tp; short SL hi>=sl / TP lo<=tp.
  * PANEL (z2_6y_panel_builder): longs touch; shorts full-bar clearance
    (SL: lo>=sl, TP: hi<=tp). Reproduces panel columns live_cush_350/mkt_tp350_sl100.

Includes time-decay (24h/36h/48h), Chandelier (k*ATR after +1.5R), partial+runner.
Pessimistic same-bar SL-first at both conventions. 12bps 1x / 24bps 2x round-trip.
Read-only offline research.
"""
from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

PANEL = ROOT / "historical_data/binance_footprint/derived/z2_6y_signals_panel.parquet"
M1_DIR = ROOT / "historical_data/binance_footprint/derived/m1_ohlc"
OUT = ROOT / "liquidation_terminal/reports/z2_6y_exit_replay_2026-12-17.json"
TS_2024 = 1704067200
TS_2025 = 1735689600
TS_2026 = 1767225600
COST_BPS = 12.0


def split_of(ts: int) -> str:
    return "IS" if ts < TS_2024 else "VAL" if ts < TS_2025 else "OOS1" if ts < TS_2026 else "OOS2"


def replay_exit(fav: np.ndarray, adv: np.ndarray, close_r: np.ndarray, open_r: np.ndarray, *,
                trig_r: float = 1.5, lock_r: float = -0.65, tp_r: float = 3.5,
                chand_k: float = 0.0, atr_r: float = 0.0, time_stop_bars: int = 0,
                partial_r: float = 0.0, partial_frac: float = 0.5) -> tuple[float, int, str]:
    """1m replay, pessimistic per-bar order: gap-open -> stop -> TP. fav/adv are direction-signed R.

    Semantics: stop hit iff adv <= stop; TP hit iff fav >= tp. Same-bar SL-first.
    live_cush semantics: stop moves to lock_r once MFE >= trig_r.
    """
    stop = -1.0
    mfe = 0.0
    bank = 0.0
    remain = 1.0
    n = len(fav)
    for i in range(n):
        if open_r[i] <= stop:  # gap through stop at the open
            return bank + remain * open_r[i], i + 1, "GAP"
        if adv[i] <= stop:
            if stop <= -1.0 + 1e-12:
                return bank + remain * (-1.0), i + 1, "SL"
            return bank + remain * stop, i + 1, "TRAIL"
        mfe = max(mfe, fav[i])
        if fav[i] >= tp_r:
            # conservative same-bar partial: bank the partial first if it would have crossed
            if partial_r > 0.0 and remain > 0.999 and fav[i] >= partial_r:
                bank += partial_frac * partial_r
                remain -= partial_frac
            return bank + remain * tp_r, i + 1, "TP"
        if partial_r > 0.0 and remain > 0.999 and mfe >= partial_r:
            bank += partial_frac * partial_r
            remain -= partial_frac
            stop = max(stop, -0.05)
        if mfe >= trig_r:
            stop = max(stop, lock_r)
            if chand_k > 0.0 and atr_r > 0.0:
                stop = max(stop, mfe - chand_k * atr_r)
        if time_stop_bars > 0 and i + 1 >= time_stop_bars:
            return bank + remain * close_r[i], i + 1, "TIME"
    return bank + remain * (close_r[-1] if n else 0.0), n, "OPEN"


def conv_arrays(o: np.ndarray, h: np.ndarray, lo: np.ndarray, cl: np.ndarray,
                entry: float, risk_px: float, side: str, convention: str) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return (fav, adv, close_r, open_r) direction-signed in R.

    TOUCH (production): stop iff adv <= stop_level; tp iff fav >= tp_level.
    PANEL (z2_6y_panel_builder): longs touch; shorts fire only on full-bar clearance
    (SL when lo >= sl; TP when hi <= tp).
    """
    sgn = 1.0 if side == "long" else -1.0
    close_r = (cl - entry) * sgn / risk_px
    open_r = (o - entry) * sgn / risk_px
    if side == "long":
        fav = (h - entry) / risk_px
        adv = (lo - entry) / risk_px
    elif convention == "TOUCH":
        fav = (entry - lo) / risk_px
        adv = (entry - h) / risk_px
    else:  # PANEL full-bar clearance for shorts
        fav = (entry - h) / risk_px
        adv = (entry - lo) / risk_px
    return fav, adv, close_r, open_r


def main() -> int:
    t0 = time.time()
    df = pd.read_parquet(PANEL)
    c = df[df["asset_class"] == "CRYPTO"].copy()
    c["cost_sl_ratio"] = COST_BPS / 10000.0 * c["entry"] / np.maximum(c["risk_px"], 1e-9)
    c = c[(c["cost_sl_ratio"] <= 0.18) & c["has_full_72h"]].reset_index(drop=True)
    c["split"] = c["confirmedAt"].map(split_of)
    c["markov"] = c["markovAligned"].astype(bool)
    print(f"[replay] crypto cost18 signals: {len(c)}", flush=True)

    variants: dict[str, dict[str, Any]] = {
        "CUSHION": dict(),
        "TIME24H": dict(time_stop_bars=1440),
        "TIME36H": dict(time_stop_bars=2160),
        "TIME48H": dict(time_stop_bars=2880),
        "CHAND_K2": dict(chand_k=2.0),
        "CHAND_K2.5": dict(chand_k=2.5),
        "PARTIAL50_1.5R": dict(partial_r=1.5, partial_frac=0.5),
        "PARTIAL50_2.0R": dict(partial_r=2.0, partial_frac=0.5),
    }
    conventions = ("TOUCH", "PANEL")

    # Load each symbol once; replay every variant x convention on its signals.
    results: dict[str, Any] = {}
    for sym, grp in c.groupby("sym", sort=False):
        path = M1_DIR / f"{sym}USDT_m1.parquet"
        if not path.exists():
            continue
        m1 = pd.read_parquet(path)
        ts = m1["bar_1m"].to_numpy(dtype=np.int64)
        o = m1["o"].to_numpy(dtype=np.float64)
        h = m1["h"].to_numpy(dtype=np.float64)
        lo = m1["l"].to_numpy(dtype=np.float64)
        cl = m1["c"].to_numpy(dtype=np.float64)
        for conv in conventions:
            for vname, kw in variants.items():
                key = f"{conv}:{vname}"
                rec = results.setdefault(key, {"gross": np.zeros(len(c)), "bars": np.zeros(len(c), dtype=int), "reason": np.array([""] * len(c), dtype=object)})
                for row in grp.itertuples():
                    gi = int(row.Index)
                    entry = float(row.entry)
                    risk_px = float(row.risk_px)
                    i0 = int(np.searchsorted(ts, int(row.confirmedAt), side="left"))
                    i1 = min(len(ts), i0 + 4320)
                    if i1 - i0 < 30 or risk_px <= 0:
                        rec["gross"][gi] = float(row.live_cush_350)
                        continue
                    fav, adv, close_r, open_r = conv_arrays(o[i0:i1], h[i0:i1], lo[i0:i1], cl[i0:i1], entry, risk_px, row.side, conv)
                    gross, bars, reason = replay_exit(fav, adv, close_r, open_r, atr_r=float(row.atr) / risk_px, **kw)
                    rec["gross"][gi] = gross
                    rec["bars"][gi] = bars
                    rec["reason"][gi] = reason
        print(f"[replay] {sym} done ({time.time()-t0:.0f}s)", flush=True)

    # parity check: PANEL:CUSHION vs panel live_cush_350
    par = results["PANEL:CUSHION"]["gross"]
    panel_live = c["live_cush_350"].to_numpy(dtype=np.float64)
    diff = par - panel_live
    print(f"[parity] PANEL:CUSHION replay vs panel live_cush_350: corr={np.corrcoef(par, panel_live)[0,1]:.4f} mean_abs_diff={np.abs(diff).mean():.4f} n_diff={int((np.abs(diff)>1e-3).sum())}", flush=True)
    # touch-vs-panel delta on the production cushion exit
    tch = results["TOUCH:CUSHION"]["gross"]
    print(f"[conv-delta] TOUCH:CUSHION - PANEL:CUSHION mean={float(np.mean(tch-par)):+.4f}R, shorts mean={float(np.mean((tch-par)[c['side'].to_numpy()=='short'])):+.4f}R, longs mean={float(np.mean((tch-par)[c['side'].to_numpy()=='long'])):+.4f}R", flush=True)

    cost_r = (COST_BPS / 10000.0) * c["entry"].to_numpy() / np.maximum(c["risk_px"].to_numpy(), 1e-9)
    report: dict[str, Any] = {"parity": {"corr": float(np.corrcoef(par, panel_live)[0, 1]), "mean_abs_diff": float(np.abs(diff).mean()), "n_diff": int((np.abs(diff) > 1e-3).sum())},
                              "conv_delta": {"all": float(np.mean(tch - par)), "short": float(np.mean((tch - par)[c["side"].to_numpy() == "short"])), "long": float(np.mean((tch - par)[c["side"].to_numpy() == "long"]))}}
    for key, rec in results.items():
        out: dict[str, Any] = {}
        gross = rec["gross"]
        for cm in (1.0, 2.0):
            net = gross - cost_r * cm
            for sp in ("IS", "VAL", "OOS1", "OOS2", "ALL_OOS"):
                m = (c["split"] == sp).to_numpy() if sp != "ALL_OOS" else c["split"].isin(["OOS1", "OOS2"]).to_numpy()
                r = net[m]
                if not len(r):
                    out[f"{sp}_{cm:g}x"] = {"n": 0}
                    continue
                w = r[r > 0]
                l = r[r <= 0]
                pf = float(w.sum() / abs(l.sum())) if l.size and abs(l.sum()) > 0 else 99.0
                sd = float(r.std(ddof=1)) if len(r) > 1 else 0.0
                dneg = float(np.sqrt(np.mean(np.minimum(r, 0.0) ** 2)))
                out[f"{sp}_{cm:g}x"] = {"n": int(m.sum()), "wr": round(float((r > 0).mean()), 4), "pf": round(min(pf, 99.0), 3), "ev": round(float(r.mean()), 4), "tot_r": round(float(r.sum()), 2), "sr": round(float(r.mean() / sd), 4) if sd > 0 else None, "sortino": round(float(r.mean() / dneg), 4) if dneg > 0 else None}
            m_mk = c["markov"].to_numpy()
            rmk = net[m_mk]
            w = rmk[rmk > 0]
            l = rmk[rmk <= 0]
            out[f"MARKOV_{cm:g}x"] = {"n": int(m_mk.sum()), "wr": round(float((rmk > 0).mean()), 4), "pf": round(min(float(w.sum() / abs(l.sum())) if l.size and abs(l.sum()) > 0 else 99.0, 99.0), 3), "ev": round(float(rmk.mean()), 4) if len(rmk) else 0.0}
        results[key] = out
        o1 = out.get("OOS1_1x", {})
        o2 = out.get("OOS2_1x", {})
        print(f"[{key}] OOS1 ev={o1.get('ev', 0):+.3f} PF={o1.get('pf')} WR={(o1.get('wr') or 0)*100:.1f}% | OOS2 ev={o2.get('ev', 0):+.3f} PF={o2.get('pf')} | MARKOV 1x ev={out['MARKOV_1x']['ev']:+.3f} PF={out['MARKOV_1x']['pf']}", flush=True)

    report["variants"] = results
    OUT.write_text(json.dumps({"generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **report}, indent=1), encoding="utf-8")
    print(f"[replay] wrote {OUT} in {time.time()-t0:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

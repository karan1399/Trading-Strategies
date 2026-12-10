#!/usr/bin/env python3
"""Train/serve skew audit for the deployed TF-Direct synthetic-liquidation model.

The deployed bundle `synth_liq_tf_direct.pkl` was trained (2026-11-29) on
`BTCUSDT/ETHUSDT/SOLUSDT` for buckets 15m/1H/2H/4H.  Production serves the
`30M_LIQ_Z2_SH` strategy from 30m bars whose volume comes from the MT5
parquet archive (tick-volume x close), while the *model features* it consumes
(qvol_oi, ts_qvol_oi, net_sell_oi, dn_q_vel_oi, ...) are ratios of quote
volume to open interest.

This script measures, per symbol:
  1. the level and dispersion of the model's ratio features as SERVED
     (MT5 archive volume) versus as TRAINED (Binance futures footprint volume),
  2. the fraction of served feature values that fall outside the trained
     feature range (extrapolation rate),
  3. the resulting shift in the produced Z-score and in the Z>2 signal gate.

Writes desk/z2_train_serve_skew_<date>.json
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import duckdb  # noqa: E402

import liquidation_terminal.server.inhouse_liq_engine as engine  # noqa: E402
from liquidation_terminal.engine import liq_z2_tracker as tracker  # noqa: E402
from liquidation_terminal.engine.synth_liq_wt import (  # noqa: E402
    compute_tf_direct_frame, predict_tf_direct_liquidations)

FP_DIR = ROOT / "historical_data" / "binance_footprint"
BAR_SEC = 1800
FEATURES = ["qvol_oi", "ts_qvol_oi", "net_sell_oi", "dn_q_vel_oi", "oid_sum_oi",
            "oid_dn_oi", "oid_dn_w_oi", "swp_l_oi", "tb_qvol_oi", "net_buy_oi",
            "up_q_vel_oi", "oid_up_oi", "oid_up_w_oi"]
Z_WIN = tracker.Z2_WIN if hasattr(tracker, "Z2_WIN") else 288


def _no_egress(*_a: Any, **_k: Any) -> None:
    raise RuntimeError("audit: sandbox egress blocked")


def _bn_qvol(con: Any, sym: str) -> pd.DataFrame:
    fp = con.execute(
        f"SELECT ts, v, c FROM '{FP_DIR}/4H/{sym}USDT.parquet' ORDER BY ts").df()
    fp["bts"] = (fp["ts"] // BAR_SEC) * BAR_SEC
    b = fp.groupby("bts").agg(v=("v", "sum"), c=("c", "last")).reset_index()
    b["qvol_bn"] = b["v"] * b["c"]
    return b[["bts", "qvol_bn"]]


def _zscore(s: np.ndarray, win: int = Z_WIN) -> np.ndarray:
    ser = pd.Series(s)
    r = ser.rolling(win, min_periods=48)
    return ((ser - r.median()) / r.std()).replace([np.inf, -np.inf], np.nan).to_numpy()


def main() -> int:
    engine.fetch_binance_klines = _no_egress
    engine.fetch_binance_oi = _no_egress
    engine.fetch_binance_live_stats = _no_egress
    con = duckdb.connect()

    syms = [s for s in tracker.DEFAULT_Z2_CRYPTO_SYMS
            if (FP_DIR / "4H" / f"{s}USDT.parquet").exists()]

    rows: list[dict[str, Any]] = []
    for sym in syms:
        try:
            kl, oi, _meta = engine.load_hybrid_klines_and_oi(
                sym, "30m", "3m", include_live_stats=False)
        except Exception as exc:
            rows.append({"sym": sym, "error": repr(exc)})
            continue
        kl = sorted(kl, key=lambda c: c["ts"])
        oivals = [float(oi.get(c["ts"], 0.0) or 0.0) for c in kl]
        bn = _bn_qvol(con, sym)
        d = pd.DataFrame(kl)
        d["qvol_bn"] = (bn.set_index("bts")["qvol_bn"]
                        .reindex(d["ts"]).ffill().to_numpy())
        n_ov = int(d["qvol_bn"].notna().sum())
        if n_ov < 100:
            rows.append({"sym": sym, "error": f"insufficient overlap {n_ov}"})
            continue

        # ---- served features (MT5 archive volume) vs trained-like (Binance volume)
        def frame_for(qvol: np.ndarray) -> pd.DataFrame:
            k2 = [dict(c) for c in kl]
            for c, q in zip(k2, qvol):
                c["qvol"] = float(q)
            return compute_tf_direct_frame(k2, oivals, tf_sec=BAR_SEC, oi_is_coin=True)

        q_srv = d["qvol"].to_numpy(dtype=float)
        q_trn = d["qvol_bn"].fillna(d["qvol"]).to_numpy(dtype=float)
        f_srv = frame_for(q_srv)
        f_trn = frame_for(q_trn)

        feat_stats: dict[str, Any] = {}
        for feat in FEATURES:
            if feat not in f_srv.columns:
                continue
            a = pd.to_numeric(f_srv[feat], errors="coerce").to_numpy(dtype=float)
            b = pd.to_numeric(f_trn[feat], errors="coerce").to_numpy(dtype=float)
            ok = np.isfinite(a) & np.isfinite(b)
            if ok.sum() < 50:
                continue
            a2, b2 = a[ok], b[ok]
            lo, hi = float(np.nanpercentile(b2, 0.5)), float(np.nanpercentile(b2, 99.5))
            out = float(np.mean((a2 < lo) | (a2 > hi)))
            feat_stats[feat] = {
                "served_median": float(np.median(a2)),
                "trained_median": float(np.median(b2)),
                "level_ratio": float(np.median(a2) / np.median(b2)) if np.median(b2) else None,
                "served_std": float(np.std(a2)),
                "trained_std": float(np.std(b2)),
                "outside_trained_p0.5_p99.5_pct": round(100.0 * out, 3),
            }

        # ---- effect on the produced signal
        def synth(qvol: np.ndarray) -> np.ndarray:
            k2 = [dict(c) for c in kl]
            for c, q in zip(k2, qvol):
                c["qvol"] = float(q)
            return np.asarray(
                predict_tf_direct_liquidations(k2, oivals, tf_sec=BAR_SEC,
                                               oi_is_coin=True)["synth_s"], dtype=float)

        s_srv = synth(q_srv)
        s_trn = synth(q_trn)
        z_srv, z_trn = _zscore(s_srv), _zscore(s_trn)
        m = np.isfinite(z_srv) & np.isfinite(z_trn)
        rel = np.abs(z_srv[m] - z_trn[m])
        flips = int(((z_srv[m] > 2.0) != (z_trn[m] > 2.0)).sum())

        rows.append({
            "sym": sym,
            "n_bars": len(kl),
            "n_overlap_bars": n_ov,
            "qvol_level_ratio_mt5_over_binance": float(
                d["qvol"].median() / d["qvol_bn"].median()) if d["qvol_bn"].median() else None,
            "features": feat_stats,
            "z_abs_shift_median": float(np.median(rel)) if rel.size else None,
            "z_abs_shift_p90": float(np.percentile(rel, 90)) if rel.size else None,
            "z_abs_shift_max": float(rel.max()) if rel.size else None,
            "z_gate_gt2_flips": flips,
            "z_gate_gt2_served": int((z_srv > 2.0).sum()),
            "z_gate_gt2_trained": int((z_trn > 2.0).sum()),
        })
        print(f"{sym:6} qvol_ratio={rows[-1]['qvol_level_ratio_mt5_over_binance']:.3g} "
              f"|dZ|med={rows[-1]['z_abs_shift_median']:.4f} flips={flips}/"
              f"{rows[-1]['z_gate_gt2_served']}", flush=True)

    ex = [r for r in rows if r.get("features")]
    out = {
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "target_commit": "4a067a516385543ac8a60ec054381583cdc0b2cb",
        "deployed_bundle": "liquidation_terminal/models/synth_liq_tf_direct.pkl",
        "bundle_version": "synth_liq_tf_direct_v1",
        "bundle_trained_at": "2026-11-29T18:08:29.100390+00:00",
        "bundle_assets": ["BTCUSDT", "ETHUSDT", "SOLUSDT"],
        "bundle_buckets": ["15m", "1H", "2H", "4H"],
        "served_timeframe": "30m",
        "served_volume_venue": "MT5 15M parquet (tick_volume x close) -> 30m quote volume",
        "trained_volume_venue": "Binance Futures footprint (real quote volume)",
        "summary": {
            "n_symbols_measured": len(ex),
            "median_qvol_level_ratio": float(np.median(
                [r["qvol_level_ratio_mt5_over_binance"] for r in ex
                 if r.get("qvol_level_ratio_mt5_over_binance")])) if ex else None,
            "median_z_abs_shift": float(np.median(
                [r["z_abs_shift_median"] for r in ex if r.get("z_abs_shift_median")])) if ex else None,
            "total_z_gt2_flips": int(sum(r["z_gate_gt2_flips"] for r in ex)),
            "total_z_gt2_served": int(sum(r["z_gate_gt2_served"] for r in ex)),
        },
        "per_symbol": rows,
    }
    p = ROOT / "desk" / f"z2_train_serve_skew_{time.strftime('%Y-%m-%d')}.json"
    p.write_text(json.dumps(out, indent=1))
    print(f"\nwrote {p}")
    print(json.dumps(out["summary"], indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

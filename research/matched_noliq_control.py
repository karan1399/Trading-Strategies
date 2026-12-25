"""Paired no-liquidation control falsification study for :3058 Champion C.

Tests Codex red-team question A:
  Does the CoinGlass aggregated short-liquidation spike (ModZ > 3.0) deliver real
  incremental expectancy over SAME-SESSION, SAME-SIDE (short < 4H EMA233),
  VOLATILITY/EMA-DISTANCE-MATCHED bars with NO liquidation spike?

Read-only offline research script. Zero live side effects.
Run: python -m research.matched_noliq_control
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.fib360_edge_study import load_all, OIFR_DIR  # noqa: E402
from research.optimize_3058_heatmap import prep_fast  # noqa: E402
from research.sl_avoidance_deep_audit import build_btc_lookup, run_sim  # noqa: E402

OUT_JSON = OIFR_DIR / "matched_noliq_control.json"
DAY = 86400
BAR = 1800


def _sim_fixed_short(
    a: dict[str, Any],
    idx: int,
    sl_dist: float,
    *,
    fee_bps: float = 4.0,
    extra_sl_r: float = 0.0,
    tp_r: float = 6.0,
    ch_start: float = 2.0,
    ch_mult: float = 3.25,
    ch_floor: float = 0.35,
    ch_step: float = 0.15,
) -> tuple[float, str, int] | None:
    """Replay a short entry at bar close[idx] with exact Champion C Chand trailing mechanics."""
    cl, hi, lo, atr_arr = a["cl"], a["hi"], a["lo"], a["atr"]
    n = len(cl)
    if idx + 1 >= n or sl_dist <= 1e-12:
        return None
    ent = float(cl[idx])
    sl0 = ent + sl_dist
    sl_cur = sl0
    tp = ent - tp_r * sl_dist
    mxr = 0.0
    fee_r = (fee_bps / 10000.0) * ent / sl_dist
    for j in range(idx + 1, n):
        hj = float(hi[j])
        lj = float(lo[j])
        # Pessimistic SL-first check
        if hj >= sl_cur:
            raw_r = (ent - sl_cur) / sl_dist
            is_orig_sl = abs(sl_cur - sl0) <= 1e-12
            return raw_r - fee_r - (extra_sl_r if is_orig_sl else 0.0), ("SL" if is_orig_sl else "TRAIL"), int(a["ts"][j])
        if lj <= tp:
            return tp_r - fee_r, "TP", int(a["ts"][j])
        fav_r = (ent - lj) / sl_dist
        if fav_r > mxr:
            mxr = fav_r
        if mxr >= ch_start:
            aj = float(atr_arr[j])
            if np.isfinite(aj) and aj > 0.0:
                best_fav = ent - mxr * sl_dist
                floor_sl = ent - ch_floor * sl_dist
                cand = min(best_fav + ch_mult * aj, floor_sl)
                cur_lock_r = (ent - sl_cur) / sl_dist
                step_ok = (cur_lock_r < ch_floor - 1e-6) or (((sl_cur - cand) / sl_dist) >= ch_step - 1e-9)
                if cand < sl_cur - 1e-12 and step_ok:
                    sl_cur = cand
    return None  # still open at sample end (dropped like BASE_LIVE)


def _block_boot_ci(day_deltas: np.ndarray, *, block_len: int = 5, n_boot: int = 5000, seed: int = 3058) -> dict[str, Any]:
    d = np.asarray(day_deltas, dtype=float)
    t = len(d)
    if t < 2:
        return {"mean_day_delta": float(d.mean()) if t else 0.0, "ci95": [0.0, 0.0], "p_gt0": 0.0}
    rng = np.random.default_rng(seed)
    n_blk = math.ceil(t / block_len)
    starts = rng.integers(0, t, size=(n_boot, n_blk))
    idx = ((starts[..., None] + np.arange(block_len)) % t).reshape(n_boot, -1)[:, :t]
    means = d[idx].mean(axis=1)
    return {
        "mean_day_delta": float(d.mean()),
        "ci95": [float(np.quantile(means, 0.025)), float(np.quantile(means, 0.975))],
        "p_gt0": float(np.mean(means > 0.0)),
    }


def main() -> None:
    fast = prep_fast(load_all())
    by_sym = {a["s"]: a for a in fast}
    btc = build_btc_lookup(fast)
    base_trades = run_sim(fast, btc)
    print(f"Loaded {len(fast)} assets, BASE_LIVE trades={len(base_trades)}")

    # Build eligible NO-LIQ control pools per symbol: same-side (<4H E233), no ModZ>2.0 spike in last 12 bars
    # Match on: (1) NY vs off-NY session, (2) ATR/close volatility quartile, (3) distance below 4H E233
    rng = np.random.default_rng(3058)
    ts_idx_by_sym: dict[str, dict[int, int]] = {}
    ctrl_pools: dict[str, list[tuple[int, int, float, float]]] = {}  # (idx, is_ny, atr_pct, de4)
    for a in fast:
        s = a["s"]
        ts = a["ts"]
        ts_idx_by_sym[s] = {int(ts[i]): i for i in range(len(ts))}
        smz, smz_ok = a["smz"], a["smz_ok"]
        e4, atr, cl, hi, lo = a["e4"], a["atr"], a["cl"], a["hi"], a["lo"]
        n = len(ts)
        last_spk = -999
        pool: list[tuple[int, int, float, float]] = []
        for i in range(288, n - 1):
            if smz_ok[i] and float(smz[i]) > 2.0:
                last_spk = i
            if (i - last_spk) <= 12:
                continue
            if not (np.isfinite(e4[i]) and np.isfinite(atr[i]) and atr[i] > 0.0 and cl[i] > 0.0):
                continue
            if cl[i] >= e4[i]:
                continue
            # Also skip bars that are far above same Wick regime? No — test FULL spike+wick+BOS vs matched plain trend-short bar,
            # AND separately test wick-only (no liq) control!
            hr = (int(ts[i]) % DAY) // 3600
            is_ny = 1 if 14 <= hr < 21 else 0
            atr_pct = float(atr[i]) / float(cl[i])
            de4 = (float(e4[i]) - float(cl[i])) / float(e4[i])
            pool.append((i, is_ny, atr_pct, de4))
        ctrl_pools[s] = pool

    # Evaluate each BASE_LIVE trade vs K=5 matched NO-LIQ controls (same symbol, same session, closest atr_pct & de4, >=24h away)
    # Plus separate WICK-ONLY control (VWAP+1.1SD wick + close < prior low, NO liq spike)
    wick_pools: dict[str, list[tuple[int, int, float, float]]] = {}
    for a in fast:
        s = a["s"]
        ts, cl, hi, lo, atr, e4 = a["ts"], a["cl"], a["hi"], a["lo"], a["atr"], a["e4"]
        smz, smz_ok = a["smz"], a["smz_ok"]
        vw, vwsd = a.get("vw"), a.get("vsd")
        if vw is None or vwsd is None:
            wick_pools[s] = []
            continue
        last_spk = -999
        wp: list[tuple[int, int, float, float]] = []
        for i in range(288, len(ts) - 1):
            if smz_ok[i] and float(smz[i]) > 2.0:
                last_spk = i
            if (i - last_spk) <= 12:
                continue
            if not (np.isfinite(e4[i]) and np.isfinite(atr[i]) and atr[i] > 0.0 and cl[i] > 0.0):
                continue
            if cl[i] >= e4[i]:
                continue
            # Prior bar swept VWAP+1.1SD & closed > VWAP without liq spike, and bar i broke prior low
            j = i - 1
            if np.isfinite(vw[j]) and np.isfinite(vwsd[j]) and hi[j] >= (vw[j] + 1.1 * vwsd[j]) and cl[j] > vw[j] and cl[i] < lo[j]:
                hr = (int(ts[i]) % DAY) // 3600
                is_ny = 1 if 14 <= hr < 21 else 0
                wp.append((i, is_ny, float(atr[i]) / float(cl[i]), (float(e4[i]) - float(cl[i])) / float(e4[i])))
        wick_pools[s] = wp

    def _run_paired(pool_map: dict[str, list[tuple[int, int, float, float]]], label: str, *, fee_bps: float, extra_sl_r: float) -> dict[str, Any]:
        pairs = []
        for tr in base_trades:
            s = tr["sym"]
            a = by_sym[s]
            i_tr = ts_idx_by_sym[s].get(int(tr["et"]))
            if i_tr is None:
                continue
            sl_ratio = float(tr["risk"]) / max(1e-12, float(tr["ent"]))
            liq_res = _sim_fixed_short(a, i_tr, float(tr["risk"]), fee_bps=fee_bps, extra_sl_r=extra_sl_r)
            if liq_res is None:
                continue
            liq_r, _, _ = liq_res
            hr = (int(tr["et"]) % DAY) // 3600
            is_ny = 1 if 14 <= hr < 21 else 0
            atr_pct = float(a["atr"][i_tr]) / max(1e-12, float(a["cl"][i_tr]))
            de4 = (float(a["e4"][i_tr]) - float(a["cl"][i_tr])) / max(1e-12, float(a["e4"][i_tr]))
            # Match same symbol, same NY/off-NY session, >=48 bars (24h) away
            cands = [c for c in pool_map[s] if c[1] == is_ny and abs(c[0] - i_tr) >= 48]
            if not cands:
                continue
            # Sort by standardized L1 distance on (atr_pct, de4) and take up to 5 closest controls
            cands.sort(key=lambda c: abs(c[2] - atr_pct) / max(1e-6, atr_pct) + abs(c[3] - de4) / 0.05)
            chosen = cands[:5]
            ctrl_rs = []
            for ci, _, _, _ in chosen:
                c_sd = float(a["cl"][ci]) * sl_ratio  # equal % stop distance as treatment trade
                cr = _sim_fixed_short(a, ci, c_sd, fee_bps=fee_bps, extra_sl_r=extra_sl_r)
                if cr is not None:
                    ctrl_rs.append(cr[0])
            if not ctrl_rs:
                continue
            pairs.append({
                "day": int(tr["et"]) // DAY,
                "sym": s,
                "liq_r": liq_r,
                "ctrl_r": float(np.mean(ctrl_rs)),
                "delta_r": liq_r - float(np.mean(ctrl_rs)),
            })
        if not pairs:
            return {"label": label, "fee_bps": fee_bps, "extra_sl_r": extra_sl_r, "paired_n": 0}
        df = pd.DataFrame(pairs)
        day_d = df.groupby("day")["delta_r"].mean().to_numpy()
        day_l = df.groupby("day")["liq_r"].mean().to_numpy()
        day_c = df.groupby("day")["ctrl_r"].mean().to_numpy()
        boot_5d = _block_boot_ci(day_d, block_len=5)
        boot_10d = _block_boot_ci(day_d, block_len=10)
        return {
            "label": label,
            "fee_bps": fee_bps,
            "extra_sl_r": extra_sl_r,
            "paired_n": int(len(df)),
            "days": int(len(day_d)),
            "liq_mean_r": round(float(df["liq_r"].mean()), 4),
            "ctrl_mean_r": round(float(df["ctrl_r"].mean()), 4),
            "delta_mean_r": round(float(df["delta_r"].mean()), 4),
            "liq_total_r": round(float(df["liq_r"].sum()), 2),
            "ctrl_total_r": round(float(df["ctrl_r"].sum()), 2),
            "delta_total_r": round(float(df["delta_r"].sum()), 2),
            "day_mean_liq_r": round(float(day_l.mean()), 4),
            "day_mean_ctrl_r": round(float(day_c.mean()), 4),
            "day_boot_5d": boot_5d,
            "day_boot_10d": boot_10d,
        }

    out = {
        "window_assets": len(fast),
        "base_trades": len(base_trades),
        "tests": [
            _run_paired(ctrl_pools, "PLAIN_TREND_SHORT_MATCHED", fee_bps=4.0, extra_sl_r=0.0),
            _run_paired(ctrl_pools, "PLAIN_TREND_SHORT_MATCHED_STRESS", fee_bps=10.0, extra_sl_r=0.10),
            _run_paired(wick_pools, "WICK_BOS_NOLIQSPIKE_MATCHED", fee_bps=4.0, extra_sl_r=0.0),
            _run_paired(wick_pools, "WICK_BOS_NOLIQSPIKE_MATCHED_STRESS", fee_bps=10.0, extra_sl_r=0.10),
        ],
    }
    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()

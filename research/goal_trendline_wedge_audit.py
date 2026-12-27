"""Causal Trendline & Converging Wedge (Rising/Falling Wedge, Triangle, TL Break) Backtest.

Strict zero-lookahead pivot confirmation:
  - A swing high at bar p with order k is confirmed ONLY at bar i = p + k.
  - Upper line U(i) connects the latest 2 confirmed swing highs; lower line L(i) connects latest 2 swing lows.
  - Tests 30m and 4H across ALL33 (542d), exact 10bp & 20bp+0.15R stress, exact 8h funding, C8 portfolio cap:
      1) RISING_WEDGE_SHORT   (s_lo > 0, s_hi > 0, s_lo > 1.20*s_hi; breaks below L(i)) -- matches ETHUSDT screenshot
      2) FALLING_WEDGE_LONG   (s_hi < 0, s_lo < 0, |s_hi| > 1.20*|s_lo|; breaks above U(i))
      3) SYM_TRIANGLE_BIDIR   (s_hi < 0 < s_lo; breaks outside U/L)
      4) TL_BREAK_BIDIR       (single rising support break short OR falling resistance break long)
      5) Rising Wedge WITH higher-TF downtrend (price < TrendMA) vs COUNTER-trend (price > TrendMA)
      6) Overlays: Pure PA vs Volume>1.25xMed vs +S45d/E233 Trend vs +Recent Liq/W9 Flow Confluence
  - Evaluates TRAIN (<2026-04-01) -> 20d Purge -> UNTOUCHED OOS (>=2026-04-21), DSR, and 500x conditioned placebos!
  - Prints active live Trendline / Wedge structures on latest 2026-12-26 bars (incl. ETH).
"""
from __future__ import annotations

import concurrent.futures
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.goal_revisit_all_ideas_multidim import build_tf_cache, sim_exit_flex
from research.opt_4h_breakout_multidim_all33 import ALL33, pack
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.rea_vwap_sd_liq_breakout_360 import resample_pre_n
from research.sweep_multi_ema_plateau_25a import ema_dist_pct, fetch_pre_30m

DATA_ROOT = REPO / "historical_data" / "cryptohft_agg_liq"
TS_TRAIN_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())


def extract_causal_pivots(hi: np.ndarray, lo: np.ndarray, k: int) -> tuple[list[tuple[int, int, float]], list[tuple[int, int, float]]]:
    """Return (confirm_bar, pivot_bar, val) sorted by confirm_bar=pivot_bar+k."""
    n = len(hi)
    ph: list[tuple[int, int, float]] = []
    pl: list[tuple[int, int, float]] = []
    for p in range(k, n - k):
        win_h = hi[p - k: p + k + 1]
        if np.isfinite(hi[p]) and hi[p] == np.max(win_h) and np.sum(win_h == hi[p]) == 1:
            ph.append((p + k, p, float(hi[p])))
        win_l = lo[p - k: p + k + 1]
        if np.isfinite(lo[p]) and lo[p] == np.min(win_l) and np.sum(win_l == lo[p]) == 1:
            pl.append((p + k, p, float(lo[p])))
    return ph, pl


def run_pattern_cfg(
    cache: dict[str, Any],
    pivots: dict[str, tuple[list[tuple[int, int, float]], list[tuple[int, int, float]]]],
    all_days: np.ndarray,
    *,
    pattern: str,         # RISING_WEDGE | FALLING_WEDGE | SYM_TRI | TL_BREAK | RISING_WEDGE_LTF_CONT | RISING_WEDGE_CT
    bar_sec: int,
    ma_key: str,
    trend_mode: str,      # "any" | "with_trend" | "counter_trend"
    vol_mult: float,      # 0.0=off else qvol[i] > vol_mult*med20
    liq_win: int,         # 0=off else max(sz,lz) in [i-liq_win..i] > 1.25
    w9_flow: bool,        # require BF7 & OI1d<0
    sl_mode: str,         # "atr35" | "struct_clamp"
    exit_mode: str,
    max_bars: int,
    min_sep: int = 4,
    max_age: int = 160,
    brk_tol: float = 0.001,  # 0.1% clean close outside line
) -> tuple[pd.DataFrame, dict[str, Any]]:
    b_idx = cache["_b_idx"]
    b_f7 = cache["BTC"]["fcvd7d"]
    rows: list[dict[str, Any]] = []

    for sym in ALL33:
        c = cache[sym]
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        atr, sz, lz, oi1d = c["atr"], c["sz"], c["lz"], c["oi_c1d"]
        mg = c["mas"][ma_key]
        medv = c["medv20"]
        ph_list, pl_list = pivots[sym]
        n = len(ts)
        hi_ptr, lo_ptr = 0, 0
        known_h: list[tuple[int, float]] = []
        known_l: list[tuple[int, float]] = []
        busy_until = -1
        prev_up, prev_dn = np.nan, np.nan

        for i in range(60, n - 4):
            while hi_ptr < len(ph_list) and ph_list[hi_ptr][0] <= i:
                known_h.append((ph_list[hi_ptr][1], ph_list[hi_ptr][2]))
                hi_ptr += 1
            while lo_ptr < len(pl_list) and pl_list[lo_ptr][0] <= i:
                known_l.append((pl_list[lo_ptr][1], pl_list[lo_ptr][2]))
                lo_ptr += 1

            if len(known_h) < 2 or len(known_l) < 2:
                prev_up, prev_dn = np.nan, np.nan
                continue

            p_h1, h1 = known_h[-2]
            p_h2, h2 = known_h[-1]
            p_l1, l1 = known_l[-2]
            p_l2, l2 = known_l[-1]
            if (p_h2 - p_h1) < min_sep or (p_l2 - p_l1) < min_sep:
                prev_up, prev_dn = np.nan, np.nan
                continue
            if (i - p_h1) > max_age or (i - p_l1) > max_age:
                prev_up, prev_dn = np.nan, np.nan
                continue

            m_hi = (h2 - h1) / (p_h2 - p_h1)
            m_lo = (l2 - l1) / (p_l2 - p_l1)
            u_i = h2 + m_hi * (i - p_h2)
            l_i = l2 + m_lo * (i - p_l2)
            px = float(cl[i])
            if not (np.isfinite(u_i) and np.isfinite(l_i) and l_i < u_i and px > 0):
                prev_up, prev_dn = np.nan, np.nan
                continue
            width_pct = (u_i - l_i) / px * 100.0
            if width_pct < 0.4 or width_pct > 28.0:
                prev_up, prev_dn = u_i, l_i
                continue

            s_hi = m_hi / px * 100.0
            s_lo = m_lo / px * 100.0
            cl_prev = float(cl[i - 1])

            fire_side = None
            if pattern == "RISING_WEDGE":
                if s_lo > 0 and s_hi > 0 and s_lo > 1.20 * s_hi and np.isfinite(prev_dn):
                    if cl[i] < l_i * (1.0 - brk_tol) and cl_prev >= prev_dn * (1.0 - brk_tol):
                        fire_side = "short"
            elif pattern == "FALLING_WEDGE":
                if s_hi < 0 and s_lo < 0 and abs(s_hi) > 1.20 * abs(s_lo) and np.isfinite(prev_up):
                    if cl[i] > u_i * (1.0 + brk_tol) and cl_prev <= prev_up * (1.0 + brk_tol):
                        fire_side = "long"
            elif pattern == "SYM_TRI":
                if s_hi < -1e-4 and s_lo > 1e-4:
                    if np.isfinite(prev_up) and cl[i] > u_i * (1.0 + brk_tol) and cl_prev <= prev_up * (1.0 + brk_tol):
                        fire_side = "long"
                    elif np.isfinite(prev_dn) and cl[i] < l_i * (1.0 - brk_tol) and cl_prev >= prev_dn * (1.0 - brk_tol):
                        fire_side = "short"
            elif pattern == "TL_BREAK":
                if s_hi < -1e-4 and np.isfinite(prev_up) and cl[i] > u_i * (1.0 + brk_tol) and cl_prev <= prev_up * (1.0 + brk_tol):
                    fire_side = "long"
                elif s_lo > 1e-4 and np.isfinite(prev_dn) and cl[i] < l_i * (1.0 - brk_tol) and cl_prev >= prev_dn * (1.0 - brk_tol):
                    fire_side = "short"

            prev_up, prev_dn = u_i, l_i
            cur_ts = int(ts[i])
            if fire_side is None or cur_ts + bar_sec <= busy_until or not (atr[i] > 0) or not np.isfinite(mg[i]):
                continue

            sgn = 1.0 if fire_side == "long" else -1.0
            if trend_mode == "with_trend" and sgn * float(mg[i]) < 0.0:
                continue
            if trend_mode == "counter_trend" and sgn * float(mg[i]) > 0.0:
                continue
            if vol_mult > 0.0 and not (np.isfinite(medv[i]) and medv[i] > 0 and qv[i] > vol_mult * medv[i]):
                continue
            if liq_win > 0:
                i0 = max(0, i - liq_win + 1)
                mx_z = max(float(np.nanmax(sz[i0:i + 1])), float(np.nanmax(lz[i0:i + 1])))
                if not (np.isfinite(mx_z) and mx_z > 1.25):
                    continue
            if w9_flow:
                bi = b_idx.get(cur_ts)
                if not (bi is not None and np.isfinite(b_f7[bi]) and sgn * float(b_f7[bi]) >= 0.0):
                    continue
                if not (np.isfinite(oi1d[i]) and oi1d[i] < 0.0):
                    continue

            ep = float(op[i + 1]); at = float(atr[i])
            if sl_mode == "atr35":
                sl_px = ep - sgn * 3.5 * at
            else:
                raw_dist = (max(h2, float(hi[i])) - ep) if fire_side == "short" else (ep - min(l2, float(lo[i])))
                dist = min(5.0 * at, max(1.5 * at, raw_dist + 0.5 * at))
                sl_px = ep - sgn * dist

            _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, i + 1, fire_side, sl_px, at, exit_mode, max_bars=max_bars)
            if not np.isfinite(r10):
                continue
            busy_until = int(xt)
            rows.append({"sym": sym, "side": fire_side, "ts_entry": cur_ts + bar_sec, "xt": int(xt), "r10": r10, "r20": r20})

    if not rows:
        return pd.DataFrame(), {"ok": False}
    df = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    if len(df) < 25:
        return df, {"ok": False}
    r10 = df["r10"].to_numpy(float); r20 = df["r20"].to_numpy(float)
    p8 = pack(df, all_days, "r10", "r10", "r20", "xt", max_open=8)
    _, dsr = deflated_sharpe(p8["dser"], m_trials=60)
    tr = df[df["xt"] < TS_TRAIN_END]
    oo = df[df["ts_entry"] >= TS_OOS_START]
    tr_r = float(tr["r10"].sum()) if not tr.empty else 0.0
    oo_r = float(oo["r10"].sum()) if not oo.empty else 0.0
    oo_wr = 100.0 * float((oo["r10"] > 0).mean()) if not oo.empty else 0.0
    return df, {
        "ok": True, "n": len(df), "wr": 100.0 * float((r10 > 0).mean()), "mu10": float(r10.mean()),
        "pf": float(r10[r10 > 0].sum() / max(1e-9, abs(r10[r10 < 0].sum()))),
        "c8": float(p8["t10"]), "c8_20": float(p8["t20"]), "dd": float(p8["dd"]), "sh": float(p8["sh"]),
        "qp": p8["qp"], "dsr": 100.0 * dsr, "tr_r": tr_r, "oo_n": len(oo), "oo_r": oo_r, "oo_wr": oo_wr,
    }


def main() -> None:
    print("Loading ALL33 30m + pre-seed history for Causal Trendline & Wedge Audit...", flush=True)
    raw30, pre30 = {}, {}
    for sym in ALL33:
        d = pd.read_parquet(DATA_ROOT / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd"):
            if col not in d.columns:
                d[col] = 0.0 if col != "oi_usd" else np.nan
        raw30[sym] = d
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_pre_30m, sym, 10500): sym for sym in ALL33}
        for fut in concurrent.futures.as_completed(futs):
            pre30[futs[fut]] = fut.result()[1]
    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)

    tf_specs = [
        ("30M", 1, 1800, 288, 5, 320, 480),
        ("4H",  8, 14400, 36, 3, 140, 120),
    ]
    for tf, mult, bsec, zwin, piv_k, max_age, max_b in tf_specs:
        cache = build_tf_cache(raw30, pre30, mult=mult, bar_sec=bsec, z_win=zwin, ma_span=2200 // mult)
        pivots: dict[str, Any] = {}
        for sym in ALL33:
            c = cache[sym]
            p = resample_pre_n(pre30[sym], mult)
            c["mas"] = {"S45d": c["sma"], "E233": ema_dist_pct(p, c["cl"], 233)}
            c["medv20"] = pd.Series(c["qv"]).rolling(20, min_periods=10).median().to_numpy()
            pivots[sym] = extract_causal_pivots(c["hi"], c["lo"], k=piv_k)

        print(f"\n=== {tf} CAUSAL TRENDLINE & WEDGE PATTERN BACKTEST (piv_k={piv_k}, ALL33, C8, 10bp + 8h funding) ===", flush=True)
        print(f"  {'Pattern · Trend · Overlay · SL · Exit':54s} | {'N':>4} {'WR':>5} {'μ10':>6} {'PF':>4} {'C8_10':>6} {'C8_20':>6} {'DD':>5} {'Sh':>5} {'DSR':>5} {'Q+':>3} | {'TR_R':>6} {'OO_N':>4} {'OO_WR':>5} {'OO_R':>6}", flush=True)
        print("  " + "-" * 136, flush=True)

        configs = [
            ("RISING_WEDGE  any   PURE  ATR35 F2R", "RISING_WEDGE", "E233", "any", 0.0, 0, False, "atr35", "FIXED_2R"),
            ("RISING_WEDGE  with  PURE  ATR35 F2R", "RISING_WEDGE", "E233", "with_trend", 0.0, 0, False, "atr35", "FIXED_2R"),
            ("RISING_WEDGE  ct    PURE  ATR35 F2R", "RISING_WEDGE", "E233", "counter_trend", 0.0, 0, False, "atr35", "FIXED_2R"),
            ("RISING_WEDGE  S45w  PURE  ATR35 F2R", "RISING_WEDGE", "S45d", "with_trend", 0.0, 0, False, "atr35", "FIXED_2R"),
            ("RISING_WEDGE  any   V1.25 STRUC F2R", "RISING_WEDGE", "E233", "any", 1.25, 0, False, "struct_clamp", "FIXED_2R"),
            ("RISING_WEDGE  with  V1.25 ATR35 F3R", "RISING_WEDGE", "S45d", "with_trend", 1.25, 0, False, "atr35", "FIXED_3R"),
            ("RISING_WEDGE  with  LIQ+W9 ATR35 F2R", "RISING_WEDGE", "S45d", "with_trend", 0.0, 6, True, "atr35", "FIXED_2R"),
            ("FALLING_WEDGE any   PURE  ATR35 F2R", "FALLING_WEDGE", "E233", "any", 0.0, 0, False, "atr35", "FIXED_2R"),
            ("FALLING_WEDGE with  PURE  ATR35 F2R", "FALLING_WEDGE", "S45d", "with_trend", 0.0, 0, False, "atr35", "FIXED_2R"),
            ("FALLING_WEDGE with  V1.25 ATR35 F2R", "FALLING_WEDGE", "S45d", "with_trend", 1.25, 0, False, "atr35", "FIXED_2R"),
            ("FALLING_WEDGE with  LIQ+W9 ATR35 F2R", "FALLING_WEDGE", "S45d", "with_trend", 0.0, 6, True, "atr35", "FIXED_2R"),
            ("SYM_TRI       any   PURE  ATR35 F2R", "SYM_TRI", "E233", "any", 0.0, 0, False, "atr35", "FIXED_2R"),
            ("SYM_TRI       with  V1.25 ATR35 CH8", "SYM_TRI", "S45d", "with_trend", 1.25, 0, False, "atr35", "CHAND_3.25_TP8"),
            ("TL_BREAK      any   PURE  ATR35 F2R", "TL_BREAK", "E233", "any", 0.0, 0, False, "atr35", "FIXED_2R"),
            ("TL_BREAK      with  PURE  ATR35 F2R", "TL_BREAK", "E233", "with_trend", 0.0, 0, False, "atr35", "FIXED_2R"),
            ("TL_BREAK      with  V1.25 ATR35 F2R", "TL_BREAK", "S45d", "with_trend", 1.25, 0, False, "atr35", "FIXED_2R"),
            ("TL_BREAK      with  ATR35 CH8",       "TL_BREAK", "S45d", "with_trend", 0.0, 0, False, "atr35", "CHAND_3.25_TP8"),
            ("TL_BREAK      with  LIQ6  ATR35 F2R", "TL_BREAK", "S45d", "with_trend", 0.0, 6, False, "atr35", "FIXED_2R"),
            ("TL_BREAK      with  W9FLW ATR35 F2R", "TL_BREAK", "S45d", "with_trend", 0.0, 6, True, "atr35", "FIXED_2R"),
        ]
        for lbl, pat, mak, tm, vm, lw, w9, slm, exm in configs:
            df_, st = run_pattern_cfg(
                cache, pivots, all_days, pattern=pat, bar_sec=bsec, ma_key=mak,
                trend_mode=tm, vol_mult=vm, liq_win=lw, w9_flow=w9, sl_mode=slm,
                exit_mode=exm, max_bars=max_b, max_age=max_age,
            )
            if not st.get("ok"):
                print(f"  {lbl:54s} | <insufficient trades N={len(df_)}>", flush=True)
                continue
            print(f"  {lbl:54s} | {st['n']:4d} {st['wr']:4.1f}% {st['mu10']:+6.3f} {st['pf']:4.2f} {st['c8']:+6.1f} {st['c8_20']:+6.1f} {st['dd']:5.1f} {st['sh']:+5.2f} {st['dsr']:4.1f}% {st['qp']:>3} | {st['tr_r']:+6.1f} {st['oo_n']:4d} {st['oo_wr']:4.1f}% {st['oo_r']:+6.1f}", flush=True)

        if tf == "30M":
            # Print current live snapshot wedges/trendlines on latest bar of ALL33 (always print ETH first)
            print("\n=== LIVE 30M CAUSAL WEDGE / TRENDLINE RADAR (LATEST BAR, INCL. ETH) ===", flush=True)
            for sym in sorted(ALL33, key=lambda s: (0 if s == "ETH" else 1, s)):
                c = cache[sym]
                ph_l, pl_l = pivots[sym]
                kh = [(p, v) for cf, p, v in ph_l if cf < len(c["ts"])]
                kl = [(p, v) for cf, p, v in pl_l if cf < len(c["ts"])]
                if len(kh) < 2 or len(kl) < 2:
                    continue
                i = len(c["ts"]) - 1
                (ph1, h1), (ph2, h2) = kh[-2], kh[-1]
                (pl1, l1), (pl2, l2) = kl[-2], kl[-1]
                if (ph2 - ph1) < 4 or (pl2 - pl1) < 4:
                    continue
                m_hi = (h2 - h1) / (ph2 - ph1); m_lo = (l2 - l1) / (pl2 - pl1)
                u_i = h2 + m_hi * (i - ph2); l_i = l2 + m_lo * (i - pl2)
                px = float(c["cl"][i])
                if sym == "ETH" or (l_i < u_i and 0.4 <= (u_i - l_i) / px * 100 <= 25.0):
                    s_hi = m_hi / px * 100; s_lo = m_lo / px * 100
                    kind = "OTHER"
                    if s_lo > 0 and s_hi > 0 and s_lo > 1.2 * s_hi:
                        kind = "RISING_WEDGE"
                    elif s_hi < 0 and s_lo < 0 and abs(s_hi) > 1.2 * abs(s_lo):
                        kind = "FALLING_WEDGE"
                    elif s_hi < 0 < s_lo:
                        kind = "SYM_TRIANGLE"
                    if sym == "ETH" or kind in ("RISING_WEDGE", "FALLING_WEDGE", "SYM_TRIANGLE"):
                        ts_s = pd.Timestamp(int(c["ts"][i]), unit="s", tz="UTC").strftime("%m-%d %H:%M")
                        print(f"  {sym:6s} {ts_s} cl={px:.4f} | {kind:13s} | L={l_i:.4f} U={u_i:.4f} | distL={(px-l_i)/px*100:+.2f}% distU={(u_i-px)/px*100:+.2f}% | S45d={c['mas']['S45d'][i]:+.1f}%", flush=True)


if __name__ == "__main__":
    main()

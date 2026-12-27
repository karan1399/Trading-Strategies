#!/usr/bin/env python3
"""Strict Causal Multi-Asset Backtest of Gianluca Bruni ('videoplayback.mp4') Strategy Concepts.

Encodes exact rules extracted from the full 2h42m audio + whiteboard review:
  1. Mono-timeframe 15M Market Structure (P=Peripheral, A=Actual, last 2 BODY-CLOSE breakouts; causal pivot k=3).
  2. Directional Potential: follow A until wick touches P's 75% retracement zone, then switch bias to P.
  3. Triple Print Supply/Demand Zone: pullback before breakout must contain >= 3 'valid' opposite-color candles
     (|close - open| > max(upper_wick, lower_wick)); zone spans the latest 3 valid pullback candles.
  4. Entry variants:
       - TP_TOUCH: retest of zone edge (SL at far edge + 0.25*ATR14), exact intrabar SL-first
       - TP_CONFIRM: wick taps zone + bar closes in bias direction -> enter at next 15M bar OPEN
  5. Wick-Gap Filter Sweep (gap / ATR14 normalized analog of Bruni's 0.1..0.6 pip inverted-U check).
  6. Target Sweep (IS-selected TP in {1.0, 1.5, 2.0, 2.5, 3.0, 3.5}R, +/- BE@1.0R).
  7. Statistical Diagnostics:
       - IS (<2026-04-01) -> OOS (>=2026-04-21) across BF32, untouched EXT40, and COMM7 (metals/oil check!)
       - Exact 8h funding, 20bp RT taker fee (+ stress 30bp + 0.15R stop slip)
       - Chunk consistency (10 chunks), PF ex-best-trade, Autocorrelation WR(W|W) vs WR(W|L)
       - Causal GARCH(1,1) 4-regime (Calm/Middle/High/Extreme) + OOS test of Bruni's Calm-regime FLIP!
       - Poison-after-T zero-lookahead proof.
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

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from coinglass_live_3058.engine import BF_COMM_7, BF_CRYPTO_32
from research.rea_redteam_and_spotperp_audit import deflated_sharpe

DATA_15M = REPO / "historical_data" / "cryptohft_agg_liq" / "15M"
DATA_4H = REPO / "historical_data" / "cryptohft_agg_liq" / "4H"
UNI_JSON = REPO / "research" / "brightfunded_delta_universe.json"
OUT_JSON = REPO / "coinglass_live_3058" / "data" / "runtime" / "bruni_video_backtest.json"

TS_IS_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())
TS_POISON = int(pd.Timestamp("2026-06-01T00:00:00Z").timestamp())


def _atr14(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray) -> np.ndarray:
    n = len(cl)
    tr = np.empty(n, dtype=float)
    tr[0] = hi[0] - lo[0]
    tr[1:] = np.maximum.reduce([hi[1:] - lo[1:], np.abs(hi[1:] - cl[:-1]), np.abs(lo[1:] - cl[:-1])])
    return pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy(float)


def _sim_bruni_symbol(
    sym: str,
    df: pd.DataFrame,
    *,
    mode: str = "PA75",          # "A_ONLY", "PA75", "ALIGNED"
    entry_mode: str = "CONFIRM", # "CONFIRM" (next open after close rejection) or "TOUCH"
    tp_r: float = 2.0,
    be_at_1r: bool = False,
    min_wick_gap_atr: float = 0.0,
    pivot_k: int = 3,
    max_zone_age: int = 96,      # 24h on 15M bars
    max_hold: int = 96,          # 24h max hold
    fee_bp_rt: float = 20.0,
    sl_slip_r: float = 0.05,
    is_comm: bool = False,
    use_triple_print: bool = True,
) -> list[dict[str, Any]]:
    ts = df["ts"].to_numpy(np.int64)
    if ts.size and ts.max() > 1e12:
        ts = ts // 1000
    op = df["open"].to_numpy(float)
    hi = df["high"].to_numpy(float)
    lo = df["low"].to_numpy(float)
    cl = df["close"].to_numpy(float)
    fb = np.nan_to_num(df["fund_bp"].to_numpy(float), nan=0.0) if "fund_bp" in df.columns else np.zeros(len(ts))
    n = len(ts)
    if n < 300:
        return []

    atr = _atr14(hi, lo, cl)
    body = np.abs(cl - op)
    up_w = hi - np.maximum(op, cl)
    lo_w = np.minimum(op, cl) - lo
    is_valid_candle = body > np.maximum(up_w, lo_w)
    is_bull = cl > op
    is_bear = cl < op

    # State: confirmed swing highs/lows, last 2 body-close breakouts (P, A)
    sw_hi_idx = -1
    sw_hi_px = np.nan
    sw_lo_idx = -1
    sw_lo_px = np.nan

    # Each leg tuple: (dir, origin_idx, origin_px, end_idx, end_px)
    p_leg: tuple[int, int, float, int, float] | None = None
    a_leg: tuple[int, int, float, int, float] | None = None
    p_75_touched = False

    # Active zone: (dir, z_lo, z_hi, sl_px, created_i, wick_gap_atr)
    active_zone: tuple[int, float, float, float, int, float] | None = None
    trades: list[dict[str, Any]] = []
    busy_until = -1

    def _find_triple_print(z_dir: int, i_start: int, i_end: int) -> tuple[float, float, float, float] | None:
        # Bullish zone (demand): >= 3 valid bearish pullback candles inside [i_start, i_end]
        # Bearish zone (supply): >= 3 valid bullish pullback candles
        if not use_triple_print:
            if i_end <= i_start:
                return None
            # Baseline without Triple Print: use last 3 pullback bars of opposite color
            cand = [k for k in range(i_start, i_end + 1) if (is_bear[k] if z_dir == 1 else is_bull[k])]
            if len(cand) < 1:
                return None
            sel = cand[-3:]
        else:
            cand = [k for k in range(i_start, i_end + 1) if is_valid_candle[k] and (is_bear[k] if z_dir == 1 else is_bull[k])]
            if len(cand) < 3:
                return None
            sel = cand[-3:]
        z_lo = float(np.min(lo[sel]))
        z_hi = float(np.max(hi[sel]))
        if not (math.isfinite(z_lo) and math.isfinite(z_hi) and z_hi > z_lo):
            return None
        at_v = float(atr[i_end])
        if not math.isfinite(at_v) or at_v <= 0:
            return None
        sl_px = (z_lo - 0.25 * at_v) if z_dir == 1 else (z_hi + 0.25 * at_v)
        # Wick gap: min distance between SL-side wicks of prior 20 bars (normalized by ATR14)
        w0 = max(0, sel[0] - 20)
        w_vals = np.sort(lo[w0:i_end + 1]) if z_dir == 1 else np.sort(hi[w0:i_end + 1])
        gaps = np.diff(w_vals)
        min_gap = float(np.min(gaps[gaps > 0])) / at_v if np.any(gaps > 0) else 0.0
        return z_lo, z_hi, sl_px, min_gap

    def _run_trade(entry_i: int, side: int, ep: float, sl_px: float, wg: float) -> tuple[int, dict[str, Any] | None]:
        dist = side * (ep - sl_px)
        if dist <= 1e-12 or ep <= 0 or (dist / ep) < 0.0015 or (dist / ep) > 0.08:
            return entry_i, None
        tp_px = ep + side * tp_r * dist
        cur_sl = sl_px
        end_j = min(n - 1, entry_i + max_hold)
        ex_j = end_j
        ex_px = float(cl[end_j])
        stop_hit = False
        f_drag = 0.0
        be_moved = False
        for j in range(entry_i, end_j + 1):
            if int(ts[j]) % 28800 == 0:
                if is_comm:
                    f_drag += (2.0 / 3.0) / 10000.0
                else:
                    f_drag += side * (float(fb[j]) / 10000.0)
            op_j, hi_j, lo_j = float(op[j]), float(hi[j]), float(lo[j])
            if (side == 1 and lo_j <= cur_sl) or (side == -1 and hi_j >= cur_sl):
                ex_px = min(cur_sl, op_j) if side == 1 else max(cur_sl, op_j)
                ex_j = j
                stop_hit = True
                break
            if (side == 1 and hi_j >= tp_px) or (side == -1 and lo_j <= tp_px):
                ex_px = tp_px
                ex_j = j
                break
            if be_at_1r and not be_moved:
                if (side == 1 and hi_j >= ep + dist) or (side == -1 and lo_j <= ep - dist):
                    cur_sl = ep
                    be_moved = True
        rp = dist / ep
        gross_r = (side * (ex_px - ep)) / dist
        fee_r = (fee_bp_rt / 10000.0) / rp
        fund_r = f_drag / rp
        slip_r = sl_slip_r if (stop_hit and gross_r <= 0.0) else 0.0
        r_net = gross_r - fee_r - fund_r - slip_r
        # Symmetric flipped PnL (gross inverted minus costs) for Bruni Calm-flip check!
        r_flip = (-gross_r) - fee_r + fund_r - (sl_slip_r if gross_r > 0 else 0.0)
        return ex_j, {
            "sym": sym,
            "side": "long" if side == 1 else "short",
            "entry_ts": int(ts[entry_i]),
            "exit_ts": int(ts[ex_j]),
            "r_net": float(r_net),
            "r_gross": float(gross_r),
            "r_flip_net": float(r_flip),
            "wick_gap_atr": round(wg, 4),
            "hb": ex_j - entry_i + 1,
        }

    for i in range(2 * pivot_k + 20, n - 2):
        # 1) Strictly causal pivot confirmation at p = i - pivot_k
        p = i - pivot_k
        if hi[p] > float(np.max(hi[p - pivot_k:p])) and hi[p] >= float(np.max(hi[p + 1:p + pivot_k + 1])):
            sw_hi_idx, sw_hi_px = p, float(hi[p])
        if lo[p] < float(np.min(lo[p - pivot_k:p])) and lo[p] <= float(np.min(lo[p + 1:p + pivot_k + 1])):
            sw_lo_idx, sw_lo_px = p, float(lo[p])

        # 2) Check 75% retracement touch of Peripheral leg (wick allowed!)
        if p_leg is not None and not p_75_touched:
            pd_, _, p_orig, _, p_end = p_leg
            if pd_ == 1:
                lvl75 = p_end - 0.75 * (p_end - p_orig)
                if lo[i] <= lvl75:
                    p_75_touched = True
            else:
                lvl75 = p_end + 0.75 * (p_orig - p_end)
                if hi[i] >= lvl75:
                    p_75_touched = True

        # 3) Body-close Breakout of Structure (BOS)
        bos_dir = 0
        bos_origin = -1
        if math.isfinite(sw_hi_px) and cl[i] > sw_hi_px and cl[i - 1] <= sw_hi_px:
            bos_dir = 1
            bos_origin = sw_hi_idx + int(np.argmin(lo[sw_hi_idx:i + 1]))
            sw_hi_px = np.nan  # consumed
        elif math.isfinite(sw_lo_px) and cl[i] < sw_lo_px and cl[i - 1] >= sw_lo_px:
            bos_dir = -1
            bos_origin = sw_lo_idx + int(np.argmax(hi[sw_lo_idx:i + 1]))
            sw_lo_px = np.nan

        if bos_dir != 0:
            orig_px = float(lo[bos_origin]) if bos_dir == 1 else float(hi[bos_origin])
            end_px = float(hi[i]) if bos_dir == 1 else float(lo[i])
            p_leg = a_leg
            a_leg = (bos_dir, bos_origin, orig_px, i, end_px)
            p_75_touched = False

            # Directional Potential bias
            bias = 0
            if a_leg is not None:
                if mode == "A_ONLY":
                    bias = a_leg[0]
                elif mode == "ALIGNED":
                    bias = a_leg[0] if (p_leg is not None and p_leg[0] == a_leg[0]) else 0
                else:  # PA75
                    if p_leg is None or p_leg[0] == a_leg[0]:
                        bias = a_leg[0]
                    else:
                        bias = p_leg[0] if p_75_touched else a_leg[0]

            if bias == bos_dir and bos_origin < i:
                zp = _find_triple_print(bos_dir, bos_origin, i - 1)
                if zp is not None:
                    z_lo, z_hi, sl_px, wg = zp
                    if wg >= min_wick_gap_atr:
                        active_zone = (bos_dir, z_lo, z_hi, sl_px, i, wg)

        # 4) Active zone retest entry check (after zone creation, not expired, not busy)
        if active_zone is not None:
            z_dir, z_lo, z_hi, sl_px, z_i, wg = active_zone
            if i - z_i > max_zone_age:
                active_zone = None
            elif i > z_i and i >= busy_until:
                # Invalidation if close breaks through SL edge
                if (z_dir == 1 and cl[i] < sl_px) or (z_dir == -1 and cl[i] > sl_px):
                    active_zone = None
                    continue
                touched = (lo[i] <= z_hi and hi[i] >= z_lo)
                if touched:
                    if entry_mode == "TOUCH":
                        ep = min(float(op[i]), z_hi) if z_dir == 1 else max(float(op[i]), z_lo)
                        if (z_dir == 1 and ep > sl_px) or (z_dir == -1 and ep < sl_px):
                            ex_j, tr = _run_trade(i, z_dir, ep, sl_px, wg)
                            if tr is not None:
                                trades.append(tr)
                                busy_until = ex_j + 1
                            active_zone = None
                    else:  # CONFIRM: candle taps zone and closes in bias direction -> enter at op[i+1]
                        confirmed = (cl[i] > op[i] and cl[i] >= z_hi) if z_dir == 1 else (cl[i] < op[i] and cl[i] <= z_lo)
                        if confirmed:
                            ep = float(op[i + 1])
                            if (z_dir == 1 and ep > sl_px) or (z_dir == -1 and ep < sl_px):
                                ex_j, tr = _run_trade(i + 1, z_dir, ep, sl_px, wg)
                                if tr is not None:
                                    trades.append(tr)
                                    busy_until = ex_j + 1
                                active_zone = None
    return trades


def summarize(trades: list[dict[str, Any]], label: str, *, all_days: pd.DatetimeIndex) -> dict[str, Any]:
    if not trades:
        return {"label": label, "n": 0}
    df = pd.DataFrame(trades).sort_values("exit_ts").reset_index(drop=True)
    # Cap concurrent 8 positions for fair tradable portfolio comparison
    op_x: list[int] = []
    keep = []
    for idx, r in enumerate(df.sort_values(["entry_ts", "sym"]).itertuples(index=False)):
        op_x = [x for x in op_x if x > r.entry_ts]
        if len(op_x) >= 8:
            continue
        op_x.append(int(r.exit_ts))
        keep.append((int(r.entry_ts), int(r.exit_ts), float(r.r_net), float(r.r_flip_net)))
    if not keep:
        return {"label": label, "n": 0}
    kd = pd.DataFrame(keep, columns=["entry_ts", "exit_ts", "r_net", "r_flip_net"]).sort_values("exit_ts")
    ra = kd["r_net"].to_numpy(float)
    wins = ra > 0
    gp = float(ra[wins].sum())
    gl = float(abs(ra[~wins].sum()))
    pf = gp / max(1e-9, gl)
    r_nb = np.delete(ra, int(np.argmax(ra))) if len(ra) > 2 else ra
    pf_nb = float(r_nb[r_nb > 0].sum() / max(1e-9, abs(r_nb[r_nb <= 0].sum())))
    is_m = kd["entry_ts"].to_numpy(np.int64) < TS_IS_END
    oo_m = kd["entry_ts"].to_numpy(np.int64) >= TS_OOS_START
    days_e = pd.to_datetime(kd["exit_ts"], unit="s", utc=True).dt.floor("D")
    dr = kd.groupby(days_e)["r_net"].sum().reindex(all_days, fill_value=0.0)
    sh = float((dr.mean() / max(1e-12, dr.std(ddof=1))) * math.sqrt(365.0))
    oo_days = all_days[all_days >= pd.Timestamp("2026-04-21", tz="UTC")]
    sh_oo = float((dr.loc[oo_days].mean() / max(1e-12, dr.loc[oo_days].std(ddof=1))) * math.sqrt(365.0))
    # Autocorrelation check
    pw, cw = wins[:-1], wins[1:]
    wr_aw = 100.0 * float(cw[pw].mean()) if pw.any() else 0.0
    wr_al = 100.0 * float(cw[~pw].mean()) if (~pw).any() else 0.0
    chunks = np.array_split(wins, 10)
    c_wrs = [round(100.0 * float(c.mean()), 1) for c in chunks if len(c) > 0]
    wr_all = 100.0 * float(wins.mean())
    c_ok = sum(1 for w in c_wrs if abs(w - wr_all) <= 20.0)
    return {
        "label": label,
        "n": len(kd),
        "wr_pct": round(wr_all, 1),
        "exp_r": round(float(ra.mean()), 4),
        "tot_r": round(float(ra.sum()), 1),
        "is_r": round(float(ra[is_m].sum()), 1),
        "oos_r": round(float(ra[oo_m].sum()), 1),
        "pf": round(pf, 2),
        "pf_ex_best": round(pf_nb, 2),
        "sh_all": round(sh, 2),
        "sh_oos": round(sh_oo, 2),
        "wr_after_win": round(wr_aw, 1),
        "wr_after_loss": round(wr_al, 1),
        "autocorr_gap_pp": round(wr_aw - wr_al, 2),
        "chunks_ok": f"{c_ok}/{len(c_wrs)}",
    }


def garch_flip_test(trades: list[dict[str, Any]], btc_15m: pd.DataFrame) -> dict[str, Any]:
    """Causal GARCH(1,1) 4-regime test of Bruni's Calm-regime inverse flip (IS cuts -> blind OOS)."""
    from arch import arch_model
    d = btc_15m.copy()
    ts = d["ts"].to_numpy(np.int64)
    if ts.max() > 1e12:
        ts = ts // 1000
    d["ts"] = ts
    dm = d[d["ts"] % 86400 == 85500].sort_values("ts")  # 23:45 UTC daily close
    cl = dm["close"].to_numpy(float)
    dts = dm["ts"].to_numpy(np.int64)[1:]
    dret = np.diff(np.log(cl)) * 100.0
    is_i = int(np.searchsorted(dts, TS_IS_END, side="left"))
    fit = arch_model(dret, vol="Garch", p=1, q=1, mean="Zero", dist="normal").fit(last_obs=is_i, disp="off")
    om, al, be = float(fit.params["omega"]), float(fit.params["alpha[1]"]), float(fit.params["beta[1]"])
    sig2 = np.empty(len(dret))
    sig2[0] = float(np.var(dret[:max(20, is_i)]))
    for k in range(1, len(dret)):
        sig2[k] = om + al * dret[k - 1] ** 2 + be * sig2[k - 1]
    sig = np.sqrt(sig2)
    q25, q50, q75 = np.percentile(sig[20:is_i], [25, 50, 75])
    labs = ["Calm", "Middle", "High", "Extreme"]
    out: dict[str, Any] = {"IS": {l: [] for l in labs}, "OOS": {l: [] for l in labs}, "OOS_FLIP": {l: [] for l in labs}}
    for t in trades:
        j = int(np.searchsorted(dts, t["entry_ts"], side="right")) - 1
        if j < 20:
            continue
        sv = sig[j]
        reg = labs[0] if sv <= q25 else (labs[1] if sv <= q50 else (labs[2] if sv <= q75 else labs[3]))
        if t["entry_ts"] < TS_IS_END:
            out["IS"][reg].append(t["r_net"])
        elif t["entry_ts"] >= TS_OOS_START:
            out["OOS"][reg].append(t["r_net"])
            out["OOS_FLIP"][reg].append(t["r_flip_net"])
    return {
        "is_cuts": [round(float(x), 3) for x in (q25, q50, q75)],
        "IS": {l: {"n": len(v), "exp_r": round(float(np.mean(v)), 3) if v else None, "tot_r": round(float(np.sum(v)), 1)} for l, v in out["IS"].items()},
        "OOS": {l: {"n": len(v), "exp_r": round(float(np.mean(v)), 3) if v else None, "tot_r": round(float(np.sum(v)), 1)} for l, v in out["OOS"].items()},
        "OOS_FLIP_IF_SHORTED": {l: {"n": len(v), "exp_r": round(float(np.mean(v)), 3) if v else None, "tot_r": round(float(np.sum(v)), 1)} for l, v in out["OOS_FLIP"].items()},
    }


def main() -> None:
    t0 = time.time()
    uni = json.loads(UNI_JSON.read_text(encoding="utf-8"))
    bf32 = sorted(uni["bf_crypto_cache"])
    comm7 = sorted(uni["bf_commodities_cache"])

    # Build untouched EXT40 universe (40 liquid non-BF crypto coins)
    ext_c = []
    for p in sorted(DATA_4H.glob("*.parquet")):
        s = p.stem
        if s in BF_CRYPTO_32 or s in BF_COMM_7:
            continue
        p15 = DATA_15M / f"{s}.parquet"
        if not p15.exists():
            continue
        try:
            dt = pd.read_parquet(p, columns=["qvol"])
            if len(dt) >= 2400 and dt["qvol"].median() * 6 >= 15e6:
                ext_c.append((float(dt["qvol"].median()), s))
        except Exception:
            continue
    ext_c.sort(reverse=True)
    ext40 = [s for _, s in ext_c[:40]]

    print(f"Loading 15M parquets: BF32={len(bf32)} EXT40={len(ext40)} COMM7={len(comm7)}...", flush=True)
    def _load(syms: list[str]) -> dict[str, pd.DataFrame]:
        out = {}
        for s in syms:
            p = DATA_15M / f"{s}.parquet"
            if p.exists():
                cols = ["ts", "open", "high", "low", "close", "fund_bp"]
                d = pd.read_parquet(p, columns=cols).sort_values("ts").reset_index(drop=True)
                out[s] = d
        return out

    d_bf = _load(bf32)
    d_ex = _load(ext40)
    d_cm = _load(comm7)
    all_days = pd.date_range("2025-07-01", "2026-12-26", freq="D", tz="UTC")

    # ── 1) POISON-AFTER-T ZERO-LOOKAHEAD CHECK ON BTC ──
    btc_c = d_bf["BTC"]
    btc_p = btc_c.copy()
    ts_b = btc_p["ts"].to_numpy(np.int64)
    if ts_b.max() > 1e12:
        ts_b = ts_b // 1000
    m = ts_b > TS_POISON
    for col in ("open", "high", "low", "close"):
        btc_p.loc[m, col] = btc_p.loc[m, col] * 10.0
    tc = [t for t in _sim_bruni_symbol("BTC", btc_c, mode="PA75", entry_mode="CONFIRM", tp_r=2.0) if t["exit_ts"] <= TS_POISON]
    tp_ = [t for t in _sim_bruni_symbol("BTC", btc_p, mode="PA75", entry_mode="CONFIRM", tp_r=2.0) if t["exit_ts"] <= TS_POISON]
    assert tc == tp_, f"POISON FAIL: len {len(tc)} vs {len(tp_)}"
    print(f"POISON-AFTER-T PASS on 15M Bruni BTC ({len(tc)} trades <= {TS_POISON})", flush=True)

    # ── 2) CORE MATRIX: STRUCTURE MODE x ENTRY x TRIPLE PRINT (BF32, TP=2.0R) ──
    print("\n=== 1. STRUCTURE & TRIPLE-PRINT ABLATION (BF32, 15M, 20bp RT + funding) ===", flush=True)
    variants = [
        ("PA75_CONFIRM_TP3_2R",    dict(mode="PA75",    entry_mode="CONFIRM", tp_r=2.0, use_triple_print=True)),
        ("PA75_CONFIRM_NoTP3_2R",  dict(mode="PA75",    entry_mode="CONFIRM", tp_r=2.0, use_triple_print=False)),
        ("A_ONLY_CONFIRM_TP3_2R",  dict(mode="A_ONLY",  entry_mode="CONFIRM", tp_r=2.0, use_triple_print=True)),
        ("ALIGNED_CONFIRM_TP3_2R", dict(mode="ALIGNED", entry_mode="CONFIRM", tp_r=2.0, use_triple_print=True)),
        ("PA75_TOUCH_TP3_2R",      dict(mode="PA75",    entry_mode="TOUCH",   tp_r=2.0, use_triple_print=True)),
    ]
    res_rows = []
    pa75_bf_trades: list[dict[str, Any]] = []
    for lbl, kw in variants:
        tr = [t for s, df in d_bf.items() for t in _sim_bruni_symbol(s, df, **kw)]
        sm = summarize(tr, lbl, all_days=all_days)
        res_rows.append(sm)
        if lbl == "PA75_CONFIRM_TP3_2R":
            pa75_bf_trades = tr
        print(f"  {lbl:24s} | N={sm['n']:4d} WR={sm['wr_pct']:4.1f}% Exp={sm['exp_r']:+.4f}R Tot={sm['tot_r']:+6.1f}R (IS {sm['is_r']:+5.1f} / OOS {sm['oos_r']:+5.1f}) PF={sm['pf']:.2f} exBest={sm['pf_ex_best']:.2f} Sh={sm['sh_all']:+.2f} AC={sm['autocorr_gap_pp']:+.1f}pp Ch={sm['chunks_ok']}", flush=True)

    # ── 3) OPTIMAL TARGET & BE@1R SWEEP (BF32 PA75_CONFIRM_TP3) ──
    print("\n=== 2. TARGET & BE@1R SWEEP (BF32 PA75_CONFIRM_TP3) ===", flush=True)
    tp_rows = []
    for tpr in (1.0, 1.5, 2.0, 2.5, 3.0, 3.5):
        for be1 in (False, True):
            lbl = f"TP{tpr:.1f}R" + ("_BE1" if be1 else "")
            tr = [t for s, df in d_bf.items() for t in _sim_bruni_symbol(s, df, mode="PA75", entry_mode="CONFIRM", tp_r=tpr, be_at_1r=be1)]
            sm = summarize(tr, lbl, all_days=all_days)
            tp_rows.append(sm)
            print(f"  {lbl:12s} | N={sm['n']:4d} WR={sm['wr_pct']:4.1f}% Exp={sm['exp_r']:+.4f}R Tot={sm['tot_r']:+6.1f}R (IS {sm['is_r']:+5.1f} / OOS {sm['oos_r']:+5.1f}) PF={sm['pf']:.2f} Sh={sm['sh_all']:+.2f}", flush=True)

    # ── 4) WICK-GAP FILTER SWEEP (BF32 PA75_CONFIRM_TP3, TP=2.0R) ──
    print("\n=== 3. WICK-GAP FILTER SWEEP (normalized gap / ATR14) ===", flush=True)
    wg_rows = []
    for wg in (0.0, 0.02, 0.05, 0.10, 0.20, 0.35):
        lbl = f"WG>={wg:.2f}ATR"
        tr = [t for s, df in d_bf.items() for t in _sim_bruni_symbol(s, df, mode="PA75", entry_mode="CONFIRM", tp_r=2.0, min_wick_gap_atr=wg)]
        sm = summarize(tr, lbl, all_days=all_days)
        wg_rows.append(sm)
        print(f"  {lbl:12s} | N={sm['n']:4d} WR={sm['wr_pct']:4.1f}% Exp={sm['exp_r']:+.4f}R Tot={sm['tot_r']:+6.1f}R (IS {sm['is_r']:+5.1f} / OOS {sm['oos_r']:+5.1f}) PF={sm['pf']:.2f}", flush=True)

    # ── 5) CROSS-ASSET CHECK: UNTOUCHED EXT40 & COMM7 (metals/energy) + STRESS ──
    print("\n=== 4. UNTOUCHED EXT40 & COMM7 (METALS/OIL) + STRESS ===", flush=True)
    tr_ex = [t for s, df in d_ex.items() for t in _sim_bruni_symbol(s, df, mode="PA75", entry_mode="CONFIRM", tp_r=2.0)]
    tr_cm = [t for s, df in d_cm.items() for t in _sim_bruni_symbol(s, df, mode="PA75", entry_mode="CONFIRM", tp_r=2.0, fee_bp_rt=8.0, sl_slip_r=0.06, is_comm=True)]
    tr_st = [t for s, df in d_bf.items() for t in _sim_bruni_symbol(s, df, mode="PA75", entry_mode="CONFIRM", tp_r=2.0, fee_bp_rt=30.0, sl_slip_r=0.20)]
    tr_al_ex = [t for s, df in d_ex.items() for t in _sim_bruni_symbol(s, df, mode="ALIGNED", entry_mode="CONFIRM", tp_r=2.0)]
    tr_tp1_ex = [t for s, df in d_ex.items() for t in _sim_bruni_symbol(s, df, mode="PA75", entry_mode="CONFIRM", tp_r=1.0)]
    cross_rows = [
        summarize(tr_ex, "EXT40_PA75_2R", all_days=all_days),
        summarize(tr_al_ex, "EXT40_ALIGNED_2R", all_days=all_days),
        summarize(tr_tp1_ex, "EXT40_PA75_1R", all_days=all_days),
        summarize(tr_cm, "COMM7_PA75_2R_8bp", all_days=all_days),
        summarize(tr_st, "BF32_PA75_2R_STRESS", all_days=all_days),
    ]
    for sm in cross_rows:
        print(f"  {sm['label']:22s} | N={sm['n']:4d} WR={sm['wr_pct']:4.1f}% Exp={sm['exp_r']:+.4f}R Tot={sm['tot_r']:+6.1f}R (IS {sm['is_r']:+5.1f} / OOS {sm['oos_r']:+5.1f}) PF={sm['pf']:.2f} Sh={sm['sh_all']:+.2f}", flush=True)

    # ── 6) CAUSAL GARCH(1,1) 4-REGIME + CALM FLIP TEST (BF32 PA75_CONFIRM_TP3_2R) ──
    print("\n=== 5. CAUSAL GARCH(1,1) 4-REGIME & CALM-FLIP CHECK ===", flush=True)
    garch_out = garch_flip_test(pa75_bf_trades, d_bf["BTC"])
    print(json.dumps(garch_out, indent=2), flush=True)

    payload = {
        "generated_utc": pd.Timestamp.now(tz="UTC").isoformat(),
        "poison_check_ok": True,
        "bf32_structure_ablation": res_rows,
        "bf32_target_be_sweep": tp_rows,
        "bf32_wick_gap_sweep": wg_rows,
        "cross_asset_and_stress": cross_rows,
        "garch_4reg_and_flip": garch_out,
        "elapsed_sec": round(time.time() - t0, 1),
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"\nSAVED -> {OUT_JSON} ({time.time()-t0:.1f}s)", flush=True)


if __name__ == "__main__":
    main()

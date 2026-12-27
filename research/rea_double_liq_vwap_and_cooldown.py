"""Exact ETH 2026-12-25 Screenshot Pattern (Double-Liq VWAP Breakout + Breakout-Candle SL) + Cooldown Study.

Exact user screenshot (ETHUSDT 30m, 2026-12-25 07:30Z -> 08:30Z):
  - Price well above EMA233 (1,525.74)
  - 07:30Z: 1st yellow candle (short_z=2.37, dom, qvol=$347.5M) closes > UTC +1SD VWAP (1,574.66), H=1,585.83
  - 08:00Z: quiet pause bar above +1SD VWAP (qvol=$164.6M)
  - 08:30Z: 2nd yellow candle (breakout candle!, qvol=$242.5M > 08:00Z pause, delta > 0) closes > 1,585.83 (1,592.22, > +2SD)
  - Entry: 08:30Z close (next-bar open in causal backtest), SL: 08:30Z BREAKOUT candle low (1,580.53, 0.73%!)
  - TP: ~2.8R (1,625.05 = +2.06%)

Also runs exhaustive COOLDOWN study across:
  1. This exact 30m screenshot pattern
  2. 30m EMA233 VWAP±1SD
  3. LIVE SP_SMA2200_30M_BOS_OI (ALL33)
  4. SHADOW BRK4H_S275 (ALL33)
  5. 4H W9 (S275 + VWAP[1.0,2.5) + B_F7>=0 + OI1d<0)

Standalone research ONLY — ZERO changes to live :3058.
"""
from __future__ import annotations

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

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA_OI_DIR, OV19
from research.opt_4h_breakout_multidim_all33 import ALL33, pack, resample_4h, resample_pre
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import (
    compute_utc_vwap_z,
    extract_multiwatch_tf,
    resample_pre_n,
    resample_tf,
    sim_trail_costs,
)
from research.sim_5k_25usd_equity import build_sp_sma2200_raw
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct
from research.test_4h_any_active_liq_watch import run_multiwatch_variant


def show(lbl: str, df_: pd.DataFrame, all_days: np.ndarray, rc: str = "r10", rc4: str = "r4", rc20: str = "r20") -> None:
    if len(df_) < 15:
        print(f"  {lbl:42s} | {len(df_):4d} (too few)", flush=True)
        return
    r = df_[rc].to_numpy(float)
    r20 = df_[rc20].to_numpy(float)
    pf = r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))
    p4 = pack(df_, all_days, rc, rc4, rc20, "xt", max_open=4)
    p8 = pack(df_, all_days, rc, rc4, rc20, "xt", max_open=8)
    pa = pack(df_, all_days, rc, rc4, rc20, "xt", max_open=33)
    print(
        f"  {lbl:42s} | {len(r):4d} {100*(r>0).mean():4.1f}% {r.mean():+6.3f} {r20.mean():+6.3f} {pf:4.2f}"
        f" | {p4['t10']:+6.1f} {p8['t10']:+6.1f} {pa['t10']:+6.1f} {p8['t20']:+6.1f}"
        f" | {p8['dd']:+5.1f} {p8['sh']:+5.2f} {p8['qp']:>3} {pa['dsr']:4.1f}%"
        f" | {p8['is']:+5.1f} {p8['va']:+5.1f} {p8['oo']:+5.1f} {p8['dc']:+4.1f}",
        flush=True,
    )


def build_cache(raw30: dict[str, pd.DataFrame], pre30: dict[str, np.ndarray], mult: int, bar_sec: int, z_win: int, ma_specs: list[tuple[str, str, int]]) -> dict[str, Any]:
    cache: dict[str, Any] = {}
    for sym in ALL33:
        d = resample_tf(raw30[sym], mult, bar_sec)
        p = resample_pre_n(pre30[sym], mult)
        ts = d["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = d["fund_bp"].to_numpy(float)
        slq, llq = d["short_liq_usd"].to_numpy(float), d["long_liq_usd"].to_numpy(float)
        fd = d["fut_delta_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, z_win); lz = fast_posmed_z(llq, z_win)
        _, _, vz = compute_utc_vwap_z(ts, hi, lo, cl, qv)
        qv_sma20 = pd.Series(qv).rolling(20, min_periods=5).mean().shift(1).to_numpy()
        mas = {nm: (ema_dist_pct(p, cl, sp) if kd == "e" else sma_dist_pct(p, cl, sp)) for nm, kd, sp in ma_specs}
        cache[sym] = {
            "ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "qv": qv, "fbp": fbp,
            "slq": slq, "llq": llq, "fd": fd, "atr": atr, "sz": sz, "lz": lz,
            "vz": vz, "qv_sma20": qv_sma20, "mas": mas,
        }
    return cache


def run_pattern(
    cache: dict[str, Any],
    *,
    bar_sec: int,
    ma_name: str,
    min_ma_dist: float = 0.0,
    z1: float = 1.25,
    z2: float = 0.75,        # 2nd liq candle z-score (if dbl_liq=True)
    vwap_k1: float = 1.0,
    vwap_k2: float = 0.0,    # breakout close >= k2*SD (e.g. 2.0 for band expansion!)
    ttl: int = 6,
    max_rng: float = 5.0,
    sl_mode: str = "cf",     # 'cf' | 'sp' | 'cf_min1.5A' | 'cf_min2A' | 'cf_min3A' | 'sp_3A'
    cf_filter: str = "none", # 'none' | 'dbl_liq' | 'dbl_liq_soft' | 'vol_prev' | 'vol_sma' | 'vol_sp' | 'delta_pos' | 'dbl+vprev' | 'dbl+dpos' | 'dbl+k2'
    exit_mode: str = "FIXED_2R",
    max_bars: int = 240,
    consume_fail: bool = True,
) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for sym in ALL33:
        c = cache[sym]
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        slq, llq, fd, atr, sz, lz, vz, qsma = c["slq"], c["llq"], c["fd"], c["atr"], c["sz"], c["lz"], c["vz"], c["qv_sma20"]
        mg = c["mas"][ma_name]
        n = len(ts)
        vz_ok = np.isfinite(vz)
        l_sp = vz_ok & (sz > z1) & (slq > llq) & (vz >= vwap_k1) & (mg >= min_ma_dist)
        s_sp = vz_ok & (lz > z1) & (llq > slq) & (vz <= -vwap_k1) & (-mg >= min_ma_dist)
        sp_any = l_sp | s_sp
        # Vectorized breakout-bar eligibility flags
        l_liq2 = (sz > z2) & (slq > llq)
        s_liq2 = (lz > z2) & (llq > slq)
        l_liq_soft = (sz > 0.25) & (slq > llq)
        s_liq_soft = (lz > 0.25) & (llq > slq)
        watches: list[dict[str, Any]] = []
        busy_until = -1
        start_i = max(40, n // 10)
        for i in range(start_i, n - 4):
            if not watches and not sp_any[i]:
                continue
            cur_ts = int(ts[i])
            triggered: list[dict[str, Any]] = []
            if watches:
                kept: list[dict[str, Any]] = []
                hi_i, lo_i, cl_i, qv_i = float(hi[i]), float(lo[i]), float(cl[i]), float(qv[i])
                for w in watches:
                    if i - w["sp_i"] > ttl:
                        continue
                    sd_ = w["side"]
                    if sd_ == "long":
                        if cl_i < w["lo"]:
                            continue
                        broke = cl_i > w["hi"]
                    else:
                        if cl_i > w["hi"]:
                            continue
                        broke = cl_i < w["lo"]
                    if broke:
                        ok = True
                        sgn = 1.0 if sd_ == "long" else -1.0
                        if cf_filter == "dbl_liq":
                            ok = bool(l_liq2[i] if sd_ == "long" else s_liq2[i])
                        elif cf_filter == "dbl_liq_soft":
                            ok = bool(l_liq_soft[i] if sd_ == "long" else s_liq_soft[i])
                        elif cf_filter == "vol_prev":
                            ok = qv_i > float(qv[i - 1])
                        elif cf_filter == "vol_sma":
                            ok = np.isfinite(qsma[i]) and qv_i > float(qsma[i])
                        elif cf_filter == "vol_sp":
                            ok = qv_i > w["vol"]
                        elif cf_filter == "delta_pos":
                            ok = sgn * float(fd[i]) > 0.0
                        elif cf_filter == "dbl+vprev":
                            ok = bool(l_liq2[i] if sd_ == "long" else s_liq2[i]) and (qv_i > float(qv[i - 1]))
                        elif cf_filter == "dbl+dpos":
                            ok = bool(l_liq2[i] if sd_ == "long" else s_liq2[i]) and (sgn * float(fd[i]) > 0.0)
                        elif cf_filter == "dbl+k2":
                            ok = bool(l_liq2[i] if sd_ == "long" else s_liq2[i]) and np.isfinite(vz[i]) and (sgn * float(vz[i]) >= vwap_k2)
                        if vwap_k2 > 0.0 and cf_filter != "dbl+k2":
                            ok = ok and np.isfinite(vz[i]) and (sgn * float(vz[i]) >= vwap_k2)
                        if ok:
                            triggered.append(w)
                        elif not consume_fail:
                            kept.append(w)
                    else:
                        kept.append(w)
                watches = kept
            if triggered and cur_ts + bar_sec > busy_until and atr[i] > 0:
                triggered.sort(key=lambda z: z["sp_i"], reverse=True)
                for w in triggered:
                    sd_ = w["side"]
                    sgn = 1.0 if sd_ == "long" else -1.0
                    if sgn * float(mg[i]) < min_ma_dist:
                        continue
                    ep = float(op[i + 1])
                    at = float(atr[i])
                    if sl_mode == "cf":
                        sl_use = float(lo[i]) if sd_ == "long" else float(hi[i])
                    elif sl_mode == "sp":
                        sl_use = w["lo"] if sd_ == "long" else w["hi"]
                    elif sl_mode.startswith("cf_min"):
                        k_a = float(sl_mode.replace("cf_min", "").replace("A", ""))
                        sl_c = float(lo[i]) if sd_ == "long" else float(hi[i])
                        rk_c = (ep - sl_c) * sgn
                        sl_use = ep - sgn * max(rk_c, k_a * at)
                    else:  # sp_3A
                        sl_s = w["lo"] if sd_ == "long" else w["hi"]
                        rk_s = (ep - sl_s) * sgn
                        sl_use = ep - sgn * max(rk_s, 3.0 * at)
                    risk = (ep - sl_use) * sgn
                    if risk <= 1e-12:
                        continue
                    risk_pct = risk / ep * 100.0
                    if risk_pct < 0.25 or risk_pct > 10.0:
                        continue
                    # Support FIXED_2.8R inline if requested
                    em = exit_mode
                    if em == "FIXED_2.8R":
                        # fast inline 2.8R sim with exact 8h funding
                        cur_sl = sl_use; tp_px = ep + sgn * 2.8 * risk; fsum = 0.0
                        end_i = min(n - 1, i + 1 + max_bars - 1)
                        exit_px = float(cl[end_i]); xt = int(ts[end_i]); hit_sl = False
                        for k in range(i + 1, end_i + 1):
                            if int(ts[k]) % 28800 == 0 and np.isfinite(fbp[k]): fsum += float(fbp[k])
                            bh, bl = float(hi[k]), float(lo[k])
                            if (sgn > 0 and bl <= cur_sl) or (sgn < 0 and bh >= cur_sl):
                                exit_px = cur_sl; xt = int(ts[k]); hit_sl = True; break
                            if (sgn > 0 and bh >= tp_px) or (sgn < 0 and bl <= tp_px):
                                exit_px = tp_px; xt = int(ts[k]); break
                        gr = (exit_px - ep) * sgn / risk; sc = ep / risk; fr = sgn * (fsum / 10000.0) * sc
                        base = gr - fr
                        r4, r10, r20 = base - 0.0004 * sc, base - 0.0010 * sc, base - 0.0020 * sc - (0.15 if hit_sl else 0.0)
                    else:
                        _, r4, r10, r20, xt = sim_trail_costs(op, hi, lo, cl, ts, fbp, i + 1, sd_, sl_use, at, em, max_bars=max_bars)
                    if not np.isfinite(r10):
                        continue
                    busy_until = int(xt)
                    rows.append({
                        "sym": sym, "side": sd_, "ts_entry": cur_ts + bar_sec, "xt": int(xt),
                        "r4": r4, "r10": r10, "r20": r20, "risk_pct": risk_pct,
                        "age": i - w["sp_i"], "is_dbl": int(l_liq2[i] if sd_ == "long" else s_liq2[i]),
                    })
                    break
            if sp_any[i]:
                if l_sp[i]:
                    rp = (hi[i] - lo[i]) / max(1e-12, lo[i]) * 100.0
                    if rp <= max_rng:
                        watches.append({"side": "long", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "vol": float(qv[i])})
                if s_sp[i]:
                    rp = (hi[i] - lo[i]) / max(1e-12, hi[i]) * 100.0
                    if rp <= max_rng:
                        watches.append({"side": "short", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "vol": float(qv[i])})
    return pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True) if rows else pd.DataFrame()


def sim_cooldown_c8(
    df: pd.DataFrame,
    all_days: np.ndarray,
    *,
    max_open: int = 8,
    rc: str = "r10",
    sym_loss_cd_sec: int = 0,       # per-asset cooldown after ANY loss
    sym_same_loss_cd_sec: int = 0,  # per-asset SAME-SIDE cooldown after loss
    sym_streak2_cd_sec: int = 0,    # per-asset cooldown after 2 consecutive losses
    sym_any_cd_sec: int = 0,        # per-asset cooldown after ANY exit
    port_l24_n: int = 0,            # global pause if >= N losses closed in past 24h
    port_streak_n: int = 0,         # global pause if >= N consecutive closed losses
    port_cd_sec: int = 0,
) -> dict[str, Any]:
    """Strictly causal C8 simulator applying cooldowns based ONLY on realized exit timestamps."""
    d = df.sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    open_trades: list[tuple[int, str, str, float]] = []  # (xt, sym, side, r)
    sym_cd_any: dict[str, int] = {}
    sym_cd_side: dict[tuple[str, str], int] = {}
    sym_streak: dict[str, int] = {}
    closed_losses_ts: list[int] = []
    port_streak = 0
    port_cd_until = -1
    taken: list[tuple[int, float]] = []
    skipped = 0

    for row in d.itertuples(index=False):
        te = int(row.ts_entry)
        # Process realized exits up to te (strictly causal!)
        still_open = []
        newly_closed = []
        for xt, s, sd, rv in open_trades:
            if xt <= te:
                newly_closed.append((xt, s, sd, rv))
            else:
                still_open.append((xt, s, sd, rv))
        open_trades = still_open
        newly_closed.sort(key=lambda z: z[0])
        for xt, s, sd, rv in newly_closed:
            if sym_any_cd_sec > 0:
                sym_cd_any[s] = max(sym_cd_any.get(s, -1), xt + sym_any_cd_sec)
            if rv <= 0.0:
                sym_streak[s] = sym_streak.get(s, 0) + 1
                port_streak += 1
                closed_losses_ts.append(xt)
                if sym_loss_cd_sec > 0:
                    sym_cd_any[s] = max(sym_cd_any.get(s, -1), xt + sym_loss_cd_sec)
                if sym_same_loss_cd_sec > 0:
                    sym_cd_side[(s, sd)] = max(sym_cd_side.get((s, sd), -1), xt + sym_same_loss_cd_sec)
                if sym_streak2_cd_sec > 0 and sym_streak[s] >= 2:
                    sym_cd_any[s] = max(sym_cd_any.get(s, -1), xt + sym_streak2_cd_sec)
                    sym_streak[s] = 0
                if port_streak_n > 0 and port_cd_sec > 0 and port_streak >= port_streak_n:
                    port_cd_until = max(port_cd_until, xt + port_cd_sec)
                    port_streak = 0
                if port_l24_n > 0 and port_cd_sec > 0:
                    recent_l = sum(1 for t_ in closed_losses_ts if t_ >= xt - 86400)
                    if recent_l >= port_l24_n:
                        port_cd_until = max(port_cd_until, xt + port_cd_sec)
            else:
                sym_streak[s] = 0
                port_streak = 0

        # Prune old loss timestamps
        if len(closed_losses_ts) > 200:
            closed_losses_ts = [t_ for t_ in closed_losses_ts if t_ >= te - 172800]

        s = row.sym; sd = row.side
        if len(open_trades) >= max_open:
            continue
        if any(os == s for _, os, _, _ in open_trades):
            continue
        if te < sym_cd_any.get(s, -1) or te < sym_cd_side.get((s, sd), -1) or te < port_cd_until:
            skipped += 1
            continue
        rv = float(getattr(row, rc))
        xt = int(row.xt)
        open_trades.append((xt, s, sd, rv))
        taken.append((xt, rv))

    if not taken:
        return {"n": 0, "skip": skipped, "t10": 0.0, "mu": 0.0, "dd": 0.0, "sh": 0.0, "qp": "0/6", "is": 0.0, "oo": 0.0}
    ts_a = np.array([z[0] for z in taken], dtype=np.int64)
    rs_a = np.array([z[1] for z in taken], dtype=float)
    eq = np.cumsum(rs_a); pk = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    dd = float((eq - pk).min())
    ds = pd.Series(rs_a).groupby(ts_a // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    sh = float(ds.mean() / ds.std(ddof=1) * np.sqrt(365.0)) if ds.std(ddof=1) > 0 else 0.0
    qt = pd.Series(rs_a).groupby(pd.to_datetime(ts_a, unit="s", utc=True).to_period("Q")).sum()
    qp = f"{int((qt > 0).sum())}/{len(qt)}"
    is_r = float(rs_a[ts_a < TS_OOS].sum())
    oo_r = float(rs_a[(ts_a >= TS_OOS + PURGE) & (ts_a < TS_DEC05)].sum())
    return {"n": len(rs_a), "skip": skipped, "t10": float(rs_a.sum()), "mu": float(rs_a.mean()),
            "wr": float(100 * (rs_a > 0).mean()), "dd": dd, "sh": sh, "qp": qp, "is": is_r, "oo": oo_r}


def print_cd_table(title: str, df: pd.DataFrame, all_days: np.ndarray) -> None:
    print(f"\n--- COOLDOWN STUDY: {title} (RawN={len(df)}) ---", flush=True)
    print(f"  {'Cooldown Rule':34s} | {'N':>4} {'Skip':>4} {'WR':>5} {'μ10':>6} {'C8_R':>6} {'DD8':>5} {'Sh8':>5} {'Q+':>3} | {'IS':>6} {'OO':>6} | {'ΔC8':>6} {'ΔSh':>5}", flush=True)
    print("  " + "-" * 116, flush=True)
    base = sim_cooldown_c8(df, all_days)
    rules = [
        ("BASE (no cooldown)", {}),
        ("Sym ANY-EXIT 12h", dict(sym_any_cd_sec=12 * 3600)),
        ("Sym ANY-EXIT 24h", dict(sym_any_cd_sec=24 * 3600)),
        ("Sym LOSS 6h", dict(sym_loss_cd_sec=6 * 3600)),
        ("Sym LOSS 12h", dict(sym_loss_cd_sec=12 * 3600)),
        ("Sym LOSS 24h", dict(sym_loss_cd_sec=24 * 3600)),
        ("Sym LOSS 48h", dict(sym_loss_cd_sec=48 * 3600)),
        ("Sym LOSS 72h", dict(sym_loss_cd_sec=72 * 3600)),
        ("Sym LOSS 120h (5d)", dict(sym_loss_cd_sec=120 * 3600)),
        ("Sym SAME-SIDE LOSS 24h", dict(sym_same_loss_cd_sec=24 * 3600)),
        ("Sym SAME-SIDE LOSS 48h", dict(sym_same_loss_cd_sec=48 * 3600)),
        ("Sym SAME-SIDE LOSS 72h", dict(sym_same_loss_cd_sec=72 * 3600)),
        ("Sym 2-LOSS STREAK -> 48h", dict(sym_streak2_cd_sec=48 * 3600)),
        ("Sym 2-LOSS STREAK -> 96h (4d)", dict(sym_streak2_cd_sec=96 * 3600)),
        ("PORT 3-LOSS IN 24h -> 12h", dict(port_l24_n=3, port_cd_sec=12 * 3600)),
        ("PORT 3-LOSS IN 24h -> 24h", dict(port_l24_n=3, port_cd_sec=24 * 3600)),
        ("PORT 4-LOSS IN 24h -> 24h", dict(port_l24_n=4, port_cd_sec=24 * 3600)),
        ("PORT 3-CONSEC LOSS -> 12h", dict(port_streak_n=3, port_cd_sec=12 * 3600)),
        ("PORT 3-CONSEC LOSS -> 24h", dict(port_streak_n=3, port_cd_sec=24 * 3600)),
        ("PORT 4-CONSEC LOSS -> 24h", dict(port_streak_n=4, port_cd_sec=24 * 3600)),
    ]
    for nm, kw in rules:
        r = sim_cooldown_c8(df, all_days, **kw)
        print(f"  {nm:34s} | {r['n']:4d} {r['skip']:4d} {r['wr']:4.1f}% {r['mu']:+6.3f} {r['t10']:+6.1f} {r['dd']:+5.1f} {r['sh']:+5.2f} {r['qp']:>3} | {r['is']:+6.1f} {r['oo']:+6.1f} | {r['t10']-base['t10']:+6.1f} {r['sh']-base['sh']:+5.2f}", flush=True)


def main() -> None:
    print("Loading ALL33 30m parquets & pre-seed history...", flush=True)
    raw30, pre30 = {}, {}
    for sym in ALL33:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp"):
            if col not in df.columns: df[col] = 0.0
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        raw30[sym] = df
        pre30[sym] = build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=10500)[1]
    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)

    c30 = build_cache(raw30, pre30, 1, 1800, 288, [("E233", "e", 233), ("E1597", "e", 1597), ("S2200", "s", 2200)])
    c4h = build_cache(raw30, pre30, 8, 14400, 36, [("E144", "e", 144), ("S275", "s", 275)])

    hdr = f"  {'Variant':42s} | {'RawN':>4} {'WR':>5} {'μ10':>6} {'μ20':>6} {'PF':>4} | {'C4':>6} {'C8':>6} {'ALL':>6} {'C8_20':>6} | {'DD8':>5} {'Sh8':>5} {'Q+':>3} {'DSR':>5} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4}"
    sep = "  " + "-" * 155

    print("\n=== 1. EXACT ETH 2026-12-25 SCREENSHOT SETUP (30m DOUBLE-LIQ VWAP + BREAKOUT-CANDLE SL) ===", flush=True)
    print(hdr, flush=True); print(sep, flush=True)
    exact_specs = [
        ("EXACT: E233 DBL_LIQ SL=CF 2.8R (no vol)", dict(ma_name="E233", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf", cf_filter="dbl_liq", exit_mode="FIXED_2.8R")),
        ("EXACT: E233 DBL_LIQ SL=CF 2.0R (no vol)", dict(ma_name="E233", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf", cf_filter="dbl_liq", exit_mode="FIXED_2R")),
        ("E233 DBL_LIQ(z>=1.25) SL=CF 2.0R",        dict(ma_name="E233", z1=1.25, z2=1.25, vwap_k1=1.0, sl_mode="cf", cf_filter="dbl_liq", exit_mode="FIXED_2R")),
        ("E233 DBL_LIQ+VPREV  SL=CF 2.8R",          dict(ma_name="E233", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf", cf_filter="dbl+vprev", exit_mode="FIXED_2.8R")),
        ("E233 DBL_LIQ+DPOS   SL=CF 2.8R",          dict(ma_name="E233", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf", cf_filter="dbl+dpos", exit_mode="FIXED_2.8R")),
        ("E233 DBL_LIQ+k2>=2  SL=CF 2.8R",          dict(ma_name="E233", z1=1.25, z2=0.75, vwap_k1=1.0, vwap_k2=2.0, sl_mode="cf", cf_filter="dbl+k2", exit_mode="FIXED_2.8R")),
        ("E233 DBL_LIQ dist>=2% SL=CF 2.8R",        dict(ma_name="E233", min_ma_dist=2.0, z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf", cf_filter="dbl_liq", exit_mode="FIXED_2.8R")),
        ("E233 ALL_BRK SL=CF 2.0R (tight SL test)", dict(ma_name="E233", z1=1.25, vwap_k1=1.0, sl_mode="cf", cf_filter="none", exit_mode="FIXED_2R")),
        ("E233 VPREV   SL=CF 2.0R",                 dict(ma_name="E233", z1=1.25, vwap_k1=1.0, sl_mode="cf", cf_filter="vol_prev", exit_mode="FIXED_2R")),
        ("E233 VOL_SMA SL=CF 2.0R",                 dict(ma_name="E233", z1=1.25, vwap_k1=1.0, sl_mode="cf", cf_filter="vol_sma", exit_mode="FIXED_2R")),
        ("E233 DBL_LIQ SL=CF_MIN2A 2.0R",           dict(ma_name="E233", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf_min2.0A", cf_filter="dbl_liq", exit_mode="FIXED_2R")),
        ("E233 DBL_LIQ SL=CF_MIN3A 2.0R",           dict(ma_name="E233", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf_min3.0A", cf_filter="dbl_liq", exit_mode="FIXED_2R")),
        ("E233 DBL_LIQ SL=SP_3A    2.0R",           dict(ma_name="E233", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="sp_3A", cf_filter="dbl_liq", exit_mode="FIXED_2R")),
        ("E233 DBL_LIQ SL=SP_3A    CHAND_3.25",     dict(ma_name="E233", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="sp_3A", cf_filter="dbl_liq", exit_mode="CHAND_3.25_TP8")),
        ("E233 DBL_LIQ_SOFT SL=SP_3A 2.0R",         dict(ma_name="E233", z1=1.25, vwap_k1=1.0, sl_mode="sp_3A", cf_filter="dbl_liq_soft", exit_mode="FIXED_2R")),
        ("S2200 DBL_LIQ SL=CF       2.8R",          dict(ma_name="S2200", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf", cf_filter="dbl_liq", exit_mode="FIXED_2.8R")),
        ("S2200 DBL_LIQ SL=CF_MIN3A 2.0R",          dict(ma_name="S2200", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf_min3.0A", cf_filter="dbl_liq", exit_mode="FIXED_2R")),
        ("S2200 DBL_LIQ SL=SP_3A    CHAND_3.25",    dict(ma_name="S2200", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="sp_3A", cf_filter="dbl_liq", exit_mode="CHAND_3.25_TP8")),
        ("E1597 DBL_LIQ SL=CF_MIN3A 2.0R",          dict(ma_name="E1597", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf_min3.0A", cf_filter="dbl_liq", exit_mode="FIXED_2R")),
        ("E1597 DBL_LIQ+VPREV SL=CF_MIN3A 2.0R",    dict(ma_name="E1597", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf_min3.0A", cf_filter="dbl+vprev", exit_mode="FIXED_2R")),
    ]
    df_dbl_30 = None
    for lbl, kw in exact_specs:
        d_ = run_pattern(c30, bar_sec=1800, max_bars=240, **kw)
        show(lbl, d_, all_days)
        if lbl.startswith("E233 DBL_LIQ SL=CF_MIN3A"):
            df_dbl_30 = d_

    print("\n=== 2. SAME DOUBLE-LIQ + BREAKOUT-SL MECHANIC ON 4H (S275 & E144) ===", flush=True)
    print(hdr, flush=True); print(sep, flush=True)
    for lbl, kw in [
        ("4H S275 DBL_LIQ SL=CF      2.8R",       dict(ma_name="S275", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf", cf_filter="dbl_liq", exit_mode="FIXED_2.8R")),
        ("4H S275 DBL_LIQ SL=CF_MIN2A 2.0R",      dict(ma_name="S275", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf_min2.0A", cf_filter="dbl_liq", exit_mode="FIXED_2R")),
        ("4H S275 DBL_LIQ SL=CF_MIN3.5A 2.0R",    dict(ma_name="S275", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf_min3.5A", cf_filter="dbl_liq", exit_mode="FIXED_2R")),
        ("4H S275 DBL_LIQ+VPREV SL=CF_MIN3.5A",   dict(ma_name="S275", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf_min3.5A", cf_filter="dbl+vprev", exit_mode="FIXED_2R")),
        ("4H S275 DBL_LIQ+k2>=2 SL=CF_MIN3.5A",   dict(ma_name="S275", z1=1.25, z2=0.75, vwap_k1=1.0, vwap_k2=2.0, sl_mode="cf_min3.5A", cf_filter="dbl+k2", exit_mode="FIXED_2R")),
        ("4H S275 ALL_BRK SL=CF_MIN3.5A 2.0R",    dict(ma_name="S275", z1=1.25, vwap_k1=1.0, sl_mode="cf_min3.5A", cf_filter="none", exit_mode="FIXED_2R")),
        ("4H S275 VPREV   SL=CF_MIN3.5A 2.0R",    dict(ma_name="S275", z1=1.25, vwap_k1=1.0, sl_mode="cf_min3.5A", cf_filter="vol_prev", exit_mode="FIXED_2R")),
        ("4H S275 VOL_SMA SL=CF_MIN3.5A 2.0R",    dict(ma_name="S275", z1=1.25, vwap_k1=1.0, sl_mode="cf_min3.5A", cf_filter="vol_sma", exit_mode="FIXED_2R")),
        ("4H S275 VOL_SP  SL=CF_MIN3.5A 2.0R",    dict(ma_name="S275", z1=1.25, vwap_k1=1.0, sl_mode="cf_min3.5A", cf_filter="vol_sp", exit_mode="FIXED_2R")),
        ("4H S275 DBL_LIQ SL=CF_MIN3.5A CHAND",   dict(ma_name="S275", z1=1.25, z2=0.75, vwap_k1=1.0, sl_mode="cf_min3.5A", cf_filter="dbl_liq", exit_mode="CHAND_3.25_TP8")),
    ]:
        d_ = run_pattern(c4h, bar_sec=14400, max_bars=120, **kw)
        show(lbl, d_, all_days)

    # 3. COOLDOWN STUDY across ALL 4 strategies!
    print("\n=== 3. COMPREHENSIVE COOLDOWN STUDY (STRICTLY CAUSAL, REALIZED EXITS ONLY) ===", flush=True)
    # 3a. 30m EMA233 VWAP±1SD V0
    d30_v = run_pattern(c30, bar_sec=1800, max_bars=240, ma_name="E233", z1=1.25, vwap_k1=1.0, sl_mode="sp_3A", cf_filter="none", exit_mode="FIXED_2R")
    print_cd_table("30m E233 VWAP±1SD (3A_2R)", d30_v, all_days)
    # 3b. 30m DBL_LIQ SL=CF_MIN3A
    if df_dbl_30 is not None and len(df_dbl_30) > 50:
        print_cd_table("30m E233 DBL_LIQ (CF_MIN3A_2R)", df_dbl_30, all_days)
    # 3c. LIVE SP_SMA2200_30M_BOS_OI
    sp = build_sp_sma2200_raw(raw30, pre30)
    print_cd_table("LIVE SP_SMA2200_30M_BOS_OI", sp, all_days)
    # 3d. SHADOW BRK4H_S275
    data4, ma4, z4, atr4 = {}, {}, {}, {}
    for sym in ALL33:
        d4 = resample_4h(raw30[sym]); p4 = resample_pre(pre30[sym])
        data4[sym] = d4; cl = d4["close"].to_numpy(float); hi = d4["high"].to_numpy(float); lo = d4["low"].to_numpy(float)
        ma4[sym] = {"S275": sma_dist_pct(p4, cl, 275)}
        z4[sym] = (fast_posmed_z(d4["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d4["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi, lo, cl)
    b4, _ = run_multiwatch_variant(data4, ma4, z4, atr4, all_days, ma_name="S275", dist_thr=0.0, z_thr=1.25, ttl=6, max_rng=5.0, sl_mult=3.5, exit_mode="FIXED_2R", consume_weak_break=True, enforce_vol=True)
    print_cd_table("SHADOW BRK4H_S275 (3.5A_2R)", b4, all_days)
    # 3e. 4H W9 (VWAP[1.0,2.5) + B_F7>=0 + OI1d<0)
    v4, _ = extract_multiwatch_tf(raw30, pre30, mult=8, bar_sec=14400, z_win=36, z_min=1.25, vwap_k=1.0, vwap_kind="utc", ma_specs=[("S275", "s", 275)], ttl=6, max_rng=5.0, consume_weak_break=True, enforce_vol=False, sl_mult=3.5, exit_mode="FIXED_2R", ma_gate_col="a_S275", max_bars_hold=120, collect_feats=True)
    w9 = v4[(v4.sp_vz_al < 2.5) & (v4.b_fcvd7d_al >= 0.0) & (v4.oi_c1d < 0.0)].copy()
    print_cd_table("4H S275 W9 (VWAP<2.5+BF7+OI<0)", w9, all_days)


if __name__ == "__main__":
    main()

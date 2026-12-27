"""Blue-to-Yellow Liquidation Flip ("First Yellow After Blue in Uptrend", Mirror for Short) — 360° ALL33 Audit.

Exact user idea (ETHUSDT 30m, 2026-12-24 20:00Z blue -> 22:00Z yellow):
  - LONG:  Uptrend (close > MA). A BLUE candle (long_liq_z > z_b, dom) flushes weak longs.
           Enter on the FIRST YELLOW candle (short_liq_z > z_y, dom) within max_gap bars after the blue candle!
  - SHORT: Downtrend (close < MA). A YELLOW candle squeezes weak shorts.
           Enter on the FIRST BLUE candle within max_gap bars after the yellow candle!

Tests ALL33 (542d, exact 8h funding, 4bp / 10bp / 20bp+0.15R, C4/C8/ALL33, IS/VA/OO/DC, Q+, DSR33):
  1. 30m (EMA233, EMA1597, SMA2200): direct entry vs breakout-high entry; SL=yellow L/H vs blue flush L/H vs 3.0A; max_gap=6/12/24/48/inf; z=1.25/1.75; exits FIXED_2R/3R/CHAND_3.25_TP8; VWAP pullback filter (blue < -1SD, yellow > VWAP)
  2. 1H (E233, S1100) and 4H (E144, S275) — plus BTC_FCVD7D>=0 & OI1d<0 & Weekend split!
  3. Exact-conditioned 500-draw placebo on the best config (matching sym/side/MA) + daily-R corr vs LIVE SP_SMA2200 & SHADOW BRK4H_S275!
  4. Quick cooldown test on best flip config.

Standalone research ONLY — ZERO mutations to live :3058.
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

from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA_OI_DIR, OV19
from research.opt_4h_breakout_multidim_all33 import ALL33, boot_ci, pack, sim_trail
from research.rea_double_liq_vwap_and_cooldown import sim_cooldown_c8
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import compute_utc_vwap_z, resample_pre_n, resample_tf, sim_trail_costs
from research.sim_5k_25usd_equity import build_sp_sma2200_raw
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct


def build_flip_cache(raw30: dict[str, pd.DataFrame], pre30: dict[str, np.ndarray], mult: int, bar_sec: int, z_win: int, ma_specs: list[tuple[str, str, int]]) -> dict[str, Any]:
    cache: dict[str, Any] = {}
    b1d = max(1, 86400 // bar_sec)
    b7d = max(6, 7 * 86400 // bar_sec)
    for sym in ALL33:
        d = resample_tf(raw30[sym], mult, bar_sec)
        p = resample_pre_n(pre30[sym], mult)
        ts = d["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = d["fund_bp"].to_numpy(float)
        slq, llq = d["short_liq_usd"].to_numpy(float), d["long_liq_usd"].to_numpy(float)
        fd = d["fut_delta_usd"].to_numpy(float)
        oi = d["oi_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, z_win); lz = fast_posmed_z(llq, z_win)
        _, _, vz = compute_utc_vwap_z(ts, hi, lo, cl, qv)
        fcvd7d = (pd.Series(fd).rolling(b7d, min_periods=max(2, b7d // 4)).sum()
                  / pd.Series(qv).rolling(b7d, min_periods=max(2, b7d // 4)).sum().replace(0, np.nan)).to_numpy() * 100.0
        oi_c1d = pd.Series(oi).pct_change(b1d).to_numpy() * 100.0
        mas = {nm: (ema_dist_pct(p, cl, sp) if kd == "e" else sma_dist_pct(p, cl, sp)) for nm, kd, sp in ma_specs}
        cache[sym] = {
            "ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "qv": qv, "fbp": fbp,
            "slq": slq, "llq": llq, "fd": fd, "atr": atr, "sz": sz, "lz": lz,
            "vz": vz, "fcvd7d": fcvd7d, "oi_c1d": oi_c1d, "mas": mas,
        }
    bts = cache["BTC"]["ts"]
    cache["_b_idx"] = {int(bts[i]): i for i in range(len(bts))}
    return cache


def run_flip(
    cache: dict[str, Any],
    *,
    bar_sec: int,
    ma_name: str,
    z_b: float = 1.25,          # flush candle z (blue for long, yellow for short)
    z_y: float = 1.25,          # flip candle z (yellow for long, blue for short)
    max_gap: int = 24,          # max bars between flush and first flip candle (9999 = any prior opposite)
    entry_type: str = "direct", # 'direct' (enter next open after flip candle) | 'brk' (wait <=6b for close > flip H/L)
    sl_mode: str = "min3.0A",   # 'flip' | 'flush' | 'min2.0A' | 'min3.0A' | 'min3.5A' | 'flush_min3.0A'
    exit_mode: str = "FIXED_2R",
    vwap_flush: float | None = None,  # e.g. 0.0 -> blue closed < VWAP; -1.0 -> blue closed < -1SD!
    vwap_flip: float | None = None,   # e.g. 0.0 -> yellow closed > VWAP!
    req_bf7: bool = False,
    req_oi_delev: bool = False,
    req_delta_pos: bool = False,
    req_wkdy: bool = False,
    max_bars: int = 240,
    side_filter: str = "both",  # 'both' | 'long' | 'short'
    reset_on_flip: bool = True, # only FIRST yellow after blue (False = allow subsequent yellows)
    min_flush_hold: bool = False, # require flip close NOT below flush low (long) / above flush high (short)
) -> pd.DataFrame:
    b_idx = cache["_b_idx"]
    b_f7 = cache["BTC"]["fcvd7d"]
    rows: list[dict[str, Any]] = []
    for sym in ALL33:
        c = cache[sym]
        ts, op, hi, lo, cl, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["fbp"]
        slq, llq, fd, atr, sz, lz, vz, oi1d = c["slq"], c["llq"], c["fd"], c["atr"], c["sz"], c["lz"], c["vz"], c["oi_c1d"]
        mg = c["mas"][ma_name]
        n = len(ts)
        is_y_b = (sz > z_b) & (slq > llq)
        is_b_b = (lz > z_b) & (llq > slq)
        is_y_f = (sz > z_y) & (slq > llq)
        is_b_f = (lz > z_y) & (llq > slq)

        # Active flush memory: last blue candle (for long) & last yellow candle (for short)
        pend_l: tuple[int, float, float] | None = None  # (idx, lo, hi)
        pend_s: tuple[int, float, float] | None = None
        # Optional breakout watch after flip candle (entry_type == 'brk')
        brk_w: dict[str, Any] | None = None
        busy_until = -1
        start_i = max(40, n // 10)

        for i in range(start_i, n - 4):
            cur_ts = int(ts[i])

            # Check pending breakout watch if entry_type == 'brk'
            if brk_w is not None:
                if i - brk_w["fi"] > 6:
                    brk_w = None
                else:
                    sd_ = brk_w["side"]
                    inv = (cl[i] < brk_w["f_lo"]) if sd_ == "long" else (cl[i] > brk_w["f_hi"])
                    hit = (cl[i] > brk_w["f_hi"]) if sd_ == "long" else (cl[i] < brk_w["f_lo"])
                    if inv:
                        brk_w = None
                    elif hit and cur_ts + bar_sec > busy_until and atr[i] > 0:
                        sgn = 1.0 if sd_ == "long" else -1.0
                        ep = float(op[i + 1]); at = float(atr[i])
                        if sl_mode == "flip":
                            sl_u = brk_w["f_lo"] if sd_ == "long" else brk_w["f_hi"]
                        elif sl_mode == "flush":
                            sl_u = brk_w["bl_lo"] if sd_ == "long" else brk_w["bl_hi"]
                        elif sl_mode.startswith("flush_min"):
                            ka = float(sl_mode.replace("flush_min", "").replace("A", ""))
                            sb = brk_w["bl_lo"] if sd_ == "long" else brk_w["bl_hi"]
                            sl_u = ep - sgn * max((ep - sb) * sgn, ka * at)
                        else:
                            ka = float(sl_mode.replace("min", "").replace("A", ""))
                            sf = brk_w["f_lo"] if sd_ == "long" else brk_w["f_hi"]
                            sl_u = ep - sgn * max((ep - sf) * sgn, ka * at)
                        risk = (ep - sl_u) * sgn
                        if risk > 1e-12 and 0.25 <= risk / ep * 100.0 <= 12.0:
                            _, r4, r10, r20, xt = sim_trail_costs(op, hi, lo, cl, ts, fbp, i + 1, sd_, sl_u, at, exit_mode, max_bars=max_bars)
                            if np.isfinite(r10):
                                busy_until = int(xt)
                                rows.append({"sym": sym, "side": sd_, "ts_entry": cur_ts + bar_sec, "xt": int(xt),
                                             "r4": r4, "r10": r10, "r20": r20, "gap": brk_w["gap"], "risk_pct": risk / ep * 100.0})
                        brk_w = None

            # Check if bar i triggers a FLIP (first yellow after blue for long, first blue after yellow for short)
            fired = False
            for sd_, cond_f, pend in (("long", bool(is_y_f[i]), pend_l), ("short", bool(is_b_f[i]), pend_s)):
                if side_filter != "both" and sd_ != side_filter:
                    continue
                if not cond_f or pend is None:
                    continue
                bi_p, p_lo, p_hi = pend
                gap = i - bi_p
                if gap <= 0 or gap > max_gap:
                    if sd_ == "long": pend_l = None
                    else: pend_s = None
                    continue
                sgn = 1.0 if sd_ == "long" else -1.0
                # Consume pend on first flip regardless of filters! ("FIRST yellow after blue")
                if reset_on_flip:
                    if sd_ == "long": pend_l = None
                    else: pend_s = None
                if fired:
                    continue
                if sgn * float(mg[i]) <= 0.0:
                    continue
                if min_flush_hold and ((sd_ == "long" and cl[i] < p_lo) or (sd_ == "short" and cl[i] > p_hi)):
                    continue
                if vwap_flip is not None and (not np.isfinite(vz[i]) or sgn * float(vz[i]) < vwap_flip):
                    continue
                if req_delta_pos and sgn * float(fd[i]) <= 0.0:
                    continue
                if req_bf7:
                    bi = b_idx.get(cur_ts)
                    if bi is None or not np.isfinite(b_f7[bi]) or sgn * float(b_f7[bi]) < 0.0:
                        continue
                if req_oi_delev and (not np.isfinite(oi1d[i]) or oi1d[i] >= 0.0):
                    continue
                if req_wkdy and ((cur_ts // 86400 + 3) % 7) >= 5:
                    continue
                if entry_type == "brk":
                    brk_w = {"side": sd_, "fi": i, "f_hi": float(hi[i]), "f_lo": float(lo[i]), "bl_hi": p_hi, "bl_lo": p_lo, "gap": gap}
                    fired = True
                else:
                    if cur_ts + bar_sec <= busy_until or atr[i] <= 0:
                        continue
                    ep = float(op[i + 1]); at = float(atr[i])
                    if sl_mode == "flip":
                        sl_u = float(lo[i]) if sd_ == "long" else float(hi[i])
                    elif sl_mode == "flush":
                        sl_u = p_lo if sd_ == "long" else p_hi
                    elif sl_mode.startswith("flush_min"):
                        ka = float(sl_mode.replace("flush_min", "").replace("A", ""))
                        sb = p_lo if sd_ == "long" else p_hi
                        sl_u = ep - sgn * max((ep - sb) * sgn, ka * at)
                    else:
                        ka = float(sl_mode.replace("min", "").replace("A", ""))
                        sf = float(lo[i]) if sd_ == "long" else float(hi[i])
                        sl_u = ep - sgn * max((ep - sf) * sgn, ka * at)
                    risk = (ep - sl_u) * sgn
                    if risk <= 1e-12 or risk / ep * 100.0 < 0.25 or risk / ep * 100.0 > 12.0:
                        continue
                    _, r4, r10, r20, xt = sim_trail_costs(op, hi, lo, cl, ts, fbp, i + 1, sd_, sl_u, at, exit_mode, max_bars=max_bars)
                    if not np.isfinite(r10):
                        continue
                    busy_until = int(xt)
                    rows.append({"sym": sym, "side": sd_, "ts_entry": cur_ts + bar_sec, "xt": int(xt),
                                 "r4": r4, "r10": r10, "r20": r20, "gap": gap, "risk_pct": risk / ep * 100.0})
                    fired = True

            # Update flush candle memory AFTER checking flip (so bar i cannot be both flush and flip!)
            if is_b_b[i]:
                if vwap_flush is None or (np.isfinite(vz[i]) and float(vz[i]) <= vwap_flush):
                    pend_l = (i, float(lo[i]), float(hi[i]))
            if is_y_b[i]:
                if vwap_flush is None or (np.isfinite(vz[i]) and float(vz[i]) >= -vwap_flush):
                    pend_s = (i, float(lo[i]), float(hi[i]))

    return pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True) if rows else pd.DataFrame()


def show(lbl: str, df_: pd.DataFrame, all_days: np.ndarray, sp_dser: np.ndarray | None = None) -> dict[str, Any]:
    if len(df_) < 15:
        print(f"  {lbl:44s} | {len(df_):4d} (too few)", flush=True)
        return {"n": len(df_), "mu": -9.0}
    r = df_["r10"].to_numpy(float); r20 = df_["r20"].to_numpy(float)
    pf = r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))
    p4 = pack(df_, all_days, "r10", "r4", "r20", "xt", max_open=4)
    p8 = pack(df_, all_days, "r10", "r4", "r20", "xt", max_open=8)
    pa = pack(df_, all_days, "r10", "r4", "r20", "xt", max_open=33)
    csp = float(np.corrcoef(p8["dser"], sp_dser)[0, 1]) if (sp_dser is not None and np.std(p8["dser"]) > 0) else 0.0
    print(
        f"  {lbl:44s} | {len(r):4d} {100*(r>0).mean():4.1f}% {r.mean():+6.3f} {r20.mean():+6.3f} {pf:4.2f}"
        f" | {p4['t10']:+6.1f} {p8['t10']:+6.1f} {pa['t10']:+6.1f} {p8['t20']:+6.1f}"
        f" | {p8['dd']:+5.1f} {p8['sh']:+5.2f} {p8['qp']:>3} {pa['dsr']:4.1f}%"
        f" | {p8['is']:+5.1f} {p8['va']:+5.1f} {p8['oo']:+5.1f} {p8['dc']:+4.1f} | {csp:+.2f}",
        flush=True,
    )
    return {"n": len(r), "mu": float(r.mean()), "p8": p8, "pa": pa}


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

    sp_raw = build_sp_sma2200_raw(raw30, pre30)
    sp_c8 = run_c6_portfolio(sp_raw, "r10", "xt", max_open=8)
    sp_dser = pd.Series(sp_c8["r10"].to_numpy(float)).groupby(sp_c8["xt"].to_numpy(np.int64) // 86400).sum().reindex(all_days, fill_value=0.0).to_numpy(float)

    c30 = build_flip_cache(raw30, pre30, 1, 1800, 288, [("E233", "e", 233), ("E1597", "e", 1597), ("S2200", "s", 2200)])
    c1h = build_flip_cache(raw30, pre30, 2, 3600, 144, [("E233", "e", 233), ("S1100", "s", 1100)])
    c4h = build_flip_cache(raw30, pre30, 8, 14400, 36, [("E144", "e", 144), ("S275", "s", 275)])

    hdr = f"  {'Variant':44s} | {'RawN':>4} {'WR':>5} {'μ10':>6} {'μ20':>6} {'PF':>4} | {'C4':>6} {'C8':>6} {'ALL':>6} {'C8_20':>6} | {'DD8':>5} {'Sh8':>5} {'Q+':>3} {'DSR':>5} | {'IS':>5} {'VA':>5} {'OO':>5} {'DC':>4} | {'cSP':>5}"
    sep = "  " + "-" * 165

    print("\n=== 1. 30m BLUE->YELLOW FLIP (UPTREND; MIRROR YELLOW->BLUE IN DOWNTREND) — ALL33 542d ===", flush=True)
    print(hdr, flush=True); print(sep, flush=True)
    specs30 = [
        ("30m E233  gap<=12 DIR SL=FLIP  2R",    dict(ma_name="E233", max_gap=12, entry_type="direct", sl_mode="flip", exit_mode="FIXED_2R")),
        ("30m E233  gap<=12 DIR SL=FLUSH 2R",    dict(ma_name="E233", max_gap=12, entry_type="direct", sl_mode="flush", exit_mode="FIXED_2R")),
        ("30m E233  gap<=12 DIR SL=3.0A  2R",    dict(ma_name="E233", max_gap=12, entry_type="direct", sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap<=24 DIR SL=3.0A  2R",    dict(ma_name="E233", max_gap=24, entry_type="direct", sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap<=6  DIR SL=3.0A  2R",    dict(ma_name="E233", max_gap=6,  entry_type="direct", sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap=ANY DIR SL=3.0A  2R",    dict(ma_name="E233", max_gap=9999, entry_type="direct", sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap<=24 BRK SL=3.0A  2R",    dict(ma_name="E233", max_gap=24, entry_type="brk", sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap<=24 DIR z>=1.75  3A_2R", dict(ma_name="E233", z_b=1.75, z_y=1.75, max_gap=24, sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap<=24 DIR BL<-1SD Y>VW",   dict(ma_name="E233", max_gap=24, vwap_flush=-1.0, vwap_flip=0.0, sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap<=24 DIR BL<VWAP Y>VW",   dict(ma_name="E233", max_gap=24, vwap_flush=0.0, vwap_flip=0.0, sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap<=24 DIR FLUSH_HOLD 3A",  dict(ma_name="E233", max_gap=24, min_flush_hold=True, sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap<=24 DIR 3A_2R WKDY",     dict(ma_name="E233", max_gap=24, req_wkdy=True, sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap<=24 DIR 3A_2R B_F7>=0",  dict(ma_name="E233", max_gap=24, req_bf7=True, sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap<=24 DIR 3A_2R OI1d<0",   dict(ma_name="E233", max_gap=24, req_oi_delev=True, sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap<=24 DIR 3A_2R DPOS",     dict(ma_name="E233", max_gap=24, req_delta_pos=True, sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap<=24 DIR 3A_2R LONG",     dict(ma_name="E233", max_gap=24, side_filter="long", sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E233  gap<=24 DIR 3A_2R SHORT",    dict(ma_name="E233", max_gap=24, side_filter="short", sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m E1597 gap<=24 DIR SL=3.0A  2R",    dict(ma_name="E1597", max_gap=24, sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m S2200 gap<=24 DIR SL=3.0A  2R",    dict(ma_name="S2200", max_gap=24, sl_mode="min3.0A", exit_mode="FIXED_2R")),
        ("30m S2200 gap<=24 DIR SL=3.0A  CH8",   dict(ma_name="S2200", max_gap=24, sl_mode="min3.0A", exit_mode="CHAND_3.25_TP8")),
        ("30m S2200 gap<=24 DIR 3A_CH8 WKDY+BF7",dict(ma_name="S2200", max_gap=24, req_wkdy=True, req_bf7=True, sl_mode="min3.0A", exit_mode="CHAND_3.25_TP8")),
        ("30m S2200 gap<=24 DIR 3A_2R WKDY+BF7", dict(ma_name="S2200", max_gap=24, req_wkdy=True, req_bf7=True, sl_mode="min3.0A", exit_mode="FIXED_2R")),
    ]
    for lbl, kw in specs30:
        d_ = run_flip(c30, bar_sec=1800, max_bars=240, **kw)
        show(lbl, d_, all_days, sp_dser)

    print("\n=== 2. 1H & 4H BLUE->YELLOW FLIP (SAME MECHANIC, HIGHER TIMEFRAME) ===", flush=True)
    print(hdr, flush=True); print(sep, flush=True)
    best_htf = None
    htf_specs = [
        ("1H E233  gap<=12 DIR SL=3.5A 2R",        c1h, 3600, 180, dict(ma_name="E233", max_gap=12, sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("1H S1100 gap<=12 DIR SL=3.5A 2R",        c1h, 3600, 180, dict(ma_name="S1100", max_gap=12, sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("1H S1100 gap<=12 DIR 3A_CH8",            c1h, 3600, 180, dict(ma_name="S1100", max_gap=12, sl_mode="min3.0A", exit_mode="CHAND_3.25_TP8")),
        ("1H S1100 gap<=12 DIR 3.5A_2R B_F7>=0",   c1h, 3600, 180, dict(ma_name="S1100", max_gap=12, req_bf7=True, sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("1H S1100 gap<=12 DIR 3.5A_2R BF7+OI<0",  c1h, 3600, 180, dict(ma_name="S1100", max_gap=12, req_bf7=True, req_oi_delev=True, sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("4H E144  gap<=12 DIR SL=3.5A 2R",        c4h, 14400, 120, dict(ma_name="E144", max_gap=12, sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("4H S275  gap<=6  DIR SL=3.5A 2R",        c4h, 14400, 120, dict(ma_name="S275", max_gap=6,  sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("4H S275  gap<=12 DIR SL=3.5A 2R",        c4h, 14400, 120, dict(ma_name="S275", max_gap=12, sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("4H S275  gap<=24 DIR SL=3.5A 2R",        c4h, 14400, 120, dict(ma_name="S275", max_gap=24, sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("4H S275  gap=ANY DIR SL=3.5A 2R",        c4h, 14400, 120, dict(ma_name="S275", max_gap=9999, sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("4H S275  gap<=12 BRK SL=3.5A 2R",        c4h, 14400, 120, dict(ma_name="S275", max_gap=12, entry_type="brk", sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("4H S275  gap<=12 DIR SL=3.5A CH8",       c4h, 14400, 120, dict(ma_name="S275", max_gap=12, sl_mode="min3.5A", exit_mode="CHAND_3.25_TP8")),
        ("4H S275  gap<=12 DIR 3.5A_2R B_F7>=0",   c4h, 14400, 120, dict(ma_name="S275", max_gap=12, req_bf7=True, sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("4H S275  gap<=12 DIR 3.5A_2R OI1d<0",    c4h, 14400, 120, dict(ma_name="S275", max_gap=12, req_oi_delev=True, sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("4H S275  gap<=12 DIR 3.5A_2R BF7+OI<0",  c4h, 14400, 120, dict(ma_name="S275", max_gap=12, req_bf7=True, req_oi_delev=True, sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("4H S275  gap<=12 DIR 3.5A_2R BL<0 Y>0",  c4h, 14400, 120, dict(ma_name="S275", max_gap=12, vwap_flush=0.0, vwap_flip=0.0, sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("4H S275  gap<=12 DIR 3.5A_2R LONG",      c4h, 14400, 120, dict(ma_name="S275", max_gap=12, side_filter="long", sl_mode="min3.5A", exit_mode="FIXED_2R")),
        ("4H S275  gap<=12 DIR 3.5A_2R SHORT",     c4h, 14400, 120, dict(ma_name="S275", max_gap=12, side_filter="short", sl_mode="min3.5A", exit_mode="FIXED_2R")),
    ]
    for lbl, cc, bs, mb, kw in htf_specs:
        d_ = run_flip(cc, bar_sec=bs, max_bars=mb, **kw)
        res = show(lbl, d_, all_days, sp_dser)
        if res["n"] >= 200 and bs == 14400 and (best_htf is None or res["mu"] > best_htf[2]["mu"]):
            best_htf = (lbl, d_, res, kw)

    # 3. Exact-conditioned placebo on best 4H flip config + weekend check + quick cooldown check!
    if best_htf is not None:
        bnm, bdf, bres, bkw = best_htf
        print(f"\n=== 3. RED-TEAM AUDIT ON BEST 4H FLIP: {bnm} (RawN={bres['n']}, μ={bres['mu']:+.3f}R) ===", flush=True)
        bdf["dow"] = pd.to_datetime(bdf["ts_entry"], unit="s", utc=True).dt.dayofweek
        wdy = bdf[bdf.dow < 5]; wke = bdf[bdf.dow >= 5]
        print(f"  WKDY: n={len(wdy)} WR={100*(wdy.r10>0).mean():.1f}% μ={wdy.r10.mean():+.3f}R | WKND: n={len(wke)} WR={100*(wke.r10>0).mean():.1f}% μ={wke.r10.mean():+.3f}R", flush=True)
        pa = bres["pa"]; lo95, hi95 = boot_ci(pa["dser"])
        print(f"  ALL33={pa['t10']:+6.1f}R Boot95=[{lo95:+.1f},{hi95:+.1f}] C8_ExQ3={bres['p8']['exq3']:+5.1f} C8_Ex3d={bres['p8']['exbd']:+5.1f} | DSR33(m500={pa['dsr']:.1f}%)", flush=True)

        # Exact-conditioned placebo matching sym, side, S275>0, req_bf7, req_oi_delev!
        rng = np.random.default_rng(4242)
        b_idx = c4h["_b_idx"]; b_f7 = c4h["BTC"]["fcvd7d"]
        elig = {}
        for sym in ALL33:
            c = c4h[sym]; n_ = len(c["ts"])
            bi_arr = np.array([b_idx.get(int(t), -1) for t in c["ts"]], dtype=int)
            bf_arr = np.where(bi_arr >= 0, b_f7[np.maximum(0, bi_arr)], np.nan)
            bm = (np.arange(n_) >= 60) & (np.arange(n_) < n_ - 8) & (c["atr"] > 0)
            if bkw.get("req_oi_delev"):
                bm &= np.isfinite(c["oi_c1d"]) & (c["oi_c1d"] < 0.0)
            bl_m = bm & (c["mas"]["S275"] > 0.0) & (np.isfinite(bf_arr) & (bf_arr >= 0.0) if bkw.get("req_bf7") else True)
            bs_m = bm & (c["mas"]["S275"] < 0.0) & (np.isfinite(bf_arr) & (-bf_arr >= 0.0) if bkw.get("req_bf7") else True)
            elig[(sym, "long")] = np.where(bl_m)[0]
            elig[(sym, "short")] = np.where(bs_m)[0]
        keys = [(s, sd) for s, sd in zip(bdf["sym"], bdf["side"]) if len(elig[(s, sd)]) > 0]
        sn = min(300, len(keys))
        real_mu = float(bdf["r10"].mean())
        draws = np.empty(500, dtype=float)
        for b in range(500):
            picks = rng.choice(len(keys), size=sn, replace=False)
            acc = []
            for pi in picks:
                s_, sd_ = keys[pi]; cands = elig[(s_, sd_)]
                idx_ = int(cands[rng.integers(0, len(cands))])
                c = c4h[s_]; sgn_ = 1.0 if sd_ == "long" else -1.0
                ep_ = float(c["op"][idx_ + 1]); at_ = float(c["atr"][idx_])
                sl_ = ep_ - sgn_ * (3.5 * at_)
                rr_, _ = sim_trail(c["op"], c["hi"], c["lo"], c["cl"], c["ts"], c["fbp"], idx_ + 1, sd_, sl_, at_, "FIXED_2R", rt_bp=10.0, max_bars=120)
                if np.isfinite(rr_): acc.append(rr_)
            draws[b] = float(np.mean(acc))
        pval = float((draws >= real_mu).mean())
        print(f"  EXACT_COND_PLACEBO (500x{sn}): rand={draws.mean():+.3f}R p95={np.percentile(draws,95):+.3f}R max={draws.max():+.3f}R vs REAL={real_mu:+.3f}R (p={pval:.4f})", flush=True)

        # Quick cooldown check on best flip config
        print(f"\n  --- Cooldown check on {bnm} ---", flush=True)
        for cnm, kw in [("BASE", {}), ("Sym LOSS 24h", dict(sym_loss_cd_sec=86400)), ("Sym LOSS 48h", dict(sym_loss_cd_sec=172800)),
                        ("Sym 2-LOSS -> 96h", dict(sym_streak2_cd_sec=96*3600)), ("PORT 3L/24h -> 24h", dict(port_l24_n=3, port_cd_sec=86400))]:
            cr = sim_cooldown_c8(bdf, all_days, **kw)
            print(f"    {cnm:24s} | N={cr['n']:4d} skip={cr['skip']:3d} C8={cr['t10']:+6.1f}R DD={cr['dd']:+5.1f}R Sh8={cr['sh']:+5.2f} Q+={cr['qp']} IS={cr['is']:+5.1f} OO={cr['oo']:+5.1f}", flush=True)


if __name__ == "__main__":
    main()

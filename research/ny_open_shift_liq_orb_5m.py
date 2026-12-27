#!/usr/bin/env python3
"""NY-Open Shifting-Liquidation-Sweep ORB + 5m Breakout Entry Backtest Lab.

Tests the operator's exact chart observation (CoinGlass BTCUSDT 30m screenshots, 2026-12-22 & 2026-12-23):
  1. Anchor session at NY Open:
       - Fixed 20:00 IST (= 14:30 UTC, literal user rule)
       - DST-aware 09:30 America/New_York (13:30 UTC EDT / 14:30 UTC EST)
  2. Scan forward on 30m bars (up to scan_hrs) for the FIRST liquidation sweep bar
     (causal 48h rolling log1p Z / ModZ matching CoinGlass Z_Score_Liquidation).
  3. SHIFT RULE: If consecutive 30m bar(s) after the first sweep also print a
     liquidation sweep, shift the ORB candle forward to the latest consecutive sweep bar
     (compare NO_SHIFT vs SHIFT_SAME_SIDE vs SHIFT_ANY vs SHIFT_MAX1).
  4. Once the final ORB candle closes (ts_orb + 1800), switch to EXACT 5-minute bars:
       - Wait up to wait_hrs for a 5m bar CLOSE strictly outside the ORB High/Low.
       - Entry = breakout 5m bar close (strictly causal; also test next 5m open = same price).
       - Compare REV (buy high after long-liq flush / sell low after short-liq sweep),
         CONT (fade reversal -> trade flush direction), and BIDIR (first side to break).
  5. Stop-loss: ORB opposite edge (ORB_OPP), ORB midpoint (ORB_MID), or max(ORB_OPP, 1.0*ATR30).
     Exits evaluated on exact 5m bars (FAIL-CLOSED: SL checked BEFORE TP on same 5m bar!):
       - RR2_FIXED  (1:2 RR, no trail)
       - RR2_BE1    (1:2 RR + move SL to BE at +1R)
       - RR3_BE1    (1:3 RR + move SL to BE at +1R)
       - TRAIL_STEP1 (BE at +1R, +1R at +2R, +2R at +3R..., no hard TP)
       - TRAIL_ATR2  (trail 2.0*ATR30 behind peak once >= +1R, floor 0R, no hard TP)
       - TRAIL_ORB1  (trail 1.0*ORB width behind peak once >= +1R, floor 0R, no hard TP)
  6. Costs: 0bp gross, 10bp RT, 20bp RT + 0.05R stop slippage.
  7. Strict IS/OOS split matching repo: IS < 2026-04-01, OOS >= 2026-04-21.
  8. Dual-universe check: BTC alone, BF32 (BrightFunded 32), untouched EXT40.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from coinglass_live_3058.engine import BF_CRYPTO_32
from research.x_strategy_tournament_bf39 import TS_IS_END, TS_OOS_START

DATA_30M = REPO / "historical_data" / "cryptohft_agg_liq" / "30M"
DATA_5M = REPO / "historical_data" / "cryptohft_agg_liq" / "5M"
COLS = ["ts", "open", "high", "low", "close", "qvol", "short_liq_usd", "long_liq_usd", "oi_usd", "ex_count"]
NY_TZ = ZoneInfo("America/New_York")
IST_TZ = ZoneInfo("Asia/Kolkata")
OUT_JSON = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\scratch\ny_shift_orb_5m_results.json")


def pick_ext40() -> list[str]:
    """Deterministic untouched EXT40: top-40 non-BF32 liquid assets present in both 30M and 5M."""
    bf_set = set(BF_CRYPTO_32)
    cands = []
    for p in sorted(DATA_30M.glob("*.parquet")):
        sym = p.stem
        if sym in bf_set or not (DATA_5M / f"{sym}.parquet").exists():
            continue
        if sym.endswith("DOM") or sym in ("XAU", "XAG", "CL", "BZ", "NG", "XPT", "XPD", "PAXG", "EUR", "GBP", "JPY"):
            continue
        try:
            df = pd.read_parquet(p, columns=["qvol", "long_liq_usd", "short_liq_usd"])
            if len(df) < 12000:
                continue
            nz = ((df["long_liq_usd"].fillna(0) + df["short_liq_usd"].fillna(0)) > 0).sum()
            if nz < 2000:
                continue
            cands.append((float(df["qvol"].fillna(0).median()), sym))
        except Exception:
            continue
    cands.sort(reverse=True)
    return [sym for _, sym in cands[:40]]


def _single_window_mad(arr: np.ndarray, w: int, min_p: int) -> tuple[np.ndarray, np.ndarray]:
    """True single-window rolling median & MAD (all deviations computed against the current window's own median)."""
    n = len(arr)
    med = np.full(n, np.nan, dtype=np.float64)
    mad = np.full(n, np.nan, dtype=np.float64)
    if n < min_p:
        return med, mad
    for i in range(min_p - 1, n):
        win = arr[max(0, i - w + 1):i + 1]
        fin = win[np.isfinite(win)]
        if len(fin) < min_p:
            continue
        m = float(np.median(fin))
        med[i] = m
        mad[i] = float(np.median(np.abs(fin - m)))
    return med, mad


def load_sym(sym: str) -> tuple[dict[str, np.ndarray], dict[str, np.ndarray]] | None:
    p30 = DATA_30M / f"{sym}.parquet"
    p5 = DATA_5M / f"{sym}.parquet"
    if not p30.exists() or not p5.exists():
        return None
    d30 = pd.read_parquet(p30, columns=COLS).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    d5 = pd.read_parquet(p5, columns=COLS).sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    if len(d30) < 500 or len(d5) < 3000:
        return None

    # Causal rolling 48h (96 bars) Z & ModZ on log1p(liq_usd)
    w = 96
    res30: dict[str, np.ndarray] = {
        "ts": d30["ts"].to_numpy(np.int64),
        "o": d30["open"].to_numpy(np.float64),
        "h": d30["high"].to_numpy(np.float64),
        "l": d30["low"].to_numpy(np.float64),
        "c": d30["close"].to_numpy(np.float64),
        "qvol": d30["qvol"].fillna(0).to_numpy(np.float64),
        "long_liq": d30["long_liq_usd"].fillna(0).to_numpy(np.float64),
        "short_liq": d30["short_liq_usd"].fillna(0).to_numpy(np.float64),
    }
    tr = np.maximum(
        res30["h"] - res30["l"],
        np.maximum(
            np.abs(res30["h"] - np.roll(res30["c"], 1)),
            np.abs(res30["l"] - np.roll(res30["c"], 1)),
        ),
    )
    tr[0] = res30["h"][0] - res30["l"][0]
    res30["atr"] = pd.Series(tr).rolling(14, min_periods=14).mean().to_numpy(np.float64)

    for side in ("long", "short"):
        x = np.log1p(np.maximum(0.0, res30[f"{side}_liq"]))
        s = pd.Series(x)
        # Strictly causal: shift(1) so current spike does not inflate its own baseline!
        ps = s.shift(1)
        mu = ps.rolling(w, min_periods=48).mean()
        sd = ps.rolling(w, min_periods=48).std()
        z = ((s - mu) / sd.replace(0.0, np.nan)).fillna(0.0).to_numpy(np.float64)

        ps_arr = ps.to_numpy(np.float64)
        med_a, mad_a = _single_window_mad(ps_arr, w, 48)
        modz = np.where((mad_a > 1e-9) & np.isfinite(med_a), 0.6745 * (x - med_a) / np.where(mad_a > 1e-9, mad_a, 1.0), 0.0)
        # Positive-only single-window median Z fallback when many bars are zero
        pos_mask = np.where(res30[f"{side}_liq"] > 0, x, np.nan)
        pm_arr = pd.Series(pos_mask).shift(1).to_numpy(np.float64)
        pmed_a, pmad_a = _single_window_mad(pm_arr, w, 10)
        pmodz = np.where((pmad_a > 1e-9) & np.isfinite(pmed_a), 0.6745 * (x - pmed_a) / np.where(pmad_a > 1e-9, pmad_a, 1.0), 0.0)
        res30[f"{side}_z"] = z
        res30[f"{side}_modz"] = np.where(np.isfinite(mad_a) & (mad_a > 1e-9), modz, pmodz)

    # Precompute daily anchor indices
    dt_utc = pd.to_datetime(res30["ts"], unit="s", utc=True)
    # Fixed 20:00 IST == 14:30 UTC
    is_ist20 = (dt_utc.hour == 14) & (dt_utc.minute == 30)
    res30["idx_ist20"] = np.flatnonzero(is_ist20)
    # DST-aware NY 09:30
    dt_ny = dt_utc.tz_convert(NY_TZ)
    is_ny930 = (dt_ny.hour == 9) & (dt_ny.minute == 30)
    res30["idx_ny930"] = np.flatnonzero(is_ny930)

    # 5m arrays
    res5: dict[str, np.ndarray] = {
        "ts": d5["ts"].to_numpy(np.int64),
        "o": d5["open"].to_numpy(np.float64),
        "h": d5["high"].to_numpy(np.float64),
        "l": d5["low"].to_numpy(np.float64),
        "c": d5["close"].to_numpy(np.float64),
    }
    return res30, res5


def sim_5m_trade(
    ts5: np.ndarray,
    o5: np.ndarray,
    h5: np.ndarray,
    l5: np.ndarray,
    c5: np.ndarray,
    i_entry: int,
    direction: int,
    entry_px: float,
    sl_init: float,
    orb_w: float,
    atr30: float,
    exit_mode: str,
    max_hold_bars: int = 288,  # 24h on 5m
    slip_r: float = 0.05,
    fee_rt_bp: float = 20.0,
) -> tuple[float, float, int, int, str]:
    """Fail-closed 5m exit simulator. Checks SL strictly BEFORE TP on every bar."""
    risk = abs(entry_px - sl_init)
    if risk <= 1e-12 or entry_px <= 0:
        return 0.0, 0.0, ts5[i_entry], 0, "BAD"
    sl = sl_init
    tp = None
    if exit_mode == "RR2_FIXED":
        tp = entry_px + direction * 2.0 * risk
    elif exit_mode == "RR2_BE1":
        tp = entry_px + direction * 2.0 * risk
    elif exit_mode == "RR3_BE1":
        tp = entry_px + direction * 3.0 * risk

    peak_px = entry_px
    max_r = 0.0
    n = len(ts5)
    end_i = min(n - 1, i_entry + max_hold_bars)
    exit_i = end_i
    exit_px = c5[end_i]
    reason = "TIME"

    for j in range(i_entry + 1, end_i + 1):
        # 1) Fail-closed SL check first against current active SL
        if direction == 1:
            if l5[j] <= sl:
                exit_px = sl - slip_r * risk
                exit_i = j
                reason = "SL"
                break
            if tp is not None and h5[j] >= tp:
                exit_px = tp
                exit_i = j
                reason = "TP"
                break
            fav = h5[j]
            if fav > peak_px:
                peak_px = fav
            cur_r = (peak_px - entry_px) / risk
        else:
            if h5[j] >= sl:
                exit_px = sl + slip_r * risk
                exit_i = j
                reason = "SL"
                break
            if tp is not None and l5[j] <= tp:
                exit_px = tp
                exit_i = j
                reason = "TP"
                break
            fav = l5[j]
            if fav < peak_px:
                peak_px = fav
            cur_r = (entry_px - peak_px) / risk

        if cur_r > max_r:
            max_r = cur_r

        # 2) Trailing SL updates AFTER bar completes (no intrabar lookahead!)
        new_sl = sl
        if exit_mode in ("RR2_BE1", "RR3_BE1"):
            if max_r >= 1.0:
                cand = entry_px
                new_sl = max(new_sl, cand) if direction == 1 else min(new_sl, cand)
        elif exit_mode == "TRAIL_STEP1":
            if max_r >= 1.0:
                lock_r = math.floor(max_r) - 1.0  # +1R->0R, +2R->+1R, +3R->+2R
                cand = entry_px + direction * lock_r * risk
                new_sl = max(new_sl, cand) if direction == 1 else min(new_sl, cand)
        elif exit_mode == "TRAIL_ATR2":
            if max_r >= 1.0 and atr30 > 0:
                cand = peak_px - direction * 2.0 * atr30
                floor_px = entry_px
                if direction == 1:
                    new_sl = max(new_sl, floor_px, cand)
                else:
                    new_sl = min(new_sl, floor_px, cand)
        elif exit_mode == "TRAIL_ORB1":
            if max_r >= 1.0 and orb_w > 0:
                cand = peak_px - direction * 1.0 * orb_w
                floor_px = entry_px
                if direction == 1:
                    new_sl = max(new_sl, floor_px, cand)
                else:
                    new_sl = min(new_sl, floor_px, cand)
        sl = new_sl

    gross_r = direction * (exit_px - entry_px) / risk
    # Fee in R = fee_rt_pct / stop_pct
    stop_pct = risk / entry_px
    fee_r = (fee_rt_bp / 10000.0) / max(stop_pct, 1e-6)
    net_r = gross_r - fee_r
    return gross_r, net_r, int(ts5[exit_i]), exit_i - i_entry, reason


def run_config(
    data_map: dict[str, tuple[dict[str, np.ndarray], dict[str, np.ndarray]]],
    *,
    anchor: str = "ist20",
    metric: str = "z",
    thresh: float = 2.0,
    scan_bars: int = 8,         # 4h on 30m
    shift_mode: str = "SHIFT_SAME",  # NO_SHIFT | SHIFT_SAME | SHIFT_ANY | SHIFT_MAX1
    side_filter: str = "BOTH",  # BOTH | LONG_LIQ | SHORT_LIQ
    dir_mode: str = "REV",      # REV | CONT | BIDIR
    wait_5m: int = 48,          # 4h on 5m after ORB closes
    sl_mode: str = "ORB_OPP",   # ORB_OPP | ORB_MID | MAX_ATR1
    exit_mode: str = "RR2_BE1",
    fee_rt_bp: float = 20.0,
    slip_r: float = 0.05,
    min_orb_pct: float = 0.0020,
    max_orb_pct: float = 0.0400,
    trace_syms: set[str] | None = None,
) -> pd.DataFrame:
    rows = []
    idx_key = "idx_ist20" if anchor == "ist20" else "idx_ny930"
    for sym, (d30, d5) in data_map.items():
        ts30 = d30["ts"]
        h30, l30, c30 = d30["h"], d30["l"], d30["c"]
        atr30_arr = d30["atr"]
        lz = d30[f"long_{metric}"]
        sz = d30[f"short_{metric}"]
        n30 = len(ts30)
        ts5, o5, h5, l5, c5 = d5["ts"], d5["o"], d5["h"], d5["l"], d5["c"]
        n5 = len(ts5)

        def is_sweep(k: int) -> int:
            # Returns +1 long-liq sweep, -1 short-liq sweep, 2 both (dominant side wins), 0 none
            l_hit = (lz[k] >= thresh) and (side_filter in ("BOTH", "LONG_LIQ"))
            s_hit = (sz[k] >= thresh) and (side_filter in ("BOTH", "SHORT_LIQ"))
            if l_hit and s_hit:
                return 1 if lz[k] >= sz[k] else -1
            if l_hit:
                return 1
            if s_hit:
                return -1
            return 0

        for a_idx in d30[idx_key]:
            if a_idx < 100 or a_idx + scan_bars >= n30:
                continue
            # 1) Find first sweep candle within scan window [a_idx, a_idx + scan_bars)
            sw_idx = -1
            sw_type = 0
            for k in range(a_idx, min(n30 - 1, a_idx + scan_bars)):
                st = is_sweep(k)
                if st != 0:
                    sw_idx = k
                    sw_type = st
                    break
            if sw_idx < 0:
                continue

            first_sw_ts = int(ts30[sw_idx])
            shifts = 0
            ended_by_quiet = False
            # 2) Shift ORB forward on consecutive liquidation sweep candles
            if shift_mode != "NO_SHIFT":
                max_sh = 1 if shift_mode == "SHIFT_MAX1" else 6
                k = sw_idx + 1
                while k < n30 - 1 and shifts < max_sh and (k - a_idx) < scan_bars + 4:
                    st2 = is_sweep(k)
                    if st2 == 0:
                        ended_by_quiet = True
                        break
                    if shift_mode in ("SHIFT_SAME", "SHIFT_MAX1") and st2 != sw_type:
                        ended_by_quiet = True
                        break
                    sw_idx = k
                    sw_type = st2
                    shifts += 1
                    k += 1

            orb_ts = int(ts30[sw_idx])
            # Strictly causal: if shift stopped because bar sw_idx+1 was quiet/different, ORB is ONLY known once bar sw_idx+1 closes!
            orb_known_at = (int(ts30[sw_idx + 1]) + 1800) if (ended_by_quiet and sw_idx + 1 < n30) else (orb_ts + 1800)
            orb_h = float(h30[sw_idx])
            orb_l = float(l30[sw_idx])
            orb_w = orb_h - orb_l
            orb_mid = 0.5 * (orb_h + orb_l)
            if orb_mid <= 0:
                continue
            orb_pct = orb_w / orb_mid
            if orb_pct < min_orb_pct or orb_pct > max_orb_pct:
                continue
            atr30 = float(atr30_arr[sw_idx]) if np.isfinite(atr30_arr[sw_idx]) else orb_w

            # 3) Map to first 5m candle AFTER ORB is causally KNOWN (no peek ahead!)
            j0 = int(np.searchsorted(ts5, orb_known_at, side="left"))
            if j0 >= n5 - 6:
                continue
            j_end = min(n5 - 3, j0 + wait_5m)

            # Determine allowed breakout direction
            want_dir = 0
            if dir_mode == "REV":
                want_dir = 1 if sw_type == 1 else -1   # long-liq flush -> buy breakout high; short-liq -> sell low
            elif dir_mode == "CONT":
                want_dir = -1 if sw_type == 1 else 1   # long-liq flush -> sell breakdown low
            else:
                want_dir = 0  # BIDIR: first close outside ORB

            i_entry = -1
            direction = 0
            for j in range(j0, j_end):
                cj = c5[j]
                if want_dir >= 0 and cj > orb_h:
                    if want_dir == 1 or want_dir == 0:
                        i_entry = j
                        direction = 1
                        break
                if want_dir <= 0 and cj < orb_l:
                    if want_dir == -1 or want_dir == 0:
                        i_entry = j
                        direction = -1
                        break
            if i_entry < 0 or i_entry + 1 >= n5:
                continue
            # Executable fill = NEXT 5m bar OPEN after breakout close
            i_fill = i_entry + 1
            entry_px = float(o5[i_fill])
            if sl_mode == "ORB_OPP":
                sl_init = orb_l if direction == 1 else orb_h
            elif sl_mode == "ORB_MID":
                sl_init = orb_mid
            else:  # MAX_ATR1
                min_dist = 1.0 * atr30
                opp = orb_l if direction == 1 else orb_h
                if direction == 1:
                    sl_init = min(opp, entry_px - min_dist)
                else:
                    sl_init = max(opp, entry_px + min_dist)

            if direction == 1 and sl_init >= entry_px:
                continue
            if direction == -1 and sl_init <= entry_px:
                continue

            gross_r, net_r, exit_ts, hold_5m, reason = sim_5m_trade(
                ts5, o5, h5, l5, c5, i_fill, direction, entry_px, sl_init,
                orb_w, atr30, exit_mode=exit_mode, max_hold_bars=288,
                slip_r=slip_r, fee_rt_bp=fee_rt_bp,
            )
            gross_r0, net_r10, _, _, _ = sim_5m_trade(
                ts5, o5, h5, l5, c5, i_fill, direction, entry_px, sl_init,
                orb_w, atr30, exit_mode=exit_mode, max_hold_bars=288,
                slip_r=0.0, fee_rt_bp=10.0,
            )
            rows.append({
                "sym": sym,
                "ts_anchor": int(ts30[a_idx]),
                "ts_first_sw": first_sw_ts,
                "ts_orb": orb_ts,
                "shifts": shifts,
                "sw_type": sw_type,
                "ts_entry": int(ts5[i_fill]),
                "ts_exit": exit_ts,
                "dir": direction,
                "entry": entry_px,
                "sl": sl_init,
                "orb_pct": orb_pct * 100.0,
                "stop_pct": abs(entry_px - sl_init) / entry_px * 100.0,
                "gross_r": gross_r0,
                "net_r10": net_r10,
                "net_r20": net_r,
                "hold_h": hold_5m * 5.0 / 60.0,
                "reason": reason,
            })

            if trace_syms and sym in trace_syms and orb_ts >= int(pd.Timestamp("2026-12-21", tz="UTC").timestamp()):
                print(
                    f"  TRACE {sym}: first={pd.to_datetime(first_sw_ts, unit='s', utc=True).tz_convert(IST_TZ).strftime('%m-%d %H:%M')} "
                    f"orb={pd.to_datetime(orb_ts, unit='s', utc=True).tz_convert(IST_TZ).strftime('%m-%d %H:%M')} "
                    f"shifts={shifts} sw={sw_type} dir={direction} "
                    f"ent={pd.to_datetime(ts5[i_entry], unit='s', utc=True).tz_convert(IST_TZ).strftime('%m-%d %H:%M')}@{entry_px:.1f} "
                    f"sl={sl_init:.1f} net20={net_r:+.2f}R ({reason})"
                )

    return pd.DataFrame(rows)


def summarize(tdf: pd.DataFrame, col: str = "net_r20") -> dict[str, Any]:
    if len(tdf) == 0:
        return dict(n=0, wr=0.0, tot=0.0, avg=0.0, pf=0.0, is_r=0.0, oos_r=0.0, oos_n=0, oos_avg=0.0, sh=0.0)
    r = tdf[col].to_numpy(np.float64)
    ts = tdf["ts_entry"].to_numpy(np.int64)
    gp = r[r > 0].sum()
    gl = abs(r[r < 0].sum())
    pf = float(gp / gl) if gl > 0 else (9.99 if gp > 0 else 0.0)
    m_is = ts <= TS_IS_END
    m_oos = ts >= TS_OOS_START
    # daily Sharpe (equal 1R sum per day)
    days = pd.to_datetime(tdf["ts_exit"], unit="s", utc=True).dt.floor("D")
    dr = pd.Series(r, index=days).groupby(level=0).sum()
    idx = pd.date_range("2025-07-01", "2026-12-26", freq="D", tz="UTC")
    dr = dr.reindex(idx, fill_value=0.0)
    sh = float(dr.mean() / (dr.std() + 1e-12) * math.sqrt(365))
    return dict(
        n=int(len(r)),
        wr=round(float((r > 0).mean() * 100), 1),
        tot=round(float(r.sum()), 1),
        avg=round(float(r.mean()), 3),
        pf=round(pf, 2),
        gross=round(float(tdf["gross_r"].sum()), 1),
        net10=round(float(tdf["net_r10"].sum()), 1),
        is_r=round(float(r[m_is].sum()), 1),
        oos_r=round(float(r[m_oos].sum()), 1),
        oos_n=int(m_oos.sum()),
        oos_avg=round(float(r[m_oos].mean()), 3) if m_oos.sum() > 0 else 0.0,
        sh=round(sh, 2),
        shifts_pct=round(float((tdf["shifts"] > 0).mean() * 100), 1),
    )


def main() -> None:
    print("Loading BTC + BF32 30M & 5M...")
    bf_data = {}
    for sym in BF_CRYPTO_32:
        loaded = load_sym(sym)
        if loaded is not None:
            bf_data[sym] = loaded
    btc_data = {"BTC": bf_data["BTC"]}
    print(f"Loaded BF32={len(bf_data)} assets")

    # 1) Exact screenshot verification on BTC
    print("\n=== SCREENSHOT SANITY TRACE (BTC, Fixed 20:00 IST, ModZ>=2.5, SHIFT_SAME, REV, RR2_BE1) ===")
    t_btc = run_config(btc_data, anchor="ist20", metric="modz", thresh=2.5, shift_mode="SHIFT_SAME",
                       side_filter="LONG_LIQ", dir_mode="REV", exit_mode="RR2_BE1", trace_syms={"BTC"})
    print("BTC Summary (ModZ>=2.5 LongLiq REV RR2_BE1):", summarize(t_btc))

    # 2) BTC-only ablation across key user hypotheses
    print("\n=== PART A: BTC ONLY — SHIFTING ORB & EXIT ABLATION (20bp+0.05R & gross) ===")
    btc_tests = [
        ("BTC IST20 Z>=2.0 NO_SHIFT  REV   RR2_FIXED",  dict(anchor="ist20", metric="z", thresh=2.0, shift_mode="NO_SHIFT",   dir_mode="REV",   exit_mode="RR2_FIXED")),
        ("BTC IST20 Z>=2.0 SHIFT_SAME REV  RR2_FIXED",  dict(anchor="ist20", metric="z", thresh=2.0, shift_mode="SHIFT_SAME", dir_mode="REV",   exit_mode="RR2_FIXED")),
        ("BTC IST20 Z>=2.0 SHIFT_ANY  REV  RR2_FIXED",  dict(anchor="ist20", metric="z", thresh=2.0, shift_mode="SHIFT_ANY",  dir_mode="REV",   exit_mode="RR2_FIXED")),
        ("BTC IST20 Z>=2.0 SHIFT_SAME REV  RR2_BE1",    dict(anchor="ist20", metric="z", thresh=2.0, shift_mode="SHIFT_SAME", dir_mode="REV",   exit_mode="RR2_BE1")),
        ("BTC IST20 Z>=2.0 SHIFT_SAME REV  TRAIL_STEP1",dict(anchor="ist20", metric="z", thresh=2.0, shift_mode="SHIFT_SAME", dir_mode="REV",   exit_mode="TRAIL_STEP1")),
        ("BTC IST20 Z>=2.0 SHIFT_SAME REV  TRAIL_ATR2", dict(anchor="ist20", metric="z", thresh=2.0, shift_mode="SHIFT_SAME", dir_mode="REV",   exit_mode="TRAIL_ATR2")),
        ("BTC IST20 Z>=2.0 SHIFT_SAME CONT RR2_FIXED",  dict(anchor="ist20", metric="z", thresh=2.0, shift_mode="SHIFT_SAME", dir_mode="CONT",  exit_mode="RR2_FIXED")),
        ("BTC IST20 Z>=2.0 SHIFT_SAME BIDIR RR2_FIXED", dict(anchor="ist20", metric="z", thresh=2.0, shift_mode="SHIFT_SAME", dir_mode="BIDIR", exit_mode="RR2_FIXED")),
        ("BTC IST20 ModZ>=2.5 SHIFT_SAME REV RR2_FIXED",dict(anchor="ist20", metric="modz", thresh=2.5, shift_mode="SHIFT_SAME", dir_mode="REV", exit_mode="RR2_FIXED")),
        ("BTC IST20 ModZ>=2.5 SHIFT_SAME REV TRAIL_STEP1",dict(anchor="ist20", metric="modz", thresh=2.5, shift_mode="SHIFT_SAME", dir_mode="REV", exit_mode="TRAIL_STEP1")),
        ("BTC NY930 Z>=2.0 SHIFT_SAME REV  RR2_FIXED",  dict(anchor="ny930", metric="z", thresh=2.0, shift_mode="SHIFT_SAME", dir_mode="REV",   exit_mode="RR2_FIXED")),
        ("BTC NY930 Z>=2.0 SHIFT_SAME REV  TRAIL_STEP1",dict(anchor="ny930", metric="z", thresh=2.0, shift_mode="SHIFT_SAME", dir_mode="REV",   exit_mode="TRAIL_STEP1")),
        ("BTC NY930 Z>=2.0 SHIFT_SAME CONT RR2_FIXED",  dict(anchor="ny930", metric="z", thresh=2.0, shift_mode="SHIFT_SAME", dir_mode="CONT",  exit_mode="RR2_FIXED")),
        ("BTC NY930 Z>=2.0 SHIFT_SAME BIDIR RR2_FIXED", dict(anchor="ny930", metric="z", thresh=2.0, shift_mode="SHIFT_SAME", dir_mode="BIDIR", exit_mode="RR2_FIXED")),
    ]
    btc_res = []
    for label, kw in btc_tests:
        tdf = run_config(btc_data, **kw)
        s = summarize(tdf)
        btc_res.append((label, s))
        print(f"{label:48s} | N={s['n']:3d} sh%={s['shifts_pct']:4.1f} | WR={s['wr']:4.1f}% | Gr={s['gross']:+6.1f}R N10={s['net10']:+6.1f}R N20={s['tot']:+6.1f}R | IS={s['is_r']:+5.1f} OOS={s['oos_r']:+5.1f} | PF={s['pf']:.2f} Sh={s['sh']:+.2f}")

    # 3) BF32 Systematic Grid (32 liquid crypto assets — high statistical power!)
    print("\n=== PART B: BF32 (32 ASSETS) SYSTEMATIC GRID (5m EXACT, SL-FIRST, 20bp+0.05R) ===")
    grid = []
    for anchor in ("ist20", "ny930"):
        for metric, th in (("z", 1.5), ("z", 2.0), ("z", 2.5), ("modz", 2.5), ("modz", 3.0)):
            for shift_mode in ("NO_SHIFT", "SHIFT_SAME", "SHIFT_ANY"):
                for dir_mode in ("REV", "CONT", "BIDIR"):
                    for exit_mode in ("RR2_FIXED", "RR2_BE1", "TRAIL_STEP1", "TRAIL_ATR2"):
                        # Keep grid focused & fast
                        if (metric, th) in (("z", 1.5), ("modz", 3.0)) and exit_mode in ("RR2_BE1", "TRAIL_ATR2"):
                            continue
                        if dir_mode == "BIDIR" and shift_mode == "SHIFT_ANY":
                            continue
                        grid.append((anchor, metric, th, shift_mode, dir_mode, exit_mode))

    bf_rows = []
    for anchor, metric, th, shift_mode, dir_mode, exit_mode in grid:
        tdf = run_config(bf_data, anchor=anchor, metric=metric, thresh=th,
                         shift_mode=shift_mode, dir_mode=dir_mode, exit_mode=exit_mode)
        s = summarize(tdf)
        bf_rows.append(dict(anchor=anchor, metric=metric, th=th, shift=shift_mode, dir=dir_mode, exit=exit_mode, **s))

    bdf = pd.DataFrame(bf_rows).sort_values("tot", ascending=False)
    print("\n--- TOP 15 BY BF32 NET20 R ---")
    print(bdf.head(15)[["anchor","metric","th","shift","dir","exit","n","wr","gross","net10","tot","is_r","oos_r","pf","sh","shifts_pct"]].to_string(index=False))
    print("\n--- BOTTOM 5 BY BF32 NET20 R ---")
    print(bdf.tail(5)[["anchor","metric","th","shift","dir","exit","n","wr","gross","net10","tot","is_r","oos_r","pf","sh","shifts_pct"]].to_string(index=False))

    # Direct head-to-head: NO_SHIFT vs SHIFT_SAME vs SHIFT_ANY across matched configs
    print("\n--- HEAD-TO-HEAD: EFFECT OF SHIFTING ORB (mean across matched BF32 configs) ---")
    print(bdf.groupby(["dir", "shift"])[["gross", "net10", "tot", "oos_r", "wr", "pf"]].mean().round(2).to_string())

    # 4) Untouched EXT40 validation of top 5 + user's exact literal spec!
    print("\n=== PART C: UNTOUCHED EXT40 VALIDATION (TOP 5 + USER LITERAL SPEC) ===")
    ext_syms = pick_ext40()
    ext_data = {}
    for sym in ext_syms:
        loaded = load_sym(sym)
        if loaded is not None:
            ext_data[sym] = loaded
    print(f"Loaded EXT40={len(ext_data)} assets")

    val_specs = []
    # Add literal user specs
    val_specs.append(("USER_LITERAL_IST20_Z2_SHIFT_REV_RR2_BE1", dict(anchor="ist20", metric="z", thresh=2.0, shift_mode="SHIFT_SAME", dir_mode="REV", exit_mode="RR2_BE1")))
    val_specs.append(("USER_LITERAL_IST20_Z2_SHIFT_REV_TRAIL_STEP1", dict(anchor="ist20", metric="z", thresh=2.0, shift_mode="SHIFT_SAME", dir_mode="REV", exit_mode="TRAIL_STEP1")))
    val_specs.append(("USER_LITERAL_NY930_Z2_SHIFT_REV_RR2_BE1", dict(anchor="ny930", metric="z", thresh=2.0, shift_mode="SHIFT_SAME", dir_mode="REV", exit_mode="RR2_BE1")))
    val_specs.append(("USER_LITERAL_NY930_MODZ25_SHIFT_REV_TRAIL_ATR2", dict(anchor="ny930", metric="modz", thresh=2.5, shift_mode="SHIFT_SAME", dir_mode="REV", exit_mode="TRAIL_ATR2")))
    for _, r in bdf.head(6).iterrows():
        nm = f"TOP_{r.anchor}_{r.metric}{r.th}_{r['shift']}_{r['dir']}_{r['exit']}"
        val_specs.append((nm, dict(anchor=r.anchor, metric=r.metric, thresh=float(r.th), shift_mode=r["shift"], dir_mode=r["dir"], exit_mode=r["exit"])))

    ext_results = []
    for nm, kw in val_specs:
        s_bf = summarize(run_config(bf_data, **kw))
        s_ex = summarize(run_config(ext_data, **kw))
        ext_results.append(dict(name=nm, bf=s_bf, ext40=s_ex))
        print(
            f"{nm:50s} | BF: n={s_bf['n']:4d} Gr={s_bf['gross']:+6.1f} N20={s_bf['tot']:+6.1f} OOS={s_bf['oos_r']:+5.1f} PF={s_bf['pf']:.2f} "
            f"| EXT40: n={s_ex['n']:4d} Gr={s_ex['gross']:+6.1f} N20={s_ex['tot']:+6.1f} OOS={s_ex['oos_r']:+5.1f} PF={s_ex['pf']:.2f}"
        )

    # Save side-by-side SL/exit ablation for best variant
    best = bdf.iloc[0]
    print(f"\n=== PART D: SL & SIDE & WAIT ABLATION ON TOP BF32 ({best.anchor} {best.metric}>={best.th} {best['shift']} {best['dir']} {best['exit']}) ===")
    ab_rows = []
    for sl_m in ("ORB_OPP", "ORB_MID", "MAX_ATR1"):
        for side_f in ("BOTH", "LONG_LIQ", "SHORT_LIQ"):
            for ex_m in ("RR2_FIXED", "RR2_BE1", "RR3_BE1", "TRAIL_STEP1", "TRAIL_ATR2", "TRAIL_ORB1"):
                kw = dict(anchor=best.anchor, metric=best.metric, thresh=float(best.th),
                          shift_mode=best["shift"], dir_mode=best["dir"],
                          sl_mode=sl_m, side_filter=side_f, exit_mode=ex_m)
                s_bf = summarize(run_config(bf_data, **kw))
                ab_rows.append(dict(sl=sl_m, side=side_f, exit=ex_m, **s_bf))
    adf = pd.DataFrame(ab_rows).sort_values("tot", ascending=False)
    print(adf.head(12)[["sl","side","exit","n","wr","gross","net10","tot","is_r","oos_r","pf","sh"]].to_string(index=False))

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps({
        "btc_tests": btc_res,
        "bf_top15": bdf.head(15).to_dict(orient="records"),
        "bf_bottom5": bdf.tail(5).to_dict(orient="records"),
        "ext40_val": ext_results,
        "ablation_top12": adf.head(12).to_dict(orient="records"),
    }, indent=2))
    print(f"\nSaved {OUT_JSON}")


if __name__ == "__main__":
    main()

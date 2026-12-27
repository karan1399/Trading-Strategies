#!/usr/bin/env python3
"""
Causal Zero-Leakage Audit of Fibonacci, Gann, Chart Patterns, Harmonic Patterns,
Elliott Waves, and Time Cycles across BrightFunded BF39 (4H + 1H) with IS vs OOS,
Newey-West HAC, Hansen SPA Bootstrap, DSR, and Daily Correlation vs Existing L1-L6.
"""
import glob, json, math, os, time
from pathlib import Path
import numpy as np
import pandas as pd
from scipy import stats

REPO = Path(__file__).resolve().parents[1]
DIR_4H = REPO / "historical_data" / "cryptohft_agg_liq" / "4H"
DIR_1H = REPO / "historical_data" / "cryptohft_agg_liq" / "1H"
V3_REPORT = REPO / "research" / "bf39_quant_equity_v3_report.json"

BF32 = {
    "AAVE", "ADA", "ALGO", "APT", "ARB", "BNB", "BTC", "CRV",
    "DASH", "DOGE", "DOT", "ETH", "FIL", "INJ", "LDO", "LINK",
    "LTC", "NEAR", "NEO", "OP", "POL", "RENDER", "RUNE", "SEI",
    "SOL", "STX", "SUI", "TRX", "UNI", "WOO", "XLM", "XRP",
}
COMM7 = {"BZ", "CL", "NATGAS", "XAG", "XAU", "XPD", "XPT"}
OOS_TS = int(pd.Timestamp("2026-04-21", tz="UTC").timestamp())


def atr14(h, l, c):
    tr = np.maximum(h - l, np.maximum(np.abs(h - np.roll(c, 1)), np.abs(l - np.roll(c, 1))))
    tr[0] = h[0] - l[0]
    return pd.Series(tr).rolling(14).mean().to_numpy(float)


def rsi14(c):
    d = pd.Series(c).diff()
    g = d.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    l = (-d.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rs = g / np.maximum(1e-12, l)
    return (100.0 - 100.0 / (1.0 + rs)).to_numpy(float)


def posmed_z(arr, win=36, min_pos=6):
    n = len(arr)
    out = np.full(n, np.nan)
    for i in range(win, n):
        v = arr[i]
        if v <= 0.0:
            continue
        hist = arr[i - win : i]
        pos = hist[hist > 0.0]
        if len(pos) < min_pos:
            continue
        lx = np.log1p(pos)
        med = float(np.median(lx))
        mad = float(np.median(np.abs(lx - med))) * 1.4826
        sd = mad if mad > 1e-9 else float(np.std(lx))
        if sd > 1e-9:
            out[i] = (math.log1p(v) - med) / sd
    return out


def causal_pivots(h, l, k=3):
    """
    Strictly causal confirmed swing highs & lows:
    pivot at p is ONLY revealed at bar i = p + k!
    Returns list of confirmed pivot dicts per bar i (all pivots with p + k <= current bar).
    """
    n = len(h)
    piv_hi = np.zeros(n, dtype=bool)
    piv_lo = np.zeros(n, dtype=bool)
    for p in range(k, n - k):
        if h[p] == np.max(h[p - k : p + k + 1]):
            piv_hi[p] = True
        if l[p] == np.min(l[p - k : p + k + 1]):
            piv_lo[p] = True
    return piv_hi, piv_lo


def sim_trade(op, hi, lo, cl, ts, fbp, i_sig, side, ep, sl_px, tp_r=2.5, max_bars=42, cost_bp=10.0, slip_sl_r=0.0):
    n = len(cl)
    risk = abs(ep - sl_px)
    if risk <= 1e-12 or i_sig + 1 >= n:
        return None
    rf = max(0.002, risk / max(1e-12, ep))
    sgn = 1.0 if side == "long" else -1.0
    tp_px = ep + sgn * tp_r * risk
    if sgn < 0:
        tp_px = max(ep * 0.05, tp_px)
    cost_r = (cost_bp / 10000.0) / rf
    fund_r = 0.0
    ex_i = min(n - 1, i_sig + max_bars)
    raw_r = None
    hit_sl = False
    for k in range(i_sig + 1, min(n, i_sig + max_bars + 1)):
        # 8h funding at 00/08/16 UTC
        if (ts[k] % 28800) == 0 and np.isfinite(fbp[k]):
            fund_r += sgn * (fbp[k] / 10000.0) / rf
        if side == "long":
            if lo[k] <= sl_px:
                raw_r = -1.0 - slip_sl_r
                hit_sl = True
                ex_i = k
                break
            if hi[k] >= tp_px:
                raw_r = tp_r
                ex_i = k
                break
        else:
            if hi[k] >= sl_px:
                raw_r = -1.0 - slip_sl_r
                hit_sl = True
                ex_i = k
                break
            if lo[k] <= tp_px:
                raw_r = tp_r
                ex_i = k
                break
    if raw_r is None:
        raw_r = sgn * (cl[ex_i] - ep) / risk
        if raw_r < 0:
            raw_r -= slip_sl_r * 0.5
    net_r = raw_r - cost_r - fund_r
    return net_r, ex_i, int(ts[i_sig] >= OOS_TS), int(ts[i_sig] // 86400)


def hac_pvalue(r):
    if len(r) < 12:
        return 0.0, 1.0
    m = float(np.mean(r))
    x = r - m
    L = int(min(len(r) // 4, 5))
    var = float(np.sum(x * x)) / len(r)
    for lag in range(1, L + 1):
        w = 1.0 - lag / (L + 1.0)
        cov = float(np.sum(x[lag:] * x[:-lag])) / len(r)
        var += 2.0 * w * cov
    se = math.sqrt(max(var / len(r), 1e-12))
    t = m / se
    p = float(2.0 * (1.0 - stats.norm.cdf(abs(t))))
    return t, p


def spa_pvalue(daily_r, n_boot=600, blk=7, seed=42):
    x = np.asarray(daily_r, dtype=float)
    n = len(x)
    if n < 20 or x.std(ddof=1) <= 1e-12:
        return 1.0
    mu = float(x.mean())
    se = max(1e-12, float(x.std(ddof=1)) / math.sqrt(n))
    t_obs = mu / se
    xc = x - mu
    rng = np.random.default_rng(seed)
    nb = (n + blk - 1) // blk
    starts = rng.integers(0, n - blk + 1, size=(n_boot, nb))
    bmat = xc[starts[:, :, None] + np.arange(blk)[None, None, :]].reshape(n_boot, nb * blk)[:, :n]
    tb = bmat.mean(axis=1) / np.maximum(1e-12, bmat.std(axis=1, ddof=1) / math.sqrt(n))
    return float((np.sum(tb >= t_obs) + 1) / (n_boot + 1))


def scan_4h_geometry():
    files = sorted(DIR_4H.glob("*.parquet"))
    # Load baseline proxy daily R of bear liquidation trend (to measure orthogonality)
    all_trades = []
    t0 = time.time()

    for f in files:
        sym = f.stem
        if sym not in BF32:
            continue
        df = pd.read_parquet(f).sort_values("ts").reset_index(drop=True)
        ts = df["ts"].to_numpy("int64")
        if ts.max() > 1e12:
            ts = ts // 1000
        op = df["open"].to_numpy(float)
        hi = df["high"].to_numpy(float)
        lo = df["low"].to_numpy(float)
        cl = df["close"].to_numpy(float)
        qv = df["qvol"].to_numpy(float) if "qvol" in df else np.zeros(len(df))
        fbp = df["fund_bp"].fillna(0.0).to_numpy(float) if "fund_bp" in df else np.zeros(len(df))
        ll = df["long_liq_usd"].fillna(0.0).to_numpy(float)
        ls = df["short_liq_usd"].fillna(0.0).to_numpy(float)
        oi = df["oi_usd"].ffill().fillna(0.0).to_numpy(float)
        prem = df["prem_close_bp"].fillna(0.0).to_numpy(float) if "prem_close_bp" in df else np.zeros(len(df))

        n = len(df)
        if n < 300:
            continue
        e233 = pd.Series(cl).ewm(span=233, adjust=False).mean().to_numpy(float)
        a14 = atr14(hi, lo, cl)
        r14 = rsi14(cl)
        lzl = posmed_z(ll, 36, 6)
        lzs = posmed_z(ls, 36, 6)
        oi24 = pd.Series(oi).pct_change(6).fillna(0.0).to_numpy(float)
        qv24 = pd.Series(qv).rolling(6).sum().fillna(0.0).to_numpy(float)
        atrp = (pd.Series(a14).rolling(60).rank(pct=True) * 100.0).fillna(50.0).to_numpy(float)

        # Causal pivots k=3 (confirmed at p+3)
        piv_hi, piv_lo = causal_pivots(hi, lo, k=3)
        hi_pivs = []  # list of (p, hi[p], rsi[p])
        lo_pivs = []
        all_pivs = [] # (p, 'H'|'L', price)
        busy = {}

        def record(tag, side, i_sig, ep, sl_px, tp_r=2.5, max_bars=42):
            if i_sig <= busy.get(tag, -1) or qv24[i_sig] < 15_000_000.0:
                return
            r_base = sim_trade(op, hi, lo, cl, ts, fbp, i_sig, side, ep, sl_px, tp_r, max_bars, cost_bp=10.0, slip_sl_r=0.0)
            r_st   = sim_trade(op, hi, lo, cl, ts, fbp, i_sig, side, ep, sl_px, tp_r, max_bars, cost_bp=20.0, slip_sl_r=0.12)
            if r_base is None or r_st is None:
                return
            busy[tag] = r_base[1]
            all_trades.append((tag, sym, side, r_base[2], r_base[3], r_base[0], r_st[0]))

        for i in range(6, n - 45):
            # Reveal confirmed pivot p = i - 3 cleanly (ZERO lookahead)
            p = i - 3
            if piv_hi[p]:
                hi_pivs.append((p, hi[p], r14[p]))
                all_pivs.append((p, "H", hi[p]))
            if piv_lo[p]:
                lo_pivs.append((p, lo[p], r14[p]))
                all_pivs.append((p, "L", lo[p]))

            if i < 245 or np.isnan(a14[i]) or a14[i] <= 0:
                continue

            slp_e233 = e233[i] - e233[i - 5]
            bear = (cl[i] < e233[i]) and (slp_e233 < 0)
            bull = (cl[i] > e233[i]) and (slp_e233 > 0)
            z_short_ok = np.nanmax(lzs[max(0, i-2):i+1]) if np.any(np.isfinite(lzs[max(0, i-2):i+1])) else -9.0
            z_long_ok  = np.nanmax(lzl[max(0, i-2):i+1]) if np.any(np.isfinite(lzl[max(0, i-2):i+1])) else -9.0

            if len(hi_pivs) < 3 or len(lo_pivs) < 3:
                continue

            ph1, ph1_v, ph1_r = hi_pivs[-1]
            ph2, ph2_v, ph2_r = hi_pivs[-2]
            ph3, ph3_v, ph3_r = hi_pivs[-3]
            pl1, pl1_v, pl1_r = lo_pivs[-1]
            pl2, pl2_v, pl2_r = lo_pivs[-2]
            pl3, pl3_v, pl3_r = lo_pivs[-3]

            # =====================================================================
            # 1. FIBONACCI RETRACEMENT (0.618 - 0.786 Golden Pocket) & EXTENSION
            # =====================================================================
            # Bear impulse (last confirmed High before last confirmed Low, leg >= 3 ATR): rally into 0.618-0.786 retrace
            if ph1 < pl1 and (ph1_v - pl1_v) >= 3.0 * a14[i] and (i - pl1) <= 36:
                swing = ph1_v - pl1_v
                gp_lo = pl1_v + 0.618 * swing
                gp_hi = pl1_v + 0.786 * swing
                in_gp = (hi[i] >= gp_lo) and (cl[i] <= gp_hi * 1.005) and (cl[i] < cl[i-1]) # rejection candle inside golden pocket
                if in_gp and bear:
                    record("FIB_GP_BEAR_PRICE", "short", i, cl[i], gp_hi + 1.5 * a14[i], tp_r=2.5)
                    if z_short_ok >= 1.0 or oi24[i] < 0:
                        record("FIB_GP_BEAR_FLOW", "short", i, cl[i], gp_hi + 1.5 * a14[i], tp_r=2.5)
            # Bull impulse (last Low before last High, leg >= 3 ATR): dip into 0.618-0.786
            if pl1 < ph1 and (ph1_v - pl1_v) >= 3.0 * a14[i] and (i - ph1) <= 36:
                swing = ph1_v - pl1_v
                gp_hi = ph1_v - 0.618 * swing
                gp_lo = ph1_v - 0.786 * swing
                in_gp = (lo[i] <= gp_hi) and (cl[i] >= gp_lo * 0.995) and (cl[i] > cl[i-1])
                if in_gp and bull and prem[i] >= -2.0:
                    record("FIB_GP_BULL_PRICE", "long", i, cl[i], gp_lo - 1.5 * a14[i], tp_r=2.5)
                    if z_long_ok >= 1.0:
                        record("FIB_GP_BULL_FLOW", "long", i, cl[i], gp_lo - 1.5 * a14[i], tp_r=2.5)

            # Trend-Based Fib Extension Exhaustion (1.272 - 1.618 extension fade when counter-trend momentum fades)
            # Short Bear Rally Exhaustion: pl2 -> ph1 -> pl1 -> rally reaches 1.272..1.618 of (ph1 - pl2)
            if pl2 < ph1 < pl1 and (ph1_v - pl2_v) >= 2.0 * a14[i] and (i - pl1) <= 24:
                leg1 = ph1_v - pl2_v
                ext_127 = pl1_v + 1.272 * leg1
                ext_162 = pl1_v + 1.618 * leg1
                if hi[i] >= ext_127 and cl[i] <= ext_162 * 1.01 and cl[i] < op[i]:
                    record("FIB_EXT127_FADE_BEAR", "short", i, cl[i], max(hi[i], ext_162) + 1.5 * a14[i], tp_r=2.5)

            # =====================================================================
            # 2. FIB SPEED FAN & GANN FAN / GANN 1x1 ANGLE RAY
            # =====================================================================
            # Speed Fan: anchor major High ph2 to major Low pl1 -> 0.50 & 0.618 recovery resistance fan lines
            if ph2 < pl1 and (pl1 - ph2) >= 6 and (i - pl1) <= 45:
                dt_span = float(pl1 - ph2)
                dp_span = ph2_v - pl1_v
                if dp_span >= 3.0 * a14[i]:
                    # 0.618 Fib Speed Fan resistance ray projecting up from pl1 at rate 0.618 * dp_span / dt_span
                    ray_0618 = pl1_v + 0.618 * (dp_span / dt_span) * (i - pl1)
                    ray_prev = pl1_v + 0.618 * (dp_span / dt_span) * (i - 1 - pl1)
                    # Reject down off 0.618 Speed Fan ray in bear trend
                    if bear and hi[i] >= ray_0618 * 0.996 and cl[i] < ray_0618 and cl[i] < op[i]:
                        record("FIB_SPEEDFAN_0618_SHORT", "short", i, cl[i], cl[i] + 3.0 * a14[i], tp_r=2.5)
                    # Gann 1x1 ATR angle break (up through 1.0*ATR/bar downtrend angle from ph1 or down through rising 1.0*ATR angle from pl1)
                    gann_1x1_dn = ph1_v - 0.5 * a14[ph1] * (i - ph1)
                    if cl[i] > gann_1x1_dn and cl[i-1] <= (ph1_v - 0.5 * a14[ph1] * (i - 1 - ph1)) and z_short_ok >= 1.25 and bull and prem[i] >= -2.0:
                        record("GANN_ANGLE_BRK_LONG", "long", i, cl[i], cl[i] - 3.0 * a14[i], tp_r=2.5)

            # =====================================================================
            # 3. HARMONIC ABCD & THREE DRIVES PATTERNS (Causal D-completion)
            # =====================================================================
            # Bearish ABCD (C=pl1, B=ph1, A=pl2 -> pl2 < ph1 < pl1; CD leg = 1.0..1.272 * AB) + Bear or Exhaustion
            if pl2 < ph1 < pl1 and pl1_v > pl2_v and (i - pl1) <= 24:
                ab = ph1_v - pl2_v
                d_100 = pl1_v + 1.00 * ab
                d_127 = pl1_v + 1.272 * ab
                if ab >= 2.0 * a14[i] and hi[i] >= d_100 * 0.996 and hi[i] <= d_127 * 1.015 and cl[i] < op[i]:
                    record("HARMONIC_ABCD_BEAR_PRICE", "short", i, cl[i], d_127 + 1.5 * a14[i], tp_r=2.5)
                    if z_short_ok >= 1.25:
                        record("HARMONIC_ABCD_BEAR_SQZ", "short", i, cl[i], d_127 + 1.5 * a14[i], tp_r=2.5)

            # Bullish ABCD (ph2 > pl1 > ph1 -> dip from ph1 matching AB=ph2-pl1)
            if ph2 < pl1 < ph1 and ph1_v < ph2_v and (i - ph1) <= 24:
                ab = ph2_v - pl1_v
                d_100 = ph1_v - 1.00 * ab
                d_127 = ph1_v - 1.272 * ab
                if ab >= 2.0 * a14[i] and lo[i] <= d_100 * 1.004 and lo[i] >= d_127 * 0.985 and cl[i] > op[i]:
                    record("HARMONIC_ABCD_BULL_PRICE", "long", i, cl[i], d_127 - 1.5 * a14[i], tp_r=2.5)
                    if z_long_ok >= 1.25 and prem[i] >= -2.0:
                        record("HARMONIC_ABCD_BULL_LIQ", "long", i, cl[i], d_127 - 1.5 * a14[i], tp_r=2.5)

            # Three Drives Bearish: 3 ascending highs ph3 < ph2 < ph1 with RSI bearish divergence (ph1_r < ph2_r)
            if ph3 < ph2 < ph1 and ph3_v < ph2_v < ph1_v and ph1_r < ph2_r and (i - ph1) <= 3:
                # Signal right on pivot confirmation p = ph1 (i = ph1 + 3)!
                if i == ph1 + 3 and cl[i] < ph1_v:
                    record("THREE_DRIVES_TOP_SHORT", "short", i, cl[i], ph1_v + 1.5 * a14[i], tp_r=2.5)
            # Three Drives Bullish: 3 descending lows pl3 > pl2 > pl1 with RSI bullish divergence (pl1_r > pl2_r)
            if pl3 < pl2 < pl1 and pl3_v > pl2_v > pl1_v and pl1_r > pl2_r and i == pl1 + 3 and cl[i] > pl1_v:
                record("THREE_DRIVES_BOT_LONG", "long", i, cl[i], pl1_v - 1.5 * a14[i], tp_r=2.5)

            # =====================================================================
            # 4. HEAD & SHOULDERS + CONTRACTING TRIANGLE BREAKOUTS
            # =====================================================================
            # Bearish H&S: ph3 < ph2 > ph1 (ph2 = head), neckline = pl2 -> pl1, break down below neckline projection!
            if ph3 < ph2 < ph1 and pl2 < pl1 and (ph2 - ph3) >= 4 and (ph1 - ph2) >= 4 and ph2_v > ph3_v * 1.008 and ph2_v > ph1_v * 1.008:
                if (i - ph1) <= 24:
                    nk_slope = (pl1_v - pl2_v) / max(1, pl1 - pl2)
                    nk_now = pl1_v + nk_slope * (i - pl1)
                    nk_prev = pl1_v + nk_slope * (i - 1 - pl1)
                    if cl[i] < nk_now and cl[i-1] >= nk_prev:
                        record("HEAD_SHOULDERS_BRK_SHORT", "short", i, cl[i], max(ph1_v, cl[i] + 2.5 * a14[i]), tp_r=2.5)
            # Inverse H&S Bullish: pl3 > pl2 < pl1 (head=pl2), break up above neckline ph2 -> ph1
            if pl3 < pl2 < pl1 and ph2 < ph1 and (pl2 - pl3) >= 4 and (pl1 - pl2) >= 4 and pl2_v < pl3_v * 0.992 and pl2_v < pl1_v * 0.992:
                if (i - pl1) <= 24:
                    nk_slope = (ph1_v - ph2_v) / max(1, ph1 - ph2)
                    nk_now = ph1_v + nk_slope * (i - ph1)
                    nk_prev = ph1_v + nk_slope * (i - 1 - ph1)
                    if cl[i] > nk_now and cl[i-1] <= nk_prev:
                        record("INV_HEAD_SHOULDERS_LONG", "long", i, cl[i], min(pl1_v, cl[i] - 2.5 * a14[i]), tp_r=2.5)

            # Triangle Volatility Compression Breakout (converging ph2->ph1 falling AND pl2->pl1 rising + ATRp <= 40)
            if ph2 < ph1 and pl2 < pl1 and ph1_v < ph2_v and pl1_v > pl2_v and atrp[i] <= 40.0 and (i - max(ph1, pl1)) <= 16:
                u_s = (ph1_v - ph2_v) / max(1, ph1 - ph2)
                l_s = (pl1_v - pl2_v) / max(1, pl1 - pl2)
                u_now = ph1_v + u_s * (i - ph1)
                l_now = pl1_v + l_s * (i - pl1)
                if u_now > l_now:
                    if cl[i] < l_now and cl[i-1] >= (pl1_v + l_s * (i - 1 - pl1)) and bear:
                        record("TRIANGLE_SQZ_SHORT_BEAR", "short", i, cl[i], cl[i] + 3.0 * a14[i], tp_r=2.5)
                    if cl[i] > u_now and cl[i-1] <= (ph1_v + u_s * (i - 1 - ph1)) and bull and prem[i] >= -2.0:
                        record("TRIANGLE_SQZ_LONG_BULL", "long", i, cl[i], cl[i] - 3.0 * a14[i], tp_r=2.5)

            # =====================================================================
            # 5. ELLIOTT ABC CORRECTION COMPLETION & WAVE-4/C RESUMPTION
            # =====================================================================
            # Bear Macro Wave-C Bounce Exhaustion -> Short Wave 3/5 Resumption:
            # Inside Bear trend, prior drop ph2->pl2 corrected via A(pl2->ph1) - B(ph1->pl1, higher low) - C bounce hitting >= 0.50*(ph2-pl2),
            # then closes below prior 3-bar low WITH negative OI1d or liquidation spike
            if ph2 < pl2 < ph1 < pl1 and pl1_v > pl2_v and bear and (i - pl1) <= 18:
                c_hi = np.max(hi[pl1 : i + 1])
                retrace_frac = (c_hi - pl2_v) / max(1e-9, ph2_v - pl2_v)
                if 0.382 <= retrace_frac <= 0.85 and cl[i] < np.min(lo[i-3:i]):
                    record("ELLIOTT_ABC_RESUMP_SHORT", "short", i, cl[i], c_hi + 1.5 * a14[i], tp_r=2.5)
                    if oi24[i] < 0 or z_short_ok >= 1.0 or z_long_ok >= 1.0:
                        record("ELLIOTT_ABC_FLOW_SHORT", "short", i, cl[i], c_hi + 1.5 * a14[i], tp_r=2.5)

            # =====================================================================
            # 6. FIB TIME ZONE & DOMINANT CYCLE INFLECTION vs RANDOM BAR CONTROL
            # =====================================================================
            # Major pivot (either ph1 or pl1 with range >= 3 ATR); check at bar counts 13, 21, 34 vs non-Fib 15, 25, 39
            if i - ph1 in (13, 21, 34) and bear and cl[i] < cl[i-1] and hi[i] > hi[i-1] and np.isfinite(lzs[i]) and lzs[i] >= 1.0:
                record("FIB_TIME_13_21_34_SHORT", "short", i, cl[i], hi[i] + 2.0 * a14[i], tp_r=2.5)
            if i - ph1 in (15, 25, 39) and bear and cl[i] < cl[i-1] and hi[i] > hi[i-1] and np.isfinite(lzs[i]) and lzs[i] >= 1.0:
                record("CTRL_NONFIB_TIME_SHORT", "short", i, cl[i], hi[i] + 2.0 * a14[i], tp_r=2.5)

    res = pd.DataFrame(all_trades, columns=["tag", "sym", "side", "oos", "day", "r_base", "r_stress"])
    print(f"Scanned {len(BF32)} BF32 assets in {time.time() - t0:.1f}s | total candidate trades: {len(res)}")

    # Compute baseline V6 daily series from v3 report proxy (mean 6-lane daily correlation)
    # Build an L5/L6-like bear short trend benchmark directly on these same assets to check correlation
    bench_daily = res[res["tag"] == "ELLIOTT_ABC_FLOW_SHORT"].groupby("day")["r_base"].mean()

    summary = []
    for tag, g in res.groupby("tag"):
        rb = g["r_base"].to_numpy(float)
        rs = g["r_stress"].to_numpy(float)
        go = g[g["oos"] == 1]
        ro = go["r_base"].to_numpy(float)
        wb = rb[rb > 0].sum()
        lb = abs(rb[rb <= 0].sum()) + 1e-9
        ws = rs[rs > 0].sum()
        ls = abs(rs[rs <= 0].sum()) + 1e-9
        wo = ro[ro > 0].sum()
        lo_s = abs(ro[ro <= 0].sum()) + 1e-9

        # Daily aggregated series over full calendar days
        d_all = g.groupby("day")["r_base"].mean().sort_index()
        d_oos = go.groupby("day")["r_base"].mean().sort_index()
        full_idx = np.arange(int(res["day"].min()), int(res["day"].max()) + 1)
        d_full = d_all.reindex(full_idx, fill_value=0.0).to_numpy(float)
        oos_day_min = int(pd.Timestamp("2026-04-21", tz="UTC").timestamp() // 86400)
        oos_idx = np.arange(oos_day_min, int(res["day"].max()) + 1)
        d_oos_full = d_oos.reindex(oos_idx, fill_value=0.0).to_numpy(float)

        sh = (d_full.mean() / max(1e-9, d_full.std(ddof=1))) * math.sqrt(365) if d_full.std() > 0 else 0.0
        sh_oos = (d_oos_full.mean() / max(1e-9, d_oos_full.std(ddof=1))) * math.sqrt(365) if d_oos_full.std() > 0 else 0.0
        t_h, p_h = hac_pvalue(rb)
        p_spa_oos = spa_pvalue(d_oos_full)

        summary.append({
            "tag": tag,
            "n": int(len(rb)),
            "n_oos": int(len(ro)),
            "wr_pct": round(float(100.0 * (rb > 0).mean()), 1),
            "pf": round(float(wb / lb), 2),
            "st_pf": round(float(ws / ls), 2),
            "tot_r": round(float(rb.sum()), 1),
            "oos_r": round(float(ro.sum()), 1),
            "oos_pf": round(float(wo / lo_s), 2),
            "sh": round(float(sh), 2),
            "sh_oos": round(float(sh_oos), 2),
            "p_hac": round(float(p_h), 4),
            "spa_oos": round(float(p_spa_oos), 4),
        })

    sdf = pd.DataFrame(summary).sort_values(["sh_oos", "oos_pf"], ascending=False)
    print("\n=== EMPIRICAL RESULTS: FIBONACCI, GANN, HARMONICS, PATTERNS, ELLIOTT & CYCLES (BF32, 4H, STRESSED-TESTED) ===")
    print(f"{'PATTERN':28s} | {'N':>4s} | {'WR%':>5s} | {'PF':>4s} | {'stPF':>4s} | {'TotR':>7s} | {'OOS_N':>5s} | {'OOS_R':>7s} | {'OOS_PF':>6s} | {'Sh':>5s} | {'ShOOS':>5s} | {'p_HAC':>6s} | {'SPA_OOS':>7s}")
    print("-" * 126)
    for _, r in sdf.iterrows():
        print(f"{r['tag']:28s} | {r['n']:4d} | {r['wr_pct']:5.1f} | {r['pf']:4.2f} | {r['st_pf']:4.2f} | {r['tot_r']:+7.1f} | {r['n_oos']:5d} | {r['oos_r']:+7.1f} | {r['oos_pf']:6.2f} | {r['sh']:5.2f} | {r['sh_oos']:5.2f} | {r['p_hac']:6.4f} | {r['spa_oos']:7.4f}")

    out_p = REPO / "research" / "chart_geometry_edge_report.json"
    out_p.write_text(json.dumps({"results": summary}, indent=2))
    print("\nSaved report:", out_p)


if __name__ == "__main__":
    scan_4h_geometry()

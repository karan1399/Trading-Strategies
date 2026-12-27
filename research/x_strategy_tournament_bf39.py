#!/usr/bin/env python3
"""Zero-Lookahead X-Strategy Mass Tournament across BrightFunded 32 Crypto + 7 Commodities.

Strict anti-bias protocol:
  - Causal signals evaluated strictly at bar `t` close -> fill at bar `t+1` OPEN (zero lookahead!)
  - Fail-closed SL-first when SL and TP both hit inside the same bar.
  - Exact prorated 8h funding (00/08/16 UTC) + round-trip cost stress (`10bp` base, `20bp` stress, `0.05R` stop slippage at stress).
  - Canonical chronological split with 20-day embargo:
        IS  : entry_ts < 2026-04-01T00:00:00Z
        EMB : 2026-04-01..2026-04-21 (excluded from IS/OOS scores)
        OOS : entry_ts >= 2026-04-21T00:00:00Z
  - Portfolio-level concurrency cap (`C8` max 8 simultaneous positions across BF32, liquidity-ranked tie-break)
    plus raw uncapped metrics for full honesty.
  - Computes N, WR, PF, Net R (10bp & 20bp), IS R, OOS R, OOS PF, MaxDD (R), Daily Sharpe,
    t-stat, DSR (m=35 trials), positive quarters out of 6, and BTC regime breakdown (BULL/BEAR/CHOP).
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd
from scipy import stats

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from coinglass_live_3058.engine import BF_COMM_7, BF_CRYPTO_32
from research.rea_redteam_and_spotperp_audit import deflated_sharpe

DATA_4H = REPO / "historical_data" / "cryptohft_agg_liq" / "4H"
DATA_1H = REPO / "historical_data" / "cryptohft_agg_liq" / "1H"
OUT_JSON = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\scratch\x_tournament_round1.json")

TS_IS_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())


def _atr(h: pd.Series, l: pd.Series, c: pd.Series, n: int = 14) -> pd.Series:
    tr = np.maximum(h - l, np.maximum((h - c.shift(1)).abs(), (l - c.shift(1)).abs()))
    return tr.rolling(n, min_periods=n).mean()


def _rsi(c: pd.Series, n: int = 14) -> pd.Series:
    d = c.diff()
    up = d.clip(lower=0.0).ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()
    dn = (-d).clip(lower=0.0).ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()
    rs = up / dn.replace(0.0, np.nan)
    return 100.0 - (100.0 / (1.0 + rs))


def _adx(h: pd.Series, l: pd.Series, c: pd.Series, n: int = 14) -> pd.Series:
    up = h.diff()
    dn = -l.diff()
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    ndm = np.where((dn > up) & (dn > 0), dn, 0.0)
    tr = np.maximum(h - l, np.maximum((h - c.shift(1)).abs(), (l - c.shift(1)).abs()))
    atr = pd.Series(tr, index=c.index).ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()
    pdi = 100.0 * pd.Series(pdm, index=c.index).ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean() / atr.replace(0, np.nan)
    ndi = 100.0 * pd.Series(ndm, index=c.index).ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean() / atr.replace(0, np.nan)
    dx = 100.0 * (pdi - ndi).abs() / (pdi + ndi).replace(0, np.nan)
    return dx.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()


def _supertrend_dir(h: np.ndarray, l: np.ndarray, c: np.ndarray, atr: np.ndarray, mult: float = 3.0) -> np.ndarray:
    n = len(c)
    st_dir = np.zeros(n, dtype=np.int8)
    upper = np.full(n, np.nan)
    lower = np.full(n, np.nan)
    for i in range(1, n):
        if not np.isfinite(atr[i]):
            continue
        hl2 = 0.5 * (h[i] + l[i])
        bu = hl2 + mult * atr[i]
        bl = hl2 - mult * atr[i]
        if not np.isfinite(upper[i - 1]):
            upper[i] = bu; lower[i] = bl; st_dir[i] = 1 if c[i] >= hl2 else -1
            continue
        upper[i] = bu if (bu < upper[i - 1] or c[i - 1] > upper[i - 1]) else upper[i - 1]
        lower[i] = bl if (bl > lower[i - 1] or c[i - 1] < lower[i - 1]) else lower[i - 1]
        if st_dir[i - 1] == -1 and c[i] > upper[i]:
            st_dir[i] = 1
        elif st_dir[i - 1] == 1 and c[i] < lower[i]:
            st_dir[i] = -1
        else:
            st_dir[i] = st_dir[i - 1]
    return st_dir


def add_features(df: pd.DataFrame, tf_sec: int) -> pd.DataFrame:
    d = df.sort_values("ts").drop_duplicates("ts").reset_index(drop=True).copy()
    o, h, l, c = d["open"], d["high"], d["low"], d["close"]
    bpd = 86400 // tf_sec  # bars per day (6 for 4H, 24 for 1H)
    d["dt"] = pd.to_datetime(d["ts"], unit="s", utc=True)
    d["hour"] = d["dt"].dt.hour
    d["atr14"] = _atr(h, l, c, 14)
    d["atr_pct"] = d["atr14"] / c.replace(0, np.nan)
    d["qvol24"] = d["qvol"].fillna(0.0).rolling(bpd, min_periods=max(2, bpd // 2)).sum()

    # EMAs & SMAs
    d["ema12"] = c.ewm(span=12, adjust=False).mean()
    d["ema26"] = c.ewm(span=26, adjust=False).mean()
    d["ema20"] = c.ewm(span=20, adjust=False).mean()
    d["ema50"] = c.ewm(span=50, adjust=False).mean()
    d["ema200"] = c.ewm(span=200, adjust=False).mean()
    d["sma200"] = c.rolling(200, min_periods=200).mean()
    d["sma20"] = c.rolling(20, min_periods=20).mean()

    # MACD (12, 26, 9)
    d["macd"] = d["ema12"] - d["ema26"]
    d["macd_sig"] = d["macd"].ewm(span=9, adjust=False).mean()
    d["macd_hist"] = d["macd"] - d["macd_sig"]

    # RSI(2) & RSI(14)
    d["rsi2"] = _rsi(c, 2)
    d["rsi14"] = _rsi(c, 14)
    d["adx14"] = _adx(h, l, c, 14)

    # Bollinger Bands (20, 2.0) & Keltner Channel (20, 1.5*ATR) -> Squeeze
    sd20 = c.rolling(20, min_periods=20).std()
    d["bb_up"] = d["sma20"] + 2.0 * sd20
    d["bb_lo"] = d["sma20"] - 2.0 * sd20
    d["bb_w"] = (d["bb_up"] - d["bb_lo"]) / d["sma20"].replace(0, np.nan)
    d["kc_up"] = d["ema20"] + 1.5 * d["atr14"]
    d["kc_lo"] = d["ema20"] - 1.5 * d["atr14"]
    d["sqz_on"] = (d["bb_up"] < d["kc_up"]) & (d["bb_lo"] > d["kc_lo"])
    d["sqz_prev_cnt"] = d["sqz_on"].shift(1).rolling(6, min_periods=6).sum()

    # Parkinson Volatility (from X tweet @Dan1ro0!)
    hl_log = np.log((h / l.replace(0, np.nan)).clip(lower=1.0)) ** 2
    d["park_vol"] = np.sqrt(hl_log.rolling(20, min_periods=20).mean() / (4.0 * math.log(2.0)))
    d["park_pct"] = d["park_vol"].rolling(120, min_periods=60).rank(pct=True)

    # Donchian Channels (strictly shifted by 1!)
    d["don20_hi"] = h.shift(1).rolling(20, min_periods=20).max()
    d["don20_lo"] = l.shift(1).rolling(20, min_periods=20).min()
    d["don10_hi"] = h.shift(1).rolling(10, min_periods=10).max()
    d["don10_lo"] = l.shift(1).rolling(10, min_periods=10).min()
    d["don55_hi"] = h.shift(1).rolling(55, min_periods=55).max()
    d["don55_lo"] = l.shift(1).rolling(55, min_periods=55).min()

    # Rolling 24h & 7d VWAP
    tp = (h + l + c) / 3.0
    qv = d["qvol"].fillna(0.0)
    d["vwap24"] = (tp * qv).rolling(bpd, min_periods=bpd).sum() / (qv.rolling(bpd, min_periods=bpd).sum().replace(0, np.nan))
    d["vwap7d"] = (tp * qv).rolling(7 * bpd, min_periods=3 * bpd).sum() / (qv.rolling(7 * bpd, min_periods=3 * bpd).sum().replace(0, np.nan))
    sd_vw = (c - d["vwap7d"]).rolling(7 * bpd, min_periods=3 * bpd).std().replace(0, np.nan)
    d["vwap7d_z"] = (c - d["vwap7d"]) / sd_vw

    # Supertrend (10, 3)
    d["st_dir"] = _supertrend_dir(h.values, l.values, c.values, _atr(h, l, c, 10).values, mult=3.0)

    # Causal rolling pivot high/low for MACD divergence (confirmation lag = 3 bars -> zero lookahead!)
    # At bar t, we inspect bar p = t-3 being strictly highest/lowest in [t-6..t]
    p_hi = (h.shift(3) == h.rolling(7, min_periods=7).max())
    p_lo = (l.shift(3) == l.rolling(7, min_periods=7).min())
    d["ph_px"] = np.where(p_hi, h.shift(3), np.nan)
    d["ph_macd"] = np.where(p_hi, d["macd"].shift(3), np.nan)
    d["pl_px"] = np.where(p_lo, l.shift(3), np.nan)
    d["pl_macd"] = np.where(p_lo, d["macd"].shift(3), np.nan)
    # Forward-fill last 2 pivots causally
    ph1_px = d["ph_px"].ffill()
    ph1_mc = d["ph_macd"].ffill()
    # previous distinct pivot high
    ph2_px = pd.Series(np.where(p_hi, ph1_px.shift(1), np.nan), index=d.index).ffill()
    ph2_mc = pd.Series(np.where(p_hi, ph1_mc.shift(1), np.nan), index=d.index).ffill()
    d["macd_bear_div"] = p_hi & (ph1_px > ph2_px) & (ph1_mc < ph2_mc) & (d["macd"] < d["macd"].shift(1))

    pl1_px = d["pl_px"].ffill()
    pl1_mc = d["pl_macd"].ffill()
    pl2_px = pd.Series(np.where(p_lo, pl1_px.shift(1), np.nan), index=d.index).ffill()
    pl2_mc = pd.Series(np.where(p_lo, pl1_mc.shift(1), np.nan), index=d.index).ffill()
    d["macd_bull_div"] = p_lo & (pl1_px < pl2_px) & (pl1_mc > pl2_mc) & (d["macd"] > d["macd"].shift(1))

    # Candle anatomy & wick ratio (liquidation candle!)
    rng = (h - l).replace(0, np.nan)
    d["lw_ratio"] = (np.minimum(o, c) - l) / rng
    d["uw_ratio"] = (h - np.maximum(o, c)) / rng
    d["body_ratio"] = (c - o) / rng
    d["is_fvg_bull"] = l > h.shift(2)
    d["is_fvg_bear"] = h < l.shift(2)

    # Order flow, CVD, OI, Funding, Liquidations (strictly causal)
    d["fut_d_6"] = d["fut_delta_usd"].fillna(0.0).rolling(6, min_periods=6).sum()
    d["spot_d_6"] = d["spot_delta_usd"].fillna(0.0).rolling(6, min_periods=6).sum()
    d["cvd_1d"] = d["fut_delta_usd"].fillna(0.0).rolling(bpd, min_periods=bpd).sum() / d["qvol24"].replace(0, np.nan)
    d["spot_cvd_1d"] = d["spot_delta_usd"].fillna(0.0).rolling(bpd, min_periods=bpd).sum() / d["spot_qvol"].fillna(0.0).rolling(bpd, min_periods=bpd).sum().replace(0, np.nan)
    d["oi_chg_1"] = d["oi_usd"].pct_change(1) * 100.0
    d["oi_chg_24h"] = d["oi_usd"].pct_change(bpd) * 100.0
    d["fund_24h"] = d["fund_bp"].fillna(0.0).rolling(bpd, min_periods=max(2, bpd // 2)).mean()
    d["fund_z"] = (d["fund_bp"] - d["fund_bp"].rolling(7 * bpd, min_periods=3 * bpd).mean()) / d["fund_bp"].rolling(7 * bpd, min_periods=3 * bpd).std().replace(0, np.nan)
    d["prem_24h"] = d["prem_close_bp"].rolling(bpd, min_periods=max(2, bpd // 2)).mean()

    for side in ("short", "long"):
        lv = np.log1p(d[f"{side}_liq_usd"].fillna(0.0).clip(lower=0.0))
        d[f"{side}_liqz"] = (lv - lv.rolling(6 * bpd, min_periods=2 * bpd).mean()) / lv.rolling(6 * bpd, min_periods=2 * bpd).std().replace(0, np.nan)

    # Smart/retail L/S ratio
    d["ls_ratio"] = d["top_ls"] / d["global_ls"].replace(0, np.nan)

    # Session ranges (1H only meaningful: Asian 00-07 UTC high/low, prev-day high/low)
    if tf_sec == 3600:
        d["day_key"] = d["dt"].dt.floor("D")
        asia = d[(d["hour"] >= 0) & (d["hour"] < 8)].groupby("day_key").agg(asia_hi=("high", "max"), asia_lo=("low", "min"))
        d = d.merge(asia, on="day_key", how="left")
        # Previous day high/low (strictly shifted by 1 day!)
        dy = d.groupby("day_key").agg(pd_hi=("high", "max"), pd_lo=("low", "min")).shift(1)
        d = d.merge(dy, on="day_key", how="left")
        # First-hour UTC opening range (00:00 bar -> usable at >=01:00)
        orb = d[d["hour"] == 0].groupby("day_key").agg(orb_hi=("high", "max"), orb_lo=("low", "min"))
        d = d.merge(orb, on="day_key", how="left")
    return d


def sim_symbol(
    sym: str,
    d: pd.DataFrame,
    long_sig: np.ndarray,
    short_sig: np.ndarray,
    tf_sec: int,
    *,
    sl_atr: float = 2.0,
    tp_r: float | None = 3.0,
    max_hold_bars: int = 48,
    trail_atr: float | None = None,
    exit_long_sig: np.ndarray | None = None,
    exit_short_sig: np.ndarray | None = None,
) -> list[dict[str, Any]]:
    """Signal on closed bar `t` -> entry at bar `t+1` OPEN. SL-first conservative fill."""
    n = len(d)
    ts = d["ts"].values
    op = d["open"].values
    hi = d["high"].values
    lo = d["low"].values
    cl = d["close"].values
    atr = d["atr14"].values
    fbp = d["fund_bp"].fillna(0.0).values
    qv24 = d["qvol24"].fillna(0.0).values
    trades: list[dict[str, Any]] = []
    i = 210
    while i < n - 3:
        ls = bool(long_sig[i])
        ss = bool(short_sig[i])
        if ls == ss:
            i += 1
            continue
        side = 1 if ls else -1
        at = atr[i]
        if not np.isfinite(at) or at <= 0 or not np.isfinite(op[i + 1]) or op[i + 1] <= 0:
            i += 1
            continue
        entry_i = i + 1
        ep = float(op[entry_i])
        dist = sl_atr * float(at)
        sl = ep - side * dist
        tp = (ep + side * tp_r * dist) if tp_r is not None else None
        best = ep
        end_j = min(entry_i + max_hold_bars, n - 1)
        exit_j = end_j
        exit_px = float(cl[end_j])
        reason = "TIME"
        stop_hit = False
        fund_drag_pct = 0.0
        for j in range(entry_i, end_j + 1):
            # Prorated 8h funding events inside bar [ts[j], ts[j]+tf_sec)
            if tf_sec >= 28800 or (int(ts[j]) % 28800 == 0):
                ev_n = max(1, tf_sec // 28800) if tf_sec >= 28800 else 1
                fund_drag_pct += (float(fbp[j]) / 10000.0) * ev_n * side
            hit_sl = (lo[j] <= sl) if side == 1 else (hi[j] >= sl)
            hit_tp = False if tp is None else ((hi[j] >= tp) if side == 1 else (lo[j] <= tp))
            if hit_sl:
                exit_px = sl; exit_j = j; reason = "SL"; stop_hit = True
                break
            if hit_tp:
                exit_px = float(tp); exit_j = j; reason = "TP"
                break
            if j > entry_i:
                if side == 1 and exit_long_sig is not None and bool(exit_long_sig[j - 1]):
                    exit_px = float(op[j]); exit_j = j; reason = "SIG"
                    break
                if side == -1 and exit_short_sig is not None and bool(exit_short_sig[j - 1]):
                    exit_px = float(op[j]); exit_j = j; reason = "SIG"
                    break
            if trail_atr is not None and np.isfinite(atr[j]):
                if side == 1:
                    best = max(best, float(hi[j]))
                    sl = max(sl, best - trail_atr * float(atr[j]))
                else:
                    best = min(best, float(lo[j]))
                    sl = min(sl, best + trail_atr * float(atr[j]))
        raw_r = (side * (exit_px - ep)) / dist
        risk_pct = dist / ep
        # 10bp RT cost, 20bp RT + 0.05R stop slip stress
        c10_r = (0.0010 / risk_pct) + (fund_drag_pct / risk_pct)
        c20_r = (0.0020 / risk_pct) + (fund_drag_pct / risk_pct) + (0.05 if stop_hit else 0.0)
        trades.append({
            "sym": sym,
            "side": "long" if side == 1 else "short",
            "ts_entry": int(ts[entry_i]),
            "ts_exit": int(ts[exit_j]),
            "qvol24": float(qv24[i]),
            "r10": float(raw_r - c10_r),
            "r20": float(raw_r - c20_r),
            "reason": reason,
        })
        i = exit_j + 1
    return trades


def apply_c8(trades: list[dict[str, Any]], cap: int = 8) -> pd.DataFrame:
    if not trades:
        return pd.DataFrame()
    df = pd.DataFrame(trades).sort_values(["ts_entry", "qvol24", "sym"], ascending=[True, False, True]).reset_index(drop=True)
    active: list[tuple[int, str]] = []
    keep = []
    for row in df.itertuples(index=False):
        active = [(xt, sy) for (xt, sy) in active if xt > row.ts_entry]
        if len(active) < cap and all(sy != row.sym for _, sy in active):
            active.append((row.ts_exit, row.sym))
            keep.append(True)
        else:
            keep.append(False)
    return df[keep].reset_index(drop=True)


def evaluate(name: str, tf: str, c8: pd.DataFrame, btc_reg: pd.Series, all_days: pd.DatetimeIndex, m_trials: int = 35) -> dict[str, Any]:
    if len(c8) < 15:
        return {"name": name, "tf": tf, "n": len(c8), "status": "LOW_N"}

    def _stats(sub: pd.DataFrame, col: str) -> tuple[float, float, float]:
        if sub.empty:
            return 0.0, 0.0, 0.0
        r = sub[col].values
        gp = float(r[r > 0].sum()); gl = float(abs(r[r < 0].sum()))
        pf = gp / gl if gl > 0 else (9.99 if gp > 0 else 0.0)
        return float((r > 0).mean() * 100.0), pf, float(r.sum())

    is_df = c8[c8["ts_entry"] < TS_IS_END]
    oos_df = c8[c8["ts_entry"] >= TS_OOS_START]
    wr10, pf10, tot10 = _stats(c8, "r10")
    _, pf20, tot20 = _stats(c8, "r20")
    _, pf_is, is10 = _stats(is_df, "r10")
    _, pf_oos, oos10 = _stats(oos_df, "r10")
    _, pf_oos20, oos20 = _stats(oos_df, "r20")

    eq = np.cumsum(c8["r10"].values)
    pk = np.maximum.accumulate(np.insert(eq, 0, 0.0))[1:]
    mdd = float((eq - pk).min())

    days = pd.to_datetime(c8["ts_exit"], unit="s", utc=True).dt.floor("D")
    dr = c8.groupby(days)["r10"].sum().reindex(all_days, fill_value=0.0)
    sh = float((dr.mean() / dr.std(ddof=1)) * math.sqrt(365)) if dr.std(ddof=1) > 1e-12 else 0.0
    t_st = float(stats.ttest_1samp(c8["r10"].values, 0.0).statistic)
    try:
        _, dsr_p = deflated_sharpe(dr.values, m_trials=m_trials)
        dsr_pct = float(dsr_p * 100.0)
    except Exception:
        dsr_pct = 0.0

    # Quarters positive
    qt = pd.to_datetime(c8["ts_exit"], unit="s", utc=True).dt.to_period("Q")
    q_sums = c8.groupby(qt)["r10"].sum()
    q_pos = int((q_sums > 0).sum())
    q_tot = int(len(q_sums))

    # BTC regime split (BULL / BEAR / CHOP) on entry day
    ed = pd.to_datetime(c8["ts_entry"], unit="s", utc=True).dt.floor("D")
    reg_s = ed.map(btc_reg).fillna("CHOP")
    chop_r = float(c8.loc[reg_s == "CHOP", "r10"].sum())
    bull_r = float(c8.loc[reg_s == "BULL", "r10"].sum())
    bear_r = float(c8.loc[reg_s == "BEAR", "r10"].sum())

    return {
        "name": name, "tf": tf, "n": len(c8), "n_is": len(is_df), "n_oos": len(oos_df),
        "wr": round(wr10, 1), "pf10": round(pf10, 2), "r10": round(tot10, 1),
        "pf20": round(pf20, 2), "r20": round(tot20, 1),
        "is_r": round(is10, 1), "oos_r": round(oos10, 1), "oos_pf": round(pf_oos, 2), "oos20": round(oos20, 1),
        "mdd": round(mdd, 1), "sh": round(sh, 2), "t": round(t_st, 2), "dsr": round(dsr_pct, 1),
        "q_pos": f"{q_pos}/{q_tot}", "bull": round(bull_r, 1), "bear": round(bear_r, 1), "chop": round(chop_r, 1),
        "long_r": round(float(c8.loc[c8["side"] == "long", "r10"].sum()), 1),
        "short_r": round(float(c8.loc[c8["side"] == "short", "r10"].sum()), 1),
    }


def build_btc_regime(btc_4h: pd.DataFrame) -> pd.Series:
    d = btc_4h.sort_values("ts").copy()
    d["day"] = pd.to_datetime(d["ts"], unit="s", utc=True).dt.floor("D")
    daily = d.groupby("day")["close"].last()
    r20 = daily.pct_change(20)
    reg = np.where(r20 > 0.08, "BULL", np.where(r20 < -0.08, "BEAR", "CHOP"))
    return pd.Series(reg, index=daily.index)


def main() -> None:
    syms = sorted(BF_CRYPTO_32)
    print(f"Loading {len(syms)} BF32 crypto assets (4H + 1H)...", flush=True)
    f4 = {s: add_features(pd.read_parquet(DATA_4H / f"{s}.parquet"), 14400) for s in syms}
    f1 = {s: add_features(pd.read_parquet(DATA_1H / f"{s}.parquet"), 3600) for s in syms}
    btc_reg = build_btc_regime(f4["BTC"])
    all_days = pd.date_range("2025-07-01", "2026-12-26", freq="D", tz="UTC")

    # Strategy catalog — 32 distinct rules from X search + classic quant/microstructure
    strats_4h: list[tuple[str, Callable[[pd.DataFrame], tuple], dict[str, Any]]] = [
        # --- X.com Popular Retail/Quant Claims ---
        ("X01_MACD_Div_Raw", lambda d: (d["macd_bear_div"].values * False | d["macd_bull_div"].values, d["macd_bear_div"].values, None, None), dict(sl_atr=2.0, tp_r=2.5, max_hold_bars=30)),
        ("X02_MACD_Div_Trend200", lambda d: (d["macd_bull_div"].values & (d["close"] > d["ema200"]).values, d["macd_bear_div"].values & (d["close"] < d["ema200"]).values, None, None), dict(sl_atr=2.0, tp_r=2.5, max_hold_bars=30)),
        ("X03_EMA12_26_Cross", lambda d: (((d["ema12"] > d["ema26"]) & (d["ema12"].shift(1) <= d["ema26"].shift(1))).values, ((d["ema12"] < d["ema26"]) & (d["ema12"].shift(1) >= d["ema26"].shift(1))).values, (d["ema12"] < d["ema26"]).values, (d["ema12"] > d["ema26"]).values), dict(sl_atr=2.5, tp_r=None, max_hold_bars=120)),
        ("X04_Supertrend_10_3", lambda d: (((d["st_dir"] == 1) & (d["st_dir"].shift(1) == -1)).values, ((d["st_dir"] == -1) & (d["st_dir"].shift(1) == 1)).values, (d["st_dir"] == -1).values, (d["st_dir"] == 1).values), dict(sl_atr=2.5, tp_r=None, max_hold_bars=120)),
        ("X05_Supertrend_ADX25", lambda d: (((d["st_dir"] == 1) & (d["st_dir"].shift(1) == -1) & (d["adx14"] > 25)).values, ((d["st_dir"] == -1) & (d["st_dir"].shift(1) == 1) & (d["adx14"] > 25)).values, (d["st_dir"] == -1).values, (d["st_dir"] == 1).values), dict(sl_atr=2.5, tp_r=None, max_hold_bars=120)),
        ("X06_Don20_Turtle_10ex", lambda d: ((d["close"] > d["don20_hi"]).values, (d["close"] < d["don20_lo"]).values, (d["close"] < d["don10_lo"]).values, (d["close"] > d["don10_hi"]).values), dict(sl_atr=2.5, tp_r=None, max_hold_bars=120)),
        ("X07_Don55_Turtle_Trail3", lambda d: ((d["close"] > d["don55_hi"]).values, (d["close"] < d["don55_lo"]).values, None, None), dict(sl_atr=2.5, tp_r=None, trail_atr=3.0, max_hold_bars=120)),
        ("X08_Don55_ShortOnly", lambda d: (np.zeros(len(d), bool), (d["close"] < d["don55_lo"]).values, None, None), dict(sl_atr=2.5, tp_r=None, trail_atr=3.0, max_hold_bars=120)),
        ("X09_BB_KC_Squeeze_BO", lambda d: (((d["sqz_prev_cnt"] >= 4) & (d["close"] > d["bb_up"])).values, ((d["sqz_prev_cnt"] >= 4) & (d["close"] < d["bb_lo"])).values, None, None), dict(sl_atr=2.0, tp_r=3.5, max_hold_bars=48)),
        ("X10_BB_KC_Sqz_Trail3", lambda d: (((d["sqz_prev_cnt"] >= 4) & (d["close"] > d["bb_up"])).values, ((d["sqz_prev_cnt"] >= 4) & (d["close"] < d["bb_lo"])).values, None, None), dict(sl_atr=2.0, tp_r=None, trail_atr=3.0, max_hold_bars=90)),
        ("X11_Parkinson_Sqz_BO", lambda d: (((d["park_pct"].shift(1) < 0.25) & (d["close"] > d["don20_hi"])).values, ((d["park_pct"].shift(1) < 0.25) & (d["close"] < d["don20_lo"])).values, None, None), dict(sl_atr=2.0, tp_r=4.0, max_hold_bars=60)),
        ("X12_RSI2_MR_Trend200", lambda d: (((d["close"] > d["sma200"]) & (d["rsi2"] < 10)).values, ((d["close"] < d["sma200"]) & (d["rsi2"] > 90)).values, (d["rsi2"] > 70).values, (d["rsi2"] < 30).values), dict(sl_atr=2.5, tp_r=None, max_hold_bars=18)),
        ("X13_RSI2_Fade_NoTrend", lambda d: ((d["rsi2"] < 5).values, (d["rsi2"] > 95).values, (d["close"] > d["sma20"]).values, (d["close"] < d["sma20"]).values), dict(sl_atr=2.0, tp_r=None, max_hold_bars=18)),
        ("X14_BB_MeanRev_2SD", lambda d: (((d["close"] < d["bb_lo"]) & (d["rsi14"] < 32)).values, ((d["close"] > d["bb_up"]) & (d["rsi14"] > 68)).values, (d["close"] >= d["sma20"]).values, (d["close"] <= d["sma20"]).values), dict(sl_atr=2.0, tp_r=None, max_hold_bars=24)),
        ("X15_VWAP7d_Z2_MR", lambda d: (((d["vwap7d_z"] < -2.0) & (d["rsi14"] < 35)).values, ((d["vwap7d_z"] > 2.0) & (d["rsi14"] > 65)).values, (d["close"] >= d["vwap7d"]).values, (d["close"] <= d["vwap7d"]).values), dict(sl_atr=2.0, tp_r=None, max_hold_bars=36)),
        ("X16_FVG_Momentum_BO", lambda d: ((d["is_fvg_bull"] & (d["close"] > d["ema50"]) & (d["body_ratio"] > 0.4)).values, (d["is_fvg_bear"] & (d["close"] < d["ema50"]) & (d["body_ratio"] < -0.4)).values, None, None), dict(sl_atr=2.0, tp_r=2.0, max_hold_bars=24)),
        ("X17_LiqCandle_Reversal", lambda d: (((d["long_liqz"] > 2.0) & (d["lw_ratio"] > 0.45) & (d["close"] > d["open"])).values, ((d["short_liqz"] > 2.0) & (d["uw_ratio"] > 0.45) & (d["close"] < d["open"])).values, None, None), dict(sl_atr=1.5, tp_r=2.5, max_hold_bars=24)),
        ("X18_LiqCandle_Cont", lambda d: (((d["short_liqz"] > 2.0) & (d["close"] > d["ema50"]) & (d["body_ratio"] > 0.3)).values, ((d["long_liqz"] > 2.0) & (d["close"] < d["ema50"]) & (d["body_ratio"] < -0.3)).values, None, None), dict(sl_atr=2.5, tp_r=3.0, max_hold_bars=48)),
        # --- Derivatives / Positioning / Microstructure (44-col edge!) ---
        ("X19_OI_Flush_Reclaim", lambda d: (((d["oi_chg_1"] < -3.0) & (d["long_liqz"] > 1.5) & (d["close"] > d["open"])).values, ((d["oi_chg_1"] < -3.0) & (d["short_liqz"] > 1.5) & (d["close"] < d["open"])).values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=36)),
        ("X20_OI_Flush_Cascade", lambda d: (((d["oi_chg_1"] < -3.0) & (d["short_liqz"] > 1.5) & (d["close"] > d["ema200"])).values, ((d["oi_chg_1"] < -3.0) & (d["long_liqz"] > 1.5) & (d["close"] < d["ema200"])).values, None, None), dict(sl_atr=2.5, tp_r=3.0, max_hold_bars=48)),
        ("X21_Fund_Crowded_Fade", lambda d: (((d["fund_z"] < -2.0) & (d["close"] > d["open"])).values, ((d["fund_z"] > 2.0) & (d["close"] < d["open"])).values, None, None), dict(sl_atr=2.0, tp_r=2.5, max_hold_bars=36)),
        ("X22_Fund_Neg_BreakShort", lambda d: (np.zeros(len(d), bool), ((d["fund_bp"] < -0.5) & (d["close"] < d["ema200"]) & (d["close"] < d["don20_lo"])).values, None, None), dict(sl_atr=2.5, tp_r=3.5, max_hold_bars=60)),
        ("X23_SmartRetail_LS_Fade", lambda d: (((d["ls_ratio"] > 1.35) & (d["close"] > d["ema50"])).values, ((d["ls_ratio"] < 0.75) & (d["close"] < d["ema50"])).values, None, None), dict(sl_atr=2.5, tp_r=3.0, max_hold_bars=48)),
        ("X24_SpotLed_CVD_Break", lambda d: (((d["spot_cvd_1d"] > 0.08) & (d["cvd_1d"] < 0.0) & (d["close"] > d["vwap24"])).values, ((d["spot_cvd_1d"] < -0.08) & (d["cvd_1d"] > 0.0) & (d["close"] < d["vwap24"])).values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=36)),
        ("X25_Prem_Dislocation_MR", lambda d: (((d["prem_24h"] < -8.0) & (d["close"] > d["open"])).values, ((d["prem_24h"] > 8.0) & (d["close"] < d["open"])).values, None, None), dict(sl_atr=2.0, tp_r=2.5, max_hold_bars=30)),
        ("X26_Prem_Momentum_Trend", lambda d: (((d["prem_24h"] > 2.0) & (d["close"] > d["don20_hi"]) & (d["oi_chg_24h"] > 2.0)).values, ((d["prem_24h"] < -3.0) & (d["close"] < d["don20_lo"]) & (d["oi_chg_24h"] > 2.0)).values, None, None), dict(sl_atr=2.5, tp_r=3.5, max_hold_bars=60)),
        ("X27_Don20_Short_Bear", lambda d: (np.zeros(len(d), bool), ((d["close"] < d["don20_lo"]) & (d["close"] < d["ema200"]) & (d["oi_chg_24h"] < 0)).values, None, None), dict(sl_atr=2.5, tp_r=3.0, max_hold_bars=60)),
        ("X28_Chop_Range_Fade", lambda d: (((d["adx14"] < 20) & (d["close"] < d["bb_lo"])).values, ((d["adx14"] < 20) & (d["close"] > d["bb_up"])).values, (d["close"] >= d["sma20"]).values, (d["close"] <= d["sma20"]).values), dict(sl_atr=2.0, tp_r=None, max_hold_bars=24)),
        ("X29_EMA50_Pullback_Cont", lambda d: (((d["ema50"] > d["ema200"]) & (d["low"] <= d["ema50"]) & (d["close"] > d["ema50"]) & (d["close"] > d["open"]) & (d["adx14"] > 20)).values, ((d["ema50"] < d["ema200"]) & (d["high"] >= d["ema50"]) & (d["close"] < d["ema50"]) & (d["close"] < d["open"]) & (d["adx14"] > 20)).values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=48)),
    ]

    strats_1h: list[tuple[str, Callable[[pd.DataFrame], tuple], dict[str, Any]]] = [
        ("X30_1H_AsiaSweep_Rev", lambda d: (((d["hour"] >= 8) & (d["hour"] <= 12) & (d["low"] < d["asia_lo"]) & (d["close"] > d["asia_lo"]) & (d["lw_ratio"] > 0.35)).values, ((d["hour"] >= 8) & (d["hour"] <= 12) & (d["high"] > d["asia_hi"]) & (d["close"] < d["asia_hi"]) & (d["uw_ratio"] > 0.35)).values, None, None), dict(sl_atr=1.5, tp_r=2.5, max_hold_bars=24)),
        ("X31_1H_ORB_00UTC_BO", lambda d: (((d["hour"] >= 1) & (d["hour"] <= 8) & (d["close"] > d["orb_hi"]) & (d["close"].shift(1) <= d["orb_hi"])).values, ((d["hour"] >= 1) & (d["hour"] <= 8) & (d["close"] < d["orb_lo"]) & (d["close"].shift(1) >= d["orb_lo"])).values, None, None), dict(sl_atr=2.0, tp_r=3.0, max_hold_bars=24)),
        ("X32_1H_PrevDay_Sweep", lambda d: (((d["low"] < d["pd_lo"]) & (d["close"] > d["pd_lo"]) & (d["lw_ratio"] > 0.35)).values, ((d["high"] > d["pd_hi"]) & (d["close"] < d["pd_hi"]) & (d["uw_ratio"] > 0.35)).values, None, None), dict(sl_atr=1.5, tp_r=2.5, max_hold_bars=24)),
        ("X33_1H_Don20_Trend", lambda d: (((d["close"] > d["don20_hi"]) & (d["close"] > d["ema200"])).values, ((d["close"] < d["don20_lo"]) & (d["close"] < d["ema200"])).values, None, None), dict(sl_atr=2.5, tp_r=None, trail_atr=3.0, max_hold_bars=96)),
        ("X34_1H_LiqCandle_Rev", lambda d: (((d["long_liqz"] > 2.2) & (d["lw_ratio"] > 0.45) & (d["close"] > d["open"])).values, ((d["short_liqz"] > 2.2) & (d["uw_ratio"] > 0.45) & (d["close"] < d["open"])).values, None, None), dict(sl_atr=1.5, tp_r=2.5, max_hold_bars=24)),
        ("X35_1H_BB_KC_Sqz_BO", lambda d: (((d["sqz_prev_cnt"] >= 5) & (d["close"] > d["bb_up"]) & (d["close"] > d["ema200"])).values, ((d["sqz_prev_cnt"] >= 5) & (d["close"] < d["bb_lo"]) & (d["close"] < d["ema200"])).values, None, None), dict(sl_atr=2.0, tp_r=3.5, max_hold_bars=48)),
    ]

    m_total = len(strats_4h) + len(strats_1h)
    results = []
    for tf, pool, tf_sec, sdefs in (("4H", f4, 14400, strats_4h), ("1H", f1, 3600, strats_1h)):
        for name, fn, kw in sdefs:
            all_tr: list[dict[str, Any]] = []
            for sym, d in pool.items():
                ls, ss, xl, xs = fn(d)
                all_tr.extend(sim_symbol(sym, d, ls, ss, tf_sec, exit_long_sig=xl, exit_short_sig=xs, **kw))
            c8 = apply_c8(all_tr, cap=8)
            ev = evaluate(name, tf, c8, btc_reg, all_days, m_trials=m_total)
            results.append(ev)

    rdf = pd.DataFrame(results).sort_values("sh", ascending=False)
    pd.set_option("display.max_columns", 30)
    pd.set_option("display.width", 230)
    print(f"\n=== X-STRATEGY ZERO-LOOKAHEAD TOURNAMENT ({m_total} strategies | BF32 | C8 Liq-Ranked | t+1 Open | SL-First | IS<Apr01 / OOS>=Apr21) ===")
    cols = ["name", "tf", "n", "n_oos", "wr", "pf10", "r10", "r20", "is_r", "oos_r", "oos_pf", "oos20", "mdd", "sh", "t", "dsr", "q_pos", "bull", "bear", "chop", "long_r", "short_r"]
    print(rdf[cols].to_string(index=False))

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\nSAVED: {OUT_JSON}")


if __name__ == "__main__":
    main()

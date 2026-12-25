"""Purged walk-forward ML Meta-Labeling & Statistical Physics Initiation Scorer.

Implements causal quantitative models validated out-of-sample across 6 years (N=7,269 Crypto):
  1. Lo-MacKinlay Variance-Ratio Hurst (`hurst48`): `H = 0.5 + ln(VR(4)) / (2 ln 4)` over 48 30m bars.
  2. Trailing Excess Kurtosis (`kurt48`): Fisher leptokurtic tail fatness over 48 30m log returns.
  3. 5-Factor Crypto Initiation Physics (`physScore` 0..5):
     `volComp >= 0.85` + `hurst48 >= 0.42` + `fr_crowd` + `dEma233Atr <= 15.0` + `kurt48 >= 0.50`.
  4. Purged Walk-Forward Meta-Labeler (`ML15` LogisticRegression C=0.02, fit IS <2024, VAL=2024, OOS>=2025):
     15 strictly causal live-parity features -> probability `metaProb` of hitting `live_cush_350 > 0`.

Strictly Crypto-isolated (never overrides Commodities, Indices, Equities, or FX).
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

# Frozen purged walk-forward Meta-Labeler parameters (fit <2024 w/ 72h embargo, calibrated VAL=2024)
ML15_FEATURES: tuple[str, ...] = (
    "is_long", "zScore", "volZ", "bosDelayBars", "dEma233Atr",
    "atrPct", "atrp60", "volComp", "kurt48", "hurst48",
    "dir_vwz", "dir_ema21", "dir_ret24", "dir_fr", "dir_ls_crowd",
)
ML15_MEDIANS: tuple[float, ...] = (
    0.0, 2.71, 1.64, 3.0, 11.1,
    0.009526, 0.633333, 0.981754, 1.336252, 0.451501,
    -0.2005, -0.200156, -1.265082, -0.273, 0.592184,
)
ML15_MEANS: tuple[float, ...] = (
    0.076877, 2.889246, 1.769821, 3.840584, 12.813337,
    0.01018, 0.592387, 1.023249, 2.325506, 0.445028,
    -0.041784, -0.258161, -1.117773, 0.17143, 0.593122,
)
ML15_SCALES: tuple[float, ...] = (
    0.266397, 0.739197, 0.894568, 2.851495, 8.710525,
    0.004193, 0.314796, 0.308694, 3.494584, 0.107395,
    0.905894, 0.799347, 3.519938, 1.60466, 0.068397,
)
ML15_WEIGHTS: tuple[float, ...] = (
    -0.070702, -0.111604, 0.09081, 0.046526, -0.085914,
    0.03551, -0.063963, 0.193807, -0.004892, 0.001133,
    0.025029, 0.082917, -0.074751, -0.039421, -0.065002,
)
ML15_INTERCEPT: float = -0.952229
ML15_Q25_VAL: float = 0.1864
ML15_Q50_VAL: float = 0.2326
ML15_Q75_VAL: float = 0.2767

PHYS_VOL_COMP_MIN: float = 0.85
PHYS_HURST_MIN: float = 0.42
PHYS_MAX_DEMA233_ATR: float = 15.0
PHYS_KURT_MIN: float = 0.50
SSRN_OI_FLUSH_THRESH: float = -0.35
HAWKES_BURST_MIN: float = 1.05
VPIN_RANK_MIN: float = 0.35


def compute_causal_vpin_rank_series(
    candles: Sequence[Mapping[str, Any]],
    vpin_win: int = 12,
    rank_win: int = 96,
) -> list[float]:
    """Causal rolling VPIN order-flow toxicity percentile rank in [0, 1] from bar taker/CLV imbalance."""
    n = len(candles)
    out = [0.5] * n
    if n == 0:
        return out
    abs_delta = [0.0] * n
    tot_vol = [0.0] * n
    has_taker_data = False
    for i, c in enumerate(candles):
        qv = float(c.get("qvol") or c.get("volumeUsd") or c.get("v") or c.get("volume") or 0.0)
        if not math.isfinite(qv) or qv <= 0.0:
            hi = float(c.get("high") or c.get("h") or 0.0)
            lo = float(c.get("low") or c.get("l") or 0.0)
            cl = float(c.get("close") or c.get("c") or 0.0)
            tot_vol[i] = max(0.0, hi - lo)
            abs_delta[i] = abs(2.0 * ((cl - lo) / (hi - lo)) - 1.0) * tot_vol[i] if hi > lo else 0.0
            continue
        tb_raw = c.get("takerBuyQvol")
        if tb_raw is None:
            tb_raw = c.get("taker_buy_qvol")
        if tb_raw is None:
            tb_raw = c.get("tbv_qvol")
        if tb_raw is not None:
            tb = float(tb_raw)
            if math.isfinite(tb) and tb >= 0.0:
                if tb > 0.0 and tb < qv:
                    has_taker_data = True
                tot_vol[i] = qv
                abs_delta[i] = min(qv, abs(2.0 * min(qv, tb) - qv))
                continue
        hi = float(c.get("high") or c.get("h") or 0.0)
        lo = float(c.get("low") or c.get("l") or 0.0)
        cl = float(c.get("close") or c.get("c") or 0.0)
        clv = ((cl - lo) / (hi - lo)) if hi > lo else 0.5
        tot_vol[i] = qv
        abs_delta[i] = abs(2.0 * clv - 1.0) * qv

    if not has_taker_data and all(v <= 0.0 for v in tot_vol):
        return out

    vpin_raw = [0.5] * n
    s_abs = 0.0
    s_vol = 0.0
    win = max(4, int(vpin_win))
    for i in range(n):
        s_abs += abs_delta[i]
        s_vol += tot_vol[i]
        if i >= win:
            s_abs -= abs_delta[i - win]
            s_vol -= tot_vol[i - win]
        if i >= 3 and s_vol > 1e-12:
            vpin_raw[i] = min(1.0, max(0.0, s_abs / s_vol))

    r_win = max(12, int(rank_win))
    for i in range(11, n):
        seg = vpin_raw[max(0, i - r_win + 1) : i + 1]
        cur = vpin_raw[i]
        le_cnt = sum(1.0 for x in seg if x <= cur)
        out[i] = round(min(1.0, max(0.0, le_cnt / float(len(seg)))), 4)
    return out


def compute_causal_hawkes_series(
    candles: Sequence[Mapping[str, Any]],
    fast_span: int = 3,
    slow_span: int = 24,
) -> list[float]:
    """Causal Hawkes-like self-exciting flow intensity ratio: EMA_fast(flow) / EMA_slow(flow)."""
    n = len(candles)
    out = [1.0] * n
    if n == 0:
        return out
    alpha_f = 2.0 / float(max(1, fast_span) + 1)
    alpha_s = 2.0 / float(max(1, slow_span) + 1)
    ema_f = 0.0
    ema_s = 0.0
    for i, c in enumerate(candles):
        raw_nt = c.get("nt")
        flow = float(raw_nt) if (raw_nt is not None and float(raw_nt) > 0.0) else float(c.get("qvol") or c.get("v") or c.get("volume") or 0.0)
        if not math.isfinite(flow) or flow < 0.0:
            flow = 0.0
        if i == 0:
            ema_f = flow
            ema_s = flow
        else:
            ema_f = alpha_f * flow + (1.0 - alpha_f) * ema_f
            ema_s = alpha_s * flow + (1.0 - alpha_s) * ema_s
        if i >= 6 and ema_s > 1e-12:
            out[i] = round(min(6.0, max(0.1, ema_f / ema_s)), 4)
    return out


def _bar_close(c: Mapping[str, Any]) -> float:
    return float(c.get("c") or c.get("close") or 0.0)


def compute_causal_ema_series(closes: Sequence[float], period: int = 21) -> list[float]:
    """Causal EMA seeded cleanly at bar 0 to mirror offline feature parity."""
    n = len(closes)
    out = [0.0] * n
    if n == 0:
        return out
    alpha = 2.0 / float(max(1, period) + 1)
    prev = float(closes[0])
    out[0] = prev
    for i in range(1, n):
        cur = float(closes[i])
        if cur > 0.0 and math.isfinite(cur):
            prev = alpha * cur + (1.0 - alpha) * prev if prev > 0.0 else cur
        out[i] = prev
    return out


def compute_causal_kurtosis_series(
    candles: Sequence[Mapping[str, Any]],
    window: int = 48,
    min_periods: int = 24,
) -> list[float]:
    """Causal sample excess kurtosis (Fisher G2, matching pandas rolling.kurt())."""
    n = len(candles)
    out = [0.0] * n
    if n < min_periods + 1:
        return out
    log_r = [0.0] * n
    prev_c = _bar_close(candles[0])
    for i in range(1, n):
        cur_c = _bar_close(candles[i])
        if prev_c > 0.0 and cur_c > 0.0 and math.isfinite(prev_c) and math.isfinite(cur_c):
            log_r[i] = math.log(cur_c / prev_c)
        if cur_c > 0.0 and math.isfinite(cur_c):
            prev_c = cur_c

    for i in range(min_periods - 1, n):
        w = log_r[max(0, i - window + 1) : i + 1]
        k = len(w)
        if k < min_periods:
            continue
        mu = sum(w) / float(k)
        diffs = [x - mu for x in w]
        m2 = sum(d * d for d in diffs) / float(k)
        if m2 <= 1e-18:
            continue
        m4 = sum(d * d * d * d for d in diffs) / float(k)
        # Unbiased sample excess kurtosis formula matching pandas.Series.kurt()
        g2_pop = (m4 / (m2 * m2)) - 3.0
        if k > 3:
            g2 = ((k - 1.0) / float((k - 2) * (k - 3))) * ((k + 1.0) * g2_pop + 6.0)
        else:
            g2 = g2_pop
        if math.isfinite(g2):
            out[i] = g2
    return out


def compute_causal_hurst_vr4_series(
    candles: Sequence[Mapping[str, Any]],
    window: int = 48,
) -> list[float]:
    """Causal Lo-MacKinlay Variance-Ratio Hurst `0.5 + ln(VR(4))/(2 ln 4)` matching panel builder."""
    n = len(candles)
    out = [0.5] * n
    if n < window + 5:
        return out
    lr = [0.0] * n
    prev_c = _bar_close(candles[0])
    for i in range(1, n):
        cur_c = _bar_close(candles[i])
        if prev_c > 0.0 and cur_c > 0.0 and math.isfinite(prev_c) and math.isfinite(cur_c):
            lr[i] = math.log(cur_c / prev_c)
        if cur_c > 0.0 and math.isfinite(cur_c):
            prev_c = cur_c

    lr4 = [0.0] * n
    for i in range(3, n):
        lr4[i] = lr[i] + lr[i - 1] + lr[i - 2] + lr[i - 3]

    denom_log = 2.0 * math.log(4.0)
    for i in range(window - 1, n):
        seg1 = lr[i - window + 1 : i + 1]
        seg4 = lr4[i - window + 1 : i + 1]
        mu1 = sum(seg1) / float(window)
        v1 = sum((x - mu1) ** 2 for x in seg1) / float(window - 1)
        mu4 = sum(seg4) / float(window)
        v4 = sum((x - mu4) ** 2 for x in seg4) / float(window - 1)
        if v1 > 1e-14 and v4 > 0.0 and math.isfinite(v1) and math.isfinite(v4):
            vr = min(8.0, max(0.05, v4 / (4.0 * v1)))
            h = 0.5 + math.log(vr) / denom_log
            out[i] = min(0.95, max(0.05, h))
    return out


def score_crypto_meta_and_physics(
    *,
    is_crypto: bool,
    side: str,
    z_score: float,
    vol_z: float | None,
    bos_delay_bars: float,
    d_ema233_atr: float | None,
    atr_pct: float | None,
    atrp60: float | None,
    vol_comp: float | None,
    kurt48: float | None,
    hurst48: float | None,
    vwz: float | None,
    ema21_dist_atr: float | None,
    ret24_atr: float | None,
    fr_bps: float | None,
    top_ls: float | None,
    spk_oi_chg1b: float | None = None,
    hawkes_ratio: float | None = None,
    vpin_rank: float | None = None,
    markov_aligned: bool = False,
) -> dict[str, Any]:
    """Compute Crypto `physScore`, purged walk-forward `ML15` probability, and A+ confluence."""
    if not is_crypto:
        return {
            "metaProb": None,
            "metaTier": "NA_NON_CRYPTO",
            "physScore": None,
            "hfAligned": False,
            "boostAPlus": False,
            "lowConf": False,
            "oiFlowState": "UNKNOWN",
            "oiFlushExhausted": False,
            "hawkesRatio": None,
            "hawkesBurst": False,
            "vpinRank": None,
            "vpinElevated": False,
            "vpinMarkovOk": True,
        }

    is_long = str(side).lower().strip() == "long"
    sgn = 1.0 if is_long else -1.0

    dir_vwz = (float(vwz) * sgn) if (vwz is not None and math.isfinite(float(vwz))) else None
    dir_ema21 = (float(ema21_dist_atr) * sgn) if (ema21_dist_atr is not None and math.isfinite(float(ema21_dist_atr))) else None
    dir_ret24 = (float(ret24_atr) * sgn) if (ret24_atr is not None and math.isfinite(float(ret24_atr))) else None
    dir_fr = (float(fr_bps) * sgn) if (fr_bps is not None and math.isfinite(float(fr_bps))) else None
    if top_ls is not None and math.isfinite(float(top_ls)):
        dir_ls_crowd: float | None = (1.0 - float(top_ls)) if is_long else (float(top_ls) - 1.0)
    else:
        dir_ls_crowd = None

    raw_vec: tuple[float | None, ...] = (
        1.0 if is_long else 0.0,
        float(z_score),
        float(vol_z) if (vol_z is not None and math.isfinite(float(vol_z))) else None,
        float(bos_delay_bars),
        float(d_ema233_atr) if (d_ema233_atr is not None and math.isfinite(float(d_ema233_atr))) else None,
        float(atr_pct) if (atr_pct is not None and math.isfinite(float(atr_pct))) else None,
        float(atrp60) if (atrp60 is not None and math.isfinite(float(atrp60))) else None,
        float(vol_comp) if (vol_comp is not None and math.isfinite(float(vol_comp))) else None,
        float(kurt48) if (kurt48 is not None and math.isfinite(float(kurt48))) else None,
        float(hurst48) if (hurst48 is not None and math.isfinite(float(hurst48))) else None,
        dir_vwz,
        dir_ema21,
        dir_ret24,
        dir_fr,
        dir_ls_crowd,
    )

    logit = ML15_INTERCEPT
    for val, med, mean, scale, wt in zip(raw_vec, ML15_MEDIANS, ML15_MEANS, ML15_SCALES, ML15_WEIGHTS):
        x = med if (val is None or not math.isfinite(val)) else val
        z = (x - mean) / scale
        logit += wt * z
    meta_prob = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, logit))))

    # 5-Factor Crypto Physics Initiation Score (validated IS<2024 + VAL2024 + OOS>=2025: Calmar 10.01 at >=4)
    fr_crowd = bool(
        fr_bps is not None
        and math.isfinite(float(fr_bps))
        and ((float(fr_bps) < 0.0) if is_long else (float(fr_bps) > 0.0))
    )
    phys_score = (
        (1 if (vol_comp is not None and float(vol_comp) >= PHYS_VOL_COMP_MIN) else 0)
        + (1 if (hurst48 is not None and float(hurst48) >= PHYS_HURST_MIN) else 0)
        + (1 if fr_crowd else 0)
        + (1 if (d_ema233_atr is not None and float(d_ema233_atr) <= PHYS_MAX_DEMA233_ATR) else 0)
        + (1 if (kurt48 is not None and float(kurt48) >= PHYS_KURT_MIN) else 0)
    )

    oi_chg_v = float(spk_oi_chg1b) if (spk_oi_chg1b is not None and math.isfinite(float(spk_oi_chg1b))) else None
    if oi_chg_v is None:
        oi_flow_state = "UNKNOWN"
    elif oi_chg_v > 0.0:
        oi_flow_state = "OI_RELOAD"
    elif oi_chg_v > SSRN_OI_FLUSH_THRESH:
        oi_flow_state = "OI_NEUTRAL"
    else:
        oi_flow_state = "OI_FLUSH_EXHAUSTED"
    oi_flush_exhausted = oi_flow_state == "OI_FLUSH_EXHAUSTED"
    hk_val = round(float(hawkes_ratio), 4) if (hawkes_ratio is not None and math.isfinite(float(hawkes_ratio))) else None
    hawkes_burst = bool(hk_val is not None and hk_val >= HAWKES_BURST_MIN)
    vp_val = round(float(vpin_rank), 4) if (vpin_rank is not None and math.isfinite(float(vpin_rank))) else None
    vpin_elevated = bool(vp_val is not None and vp_val >= VPIN_RANK_MIN)
    vpin_markov_ok = bool(vp_val is None or vp_val >= VPIN_RANK_MIN or bool(markov_aligned))

    hf_aligned = phys_score >= 4
    boost_aplus = hf_aligned and (meta_prob >= ML15_Q50_VAL) and (not oi_flush_exhausted)
    if boost_aplus:
        meta_tier = "A++"
    elif hf_aligned or meta_prob >= ML15_Q50_VAL:
        meta_tier = "HIGH"
    elif meta_prob >= ML15_Q25_VAL:
        meta_tier = "PASS"
    else:
        meta_tier = "LOW_Q25"

    return {
        "metaProb": round(meta_prob, 4),
        "metaTier": meta_tier,
        "physScore": int(phys_score),
        "hfAligned": bool(hf_aligned),
        "boostAPlus": bool(boost_aplus),
        "lowConf": bool(meta_prob < ML15_Q25_VAL),
        "oiFlowState": oi_flow_state,
        "oiFlushExhausted": bool(oi_flush_exhausted),
        "hawkesRatio": hk_val,
        "hawkesBurst": hawkes_burst,
        "vpinRank": vp_val,
        "vpinElevated": vpin_elevated,
        "vpinMarkovOk": vpin_markov_ok,
    }

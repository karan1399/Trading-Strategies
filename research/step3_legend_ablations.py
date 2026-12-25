"""Step 3 — Isolated Point-in-Time Cost-Stressed Ablations for Top CoinGlass Legend Features.

Frozen hypotheses tested one at a time against live baseline:
  Pure Z>1.75 (win=288), VolZ>=1.5 (confirm >=-0.5), Fund>=0bp (where available),
  Wick>=VWAP+1.1*sd, Close>VWAP, 30m BOS < SpikeLow, TTL=12b (6h),
  StructSL clamp [2.0,4.5]*ATR14, TP=6.0R, CHAND_3.25ATR + pre-rungs [1.5->-0.5, 1.75->+0.05],
  10bp RT fee + 0.10R adverse stop slippage (pessimistic SL-first tie-break).

Hypotheses:
  H1 (90D 30a spot_delta): Spot-led confirmation veto when z(dSpot) - z(dPerp) > 0 & dSpot > 0
  H2 (5.2Y 30M dump):      OI x Funding buildup veto when d_2h log(OI_units) > 0 & z(fund_bp) > 0 (or OI expanding)
  H3 (5.2Y 30M dump):      Retail L/S squeeze divergence veto when dP_2h > 0 & d(global_ls)_2h < 0
  H4 (Both datasets):      mean-reversion template BB-outside-KC (close > BB_up & close < KC_up)

Frozen rejection bar:
  Reject unless paired calendar-block bootstrap CI95_lo > 0 OR clearly improves PF & MDD & ex-2026/ex-top-day.
"""
from __future__ import annotations

import math
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from liquidation_terminal.engine.z2_scores import posmed_log1p_z  # noqa: E402

DUMP_DIR = REPO_ROOT / "historical_data" / "terminal_liq_dump" / "30M"
SPOT_DIR = REPO_ROOT / "historical_data" / "coinglass_spot_delta"
FEE_RT = 0.0010   # 10bp round trip
SL_SLIP_R = 0.10  # adverse execution on SL exits
WIN = 288
Z_MIN = 1.75
VZ_SPK_MIN = 1.5
VZ_CFM_MIN = -0.5
TTL_BARS = 12


def rolling_z(arr: np.ndarray, w: int = 288, min_p: int = 48) -> np.ndarray:
    s = pd.Series(arr, dtype="float64")
    # Strictly causal: shift(1) so current bar uses only prior observations
    m = s.shift(1).rolling(w, min_periods=min_p).mean()
    sd = s.shift(1).rolling(w, min_periods=min_p).std(ddof=0).clip(lower=1e-9)
    return ((s - m) / sd).to_numpy()


def compute_bb_kc_and_tech(df: pd.DataFrame) -> dict[str, np.ndarray]:
    cl = df["close"].to_numpy(dtype="float64")
    hi = df["high"].to_numpy(dtype="float64")
    lo = df["low"].to_numpy(dtype="float64")
    qv = df["qvol"].to_numpy(dtype="float64")
    n = len(cl)

    prev_c = np.roll(cl, 1)
    prev_c[0] = cl[0]
    tr = np.maximum(hi - lo, np.maximum(np.abs(hi - prev_c), np.abs(lo - prev_c)))
    # Wilder RMA ATR(14) & ATR(10)
    atr14 = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy()
    atr10 = pd.Series(tr).ewm(alpha=1.0 / 10.0, adjust=False).mean().to_numpy()

    # BB(20, 2)
    cs = pd.Series(cl)
    sma20 = cs.rolling(20, min_periods=20).mean().to_numpy()
    std20 = cs.rolling(20, min_periods=20).std(ddof=0).to_numpy()
    bb_up = sma20 + 2.0 * std20

    # KC(20, 2, ATR10)
    ema20 = cs.ewm(span=20, adjust=False).mean().to_numpy()
    kc_up = ema20 + 2.0 * atr10

    # Day VWAP & sd (UTC day reset)
    ts = df["ts"].to_numpy(dtype="int64")
    day_id = ts // 86400
    tp = (hi + lo + cl) / 3.0
    vwap = np.full(n, np.nan)
    vw_sd = np.full(n, np.nan)
    sv = sq = wsum = 0.0
    cur_d = -1
    for i in range(n):
        d = int(day_id[i])
        if d != cur_d:
            cur_d = d
            sv = sq = wsum = 0.0
        w = max(0.0, float(qv[i])) if np.isfinite(qv[i]) else 0.0
        sv += tp[i] * w
        sq += tp[i] * tp[i] * w
        wsum += w
        if wsum > 0:
            mu = sv / wsum
            vwap[i] = mu
            var = max(0.0, sq / wsum - mu * mu)
            vw_sd[i] = math.sqrt(var)

    # Log-volume Z (48-bar prior causal window matching live engine convention)
    lv = np.log1p(np.maximum(0.0, np.where(np.isfinite(qv), qv, 0.0)))
    vol_z = rolling_z(lv, w=48, min_p=20)

    # 4H EMA233 proxy (233 * 8 = 1864 30m bars) — strictly causal
    h4_e233 = cs.ewm(span=233 * 8, adjust=False).mean().to_numpy()

    return {
        "atr14": atr14,
        "bb_up": bb_up,
        "kc_up": kc_up,
        "vwap": vwap,
        "vw_sd": vw_sd,
        "vol_z": vol_z,
        "h4_e233": h4_e233,
    }


def compute_short_z(short_liq: np.ndarray, win: int = WIN) -> np.ndarray:
    """Exact parity posmed_log1p_z (causal: window ends at i-1)."""
    n = len(short_liq)
    out = np.full(n, np.nan)
    arr = np.where(np.isfinite(short_liq) & (short_liq >= 0), short_liq, 0.0).tolist()
    for i in range(48, n):
        lo_i = max(0, i - win)
        z = posmed_log1p_z(arr[lo_i:i], arr[i])
        if z is not None:
            out[i] = z
    return out


def sim_symbol(
    sym: str,
    df: pd.DataFrame,
    sz: np.ndarray,
    tech: dict[str, np.ndarray],
    extra: dict[str, np.ndarray],
    *,
    require_fund_nonneg: bool = False,
) -> list[dict[str, Any]]:
    ts = df["ts"].to_numpy(dtype="int64")
    cl = df["close"].to_numpy(dtype="float64")
    hi = df["high"].to_numpy(dtype="float64")
    lo = df["low"].to_numpy(dtype="float64")
    atr = tech["atr14"]
    vw = tech["vwap"]
    vsd = tech["vw_sd"]
    vz = tech["vol_z"]
    e4 = tech["h4_e233"]
    bb_up = tech["bb_up"]
    kc_up = tech["kc_up"]
    n = len(cl)

    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    watch: dict[str, Any] | None = None

    for i in range(WIN, n):
        px = cl[i]
        h = hi[i]
        l = lo[i]
        at = atr[i] if (np.isfinite(atr[i]) and atr[i] > 0) else max(h - l, px * 0.002)

        # 1. Manage open short (pessimistic SL-first, CHAND_3.25ATR + pre-rungs + 10bp + 0.10R SL slip)
        if pos is not None:
            ent, slc, tp, risk = pos["ent"], pos["slc"], pos["tp"], pos["risk"]
            mxr = pos["mxr"]
            fee_r = FEE_RT * ent / risk
            closed = False
            if h >= slc:
                raw_r = (ent - slc) / risk
                slip = SL_SLIP_R if raw_r < -0.05 else 0.0
                exit_r = raw_r - fee_r - slip
                closed = True
                rsn = "SL" if raw_r < -0.05 else "TRAIL"
            elif l <= tp:
                exit_r = (ent - tp) / risk - fee_r
                closed = True
                rsn = "TP"
            if closed:
                pos["exit_r"] = exit_r
                pos["exit_ts"] = int(ts[i])
                pos["exit_day"] = int(ts[i]) // 86400
                pos["exit_yr"] = int(pd.Timestamp(int(ts[i]), unit="s", tz="UTC").year)
                pos["reason"] = rsn
                trades.append(pos)
                pos = None
            else:
                fav_r = (ent - l) / risk
                if fav_r > mxr:
                    mxr = fav_r
                for tr_r, lk_r in ((1.5, -0.5), (1.75, 0.05)):
                    if mxr >= tr_r:
                        cand = ent - lk_r * risk
                        if cand < slc - 1e-12 and cand > px:
                            slc = cand
                if mxr >= 2.0:
                    cur_lk = (ent - slc) / risk
                    fl_sl = ent - 0.35 * risk
                    ch_sl = (ent - mxr * risk) + 3.25 * at
                    cand = min(ch_sl, fl_sl)
                    if cand < slc - 1e-12 and cand > px:
                        if (cur_lk < 0.35 - 1e-6) or (((slc - cand) / risk) >= 0.15 - 1e-9):
                            slc = cand
                pos["mxr"] = mxr
                pos["slc"] = slc
            continue

        # 2. Check active watch confirmation (30m close < spike_low)
        if watch is not None:
            if (i - watch["wi"]) > TTL_BARS or h > watch["whi"] + 1e-9:
                watch = None
            elif px < watch["wlo"] and (np.isfinite(vz[i]) and vz[i] >= VZ_CFM_MIN):
                # Require causal 4H downtrend proxy (matches SHORT narrative)
                if np.isfinite(e4[i]) and px < e4[i]:
                    ok_fund = True
                    if require_fund_nonneg and "fund_bp" in extra:
                        fb = extra["fund_bp"][i]
                        if np.isfinite(fb) and fb < 0.0:
                            ok_fund = False
                    if ok_fund:
                        raw_sd = (watch["whi"] + 0.25 * at) - px
                        sd = max(2.0 * at, min(4.5 * at, raw_sd))
                        meta = {"sym": sym, "ent": px, "slc": px + sd, "tp": px - 6.0 * sd, "risk": sd, "mxr": 0.0,
                                "entry_ts": int(ts[i]), "entry_day": int(ts[i]) // 86400,
                                "spk_bb_out_kc": bool(watch["bb_out_kc"]), "cfm_bb_out_kc": bool(np.isfinite(bb_up[i]) and np.isfinite(kc_up[i]) and px > bb_up[i] and px < kc_up[i])}
                        for k, v in extra.items():
                            meta[f"cfm_{k}"] = float(v[i]) if np.isfinite(v[i]) else float("nan")
                            meta[f"spk_{k}"] = float(v[watch["wi"]]) if np.isfinite(v[watch["wi"]]) else float("nan")
                        pos = meta
                watch = None
                continue

        # 3. Arm new short watch on spike bar
        if (
            pos is None
            and watch is None
            and np.isfinite(sz[i]) and sz[i] > Z_MIN
            and np.isfinite(vz[i]) and vz[i] >= VZ_SPK_MIN
            and np.isfinite(vw[i]) and np.isfinite(vsd[i]) and vsd[i] > 0
            and h >= vw[i] + 1.1 * vsd[i]
            and px > vw[i]
            and np.isfinite(e4[i]) and px < e4[i]
        ):
            watch = {
                "wi": i, "wlo": l, "whi": h,
                "bb_out_kc": bool(np.isfinite(bb_up[i]) and np.isfinite(kc_up[i]) and px > bb_up[i] and px < kc_up[i]),
            }
    return trades


def summarize(name: str, trades: list[dict[str, Any]], base_daily: dict[int, float] | None = None, *, seed: int = 42, blk: int = 5, nboot: int = 1500) -> str:
    if not trades:
        return f"  {name:34s}: n=   0"
    rs = np.array([t["exit_r"] for t in trades], dtype="float64")
    n = len(rs)
    wr = float((rs > 0).mean() * 100.0)
    tot = float(rs.sum())
    avg = float(rs.mean())
    wins = float(rs[rs > 0].sum())
    loss = float(-rs[rs < 0].sum())
    pf = wins / loss if loss > 1e-9 else 99.0
    # Exit-day equity series
    dd_map: dict[int, float] = defaultdict(float)
    for t in trades:
        dd_map[t["exit_day"]] += t["exit_r"]
    days = sorted(dd_map.keys())
    all_days = list(range(min(days), max(days) + 1))
    d_arr = np.array([dd_map.get(d, 0.0) for d in all_days])
    eq = np.cumsum(d_arr)
    mdd = float(np.max(np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:] - eq)) if len(eq) else 0.0
    sh = float(d_arr.mean() / d_arr.std(ddof=1) * math.sqrt(365.0)) if d_arr.std(ddof=1) > 1e-9 else 0.0
    top_d = max(dd_map.items(), key=lambda kv: kv[1])[0]
    ex_top = tot - dd_map[top_d]
    ex26 = sum(t["exit_r"] for t in trades if t["exit_yr"] < 2026)

    delta_s = ""
    if base_daily is not None:
        u_days = sorted(set(base_daily.keys()) | set(dd_map.keys()))
        diff = np.array([dd_map.get(d, 0.0) - base_daily.get(d, 0.0) for d in u_days])
        dtot = float(diff.sum())
        if len(diff) >= blk * 2:
            rng = np.random.default_rng(seed)
            m = len(diff)
            nb = max(1, (m + blk - 1) // blk)
            boots = np.empty(nboot)
            for b in range(nboot):
                starts = rng.integers(0, m - blk + 1, size=nb)
                idx = np.concatenate([np.arange(s, s + blk) for s in starts])[:m]
                boots[b] = diff[idx].sum()
            lo_c, hi_c = np.percentile(boots, [2.5, 97.5])
            p_gt0 = float((boots > 0).mean())
            delta_s = f" | dR={dtot:+7.1f} CI[{lo_c:+.1f},{hi_c:+.1f}] P>0={p_gt0:.3f}"
    return f"  {name:34s}: n={n:4d} WR={wr:4.1f}% tot={tot:+7.1f}R avg={avg:+.3f} PF={pf:4.2f} MDD={mdd:5.1f} Sh={sh:+.2f} exTop={ex_top:+6.1f} ex26={ex26:+6.1f}{delta_s}"


def daily_map(trades: list[dict[str, Any]]) -> dict[int, float]:
    d: dict[int, float] = defaultdict(float)
    for t in trades:
        d[t["exit_day"]] += t["exit_r"]
    return dict(d)


def run_spot_delta_suite() -> None:
    print("\n================ DATASET 1: 90D COINGLASS SPOT_DELTA (30 ASSETS) ================")
    all_tr: list[dict[str, Any]] = []
    files = sorted(SPOT_DIR.glob("*_m30.parquet"))
    for fp in files:
        sym = fp.stem.replace("_m30", "")
        df = pd.read_parquet(fp).sort_values("ts").reset_index(drop=True)
        if len(df) < WIN + 60:
            continue
        sz = compute_short_z(df["short_liq_usd"].to_numpy(dtype="float64"))
        tech = compute_bb_kc_and_tech(df)
        sd = df["spot_delta_usd"].to_numpy(dtype="float64")
        fd = df["fut_delta_usd"].to_numpy(dtype="float64")
        sd2h = pd.Series(sd).rolling(4, min_periods=1).sum().to_numpy()
        fd2h = pd.Series(fd).rolling(4, min_periods=1).sum().to_numpy()
        extra = {
            "spot_d": sd,
            "fut_d": fd,
            "z_sd": rolling_z(sd, w=288),
            "z_fd": rolling_z(fd, w=288),
            "spot_d2h": sd2h,
            "fut_d2h": fd2h,
            "z_sd2h": rolling_z(sd2h, w=288),
            "z_fd2h": rolling_z(fd2h, w=288),
            "fut_spot_ratio": np.abs(fd2h) / np.maximum(1.0, np.abs(sd2h)),
        }
        all_tr.extend(sim_symbol(sym, df, sz, tech, extra, require_fund_nonneg=False))
    bd = daily_map(all_tr)
    print(f"Loaded {len(files)} spot_delta files | baseline trades={len(all_tr)}")
    print(summarize("BASE (Z>1.75,VZ>=1.5,10bp+0.1R)", all_tr))
    tests: list[tuple[str, Callable[[dict[str, Any]], bool]]] = [
        ("H1a veto cfm spotD>0 & zS>zF", lambda t: not (t["cfm_spot_d"] > 0 and t["cfm_z_sd"] > t["cfm_z_fd"])),
        ("H1b veto cfm2h spotD>0 & zS>zF", lambda t: not (t["cfm_spot_d2h"] > 0 and t["cfm_z_sd2h"] > t["cfm_z_fd2h"])),
        ("H1c veto spk2h spotD>0 & zS>zF", lambda t: not (t["spk_spot_d2h"] > 0 and t["spk_z_sd2h"] > t["spk_z_fd2h"])),
        ("H1d keep cfm perp-led ratio>5", lambda t: t["cfm_fut_spot_ratio"] > 5.0),
        ("H1e veto spk spotD>0", lambda t: not (t["spk_spot_d"] > 0)),
        ("H1f keep cfm spotD<=0", lambda t: t["cfm_spot_d"] <= 0),
        ("H4a keep spk BB_out_KC", lambda t: bool(t["spk_bb_out_kc"])),
        ("H4b veto spk BB_out_KC", lambda t: not bool(t["spk_bb_out_kc"])),
    ]
    for nm, fn in tests:
        sub = [t for t in all_tr if fn(t)]
        print(summarize(nm, sub, bd))


def run_5y_suite() -> None:
    print("\n================ DATASET 2: 5.2Y 30M DUMP (CRYPTO WITH OI/FUND/GLS) ================")
    all_tr: list[dict[str, Any]] = []
    files = sorted(DUMP_DIR.glob("*.parquet"))
    used = 0
    for fp in files:
        sym = fp.stem
        # Skip non-crypto commodities without funding/GLS/OI
        if sym in ("CL", "COPPER", "XAG", "XAU", "XPD", "XPT"):
            continue
        df = pd.read_parquet(fp).sort_values("ts").reset_index(drop=True)
        if len(df) < 5000 or "oi_usd" not in df.columns or "global_ls" not in df.columns:
            continue
        used += 1
        # Use cg_short_liq_usd where present, else short_liq_usd (already unified in dump)
        s_liq = df["short_liq_usd"].to_numpy(dtype="float64")
        # Fast causal Z using vectorized approx? No — use exact posmed_log1p_z on active spike candidates only!
        # Wait: posmed_log1p_z over 92k bars x 27 files is slow in pure Python -> pre-filter positive & large or fast rolling log1p z
        # For exactness use exact posmed_log1p_z on ALL bars where qvol spike or short_liq > 0; check tech first
        tech = compute_bb_kc_and_tech(df)
        vw, vsd, vz, e4 = tech["vwap"], tech["vw_sd"], tech["vol_z"], tech["h4_e233"]
        hi = df["high"].to_numpy(dtype="float64")
        cl = df["close"].to_numpy(dtype="float64")
        # Only bars passing non-liq arm gates ever query short_z!
        cand_mask = (
            np.isfinite(vz) & (vz >= VZ_SPK_MIN)
            & np.isfinite(vw) & np.isfinite(vsd) & (vsd > 0)
            & (hi >= vw + 1.1 * vsd) & (cl > vw)
            & np.isfinite(e4) & (cl < e4)
        )
        sz = np.full(len(df), np.nan)
        sl_list = np.where(np.isfinite(s_liq) & (s_liq >= 0), s_liq, 0.0).tolist()
        for i in np.flatnonzero(cand_mask):
            if i >= WIN:
                z = posmed_log1p_z(sl_list[i - WIN:i], sl_list[i])
                if z is not None:
                    sz[i] = z

        oi_u = df["oi_usd"].to_numpy(dtype="float64") / np.maximum(1e-9, cl)
        log_oi = np.where(np.isfinite(oi_u) & (oi_u > 0), np.log(oi_u), np.nan)
        d2h_oi = pd.Series(log_oi).diff(4).to_numpy()
        fbp = df["fund_bp"].to_numpy(dtype="float64")
        z_fbp = rolling_z(fbp, w=288)
        gls = df["global_ls"].to_numpy(dtype="float64")
        tls = df["top_ls"].to_numpy(dtype="float64")
        d2h_gls = pd.Series(gls).diff(4).to_numpy()
        d2h_p = pd.Series(cl).pct_change(4).to_numpy()
        d8h_p = pd.Series(cl).pct_change(16).to_numpy()
        d8h_gls = pd.Series(gls).diff(16).to_numpy()
        extra = {
            "fund_bp": fbp,
            "z_fbp": z_fbp,
            "d2h_oi": d2h_oi,
            "d2h_gls": d2h_gls,
            "d8h_gls": d8h_gls,
            "d2h_p": d2h_p,
            "d8h_p": d8h_p,
            "oi_x_f": z_fbp * np.maximum(0.0, np.where(np.isfinite(d2h_oi), d2h_oi, 0.0)),
            "ls_gap": tls - gls,
        }
        all_tr.extend(sim_symbol(sym, df, sz, tech, extra, require_fund_nonneg=True))

    bd = daily_map(all_tr)
    print(f"Loaded {used} crypto 5.2Y files | baseline trades (incl fund>=0)={len(all_tr)}")
    print(summarize("BASE (Z>1.75,VZ>=1.5,Fund>=0)", all_tr))
    tests: list[tuple[str, Callable[[dict[str, Any]], bool]]] = [
        ("H2a veto cfm OI↑>0.5% & zF>0", lambda t: not (np.isfinite(t["cfm_d2h_oi"]) and np.isfinite(t["cfm_z_fbp"]) and t["cfm_d2h_oi"] > 0.005 and t["cfm_z_fbp"] > 0.0)),
        ("H2b veto cfm OI↑>1.0%", lambda t: not (np.isfinite(t["cfm_d2h_oi"]) and t["cfm_d2h_oi"] > 0.01)),
        ("H2c keep cfm OI↓<0 (covering)", lambda t: np.isfinite(t["cfm_d2h_oi"]) and t["cfm_d2h_oi"] < 0.0),
        ("H2d veto spk OI↑>1.0%", lambda t: not (np.isfinite(t["spk_d2h_oi"]) and t["spk_d2h_oi"] > 0.01)),
        ("H2e veto cfm oi_x_f > 0.01", lambda t: not (np.isfinite(t["cfm_oi_x_f"]) and t["cfm_oi_x_f"] > 0.01)),
        ("H3a veto cfm P2h>0 & GLS2h<0", lambda t: not (np.isfinite(t["cfm_d2h_p"]) and np.isfinite(t["cfm_d2h_gls"]) and t["cfm_d2h_p"] > 0 and t["cfm_d2h_gls"] < 0)),
        ("H3b veto spk P2h>0 & GLS2h<0", lambda t: not (np.isfinite(t["spk_d2h_p"]) and np.isfinite(t["spk_d2h_gls"]) and t["spk_d2h_p"] > 0 and t["spk_d2h_gls"] < 0)),
        ("H3c veto spk P8h>1% & GLS8h<-2%", lambda t: not (np.isfinite(t["spk_d8h_p"]) and np.isfinite(t["spk_d8h_gls"]) and t["spk_d8h_p"] > 0.01 and t["spk_d8h_gls"] < -0.02)),
        ("H3d veto cfm GLS < 1.0", lambda t: not (np.isfinite(t["cfm_d2h_gls"]) and False)),  # placeholder removed below
        ("H3e veto cfm top_ls<global_ls", lambda t: not (np.isfinite(t["cfm_ls_gap"]) and t["cfm_ls_gap"] < 0)),
        ("H4a keep spk BB_out_KC", lambda t: bool(t["spk_bb_out_kc"])),
        ("H4b veto spk BB_out_KC", lambda t: not bool(t["spk_bb_out_kc"])),
        ("ONLY spk OI↑>1.0% (diag)", lambda t: np.isfinite(t["spk_d2h_oi"]) and t["spk_d2h_oi"] > 0.01),
        ("ONLY spk P8h>1%&GLS<-2% (diag)", lambda t: np.isfinite(t["spk_d8h_p"]) and np.isfinite(t["spk_d8h_gls"]) and t["spk_d8h_p"] > 0.01 and t["spk_d8h_gls"] < -0.02),
        ("ONLY cfm no-BTC (diag)", lambda t: t["sym"] != "BTC"),
    ]
    for nm, fn in tests:
        if "placeholder" in nm or "H3d" in nm:
            continue
        sub = [t for t in all_tr if fn(t)]
        print(summarize(nm, sub, bd))


if __name__ == "__main__":
    run_spot_delta_suite()
    run_5y_suite()

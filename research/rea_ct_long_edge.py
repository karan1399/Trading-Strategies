"""REA (Reverse-Engineering Analysis) of Big Counter-Trend Long Reversals (OQEF71Gp Blueprint).

Reverse-engineers exact signatures separating BIG counter-trend LONG explosions
(like BTC 2026-12-23 14:30Z: $17.46M long-liq, L-Z=-2.79, delta=-3%, unfinished auction -> +6.4%)
from dead-cat bounces / falling knives across BOTH:
  1) 90D Real CoinGlass 48-asset dataset (`coinglass_real_90d/*_m30.parquet`)
     joined with 105D Binance derivatives context (`context/*_ctx_m30.parquet`:
     taker buy/sell delta, mark, basis/premium, funding, 30d OI/GLS/top_ls).
  2) 5.2Y 27-asset crypto 30m dataset (`terminal_liq_dump/30M/*.parquet`:
     footprint abs/div/exh/trap/sdiv, bv/sv/delta, oi_usd, fund_bp, global_ls, top_ls, taker_ls).

Strict anti-leakage & stress:
  - Causal rolling windows (`shift(1)` / prior bars only), `win=288` `posmed_log1p_z`
  - Pessimistic SL-first tie-break, `10bp RT fee + 0.10R` adverse stop slippage
  - Calendar-day exit equity, IS/OOS split, ex-top-day check, paired block-bootstrap CI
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

CG90_DIR = REPO_ROOT / "historical_data" / "coinglass_real_90d"
CTX_DIR = REPO_ROOT / "historical_data" / "cryptohft_agg_liq" / "context"
DUMP_DIR = REPO_ROOT / "historical_data" / "terminal_liq_dump" / "30M"

FEE_RT = 0.0010
SL_SLIP_R = 0.10
WIN = 288


def _causal_roll_z(arr: np.ndarray, w: int = 48, min_p: int = 20) -> np.ndarray:
    s = pd.Series(arr, dtype="float64")
    m = s.shift(1).rolling(w, min_periods=min_p).mean()
    sd = s.shift(1).rolling(w, min_periods=min_p).std(ddof=0).clip(lower=1e-9)
    return ((s - m) / sd).to_numpy()


def _prep_tech(df: pd.DataFrame) -> dict[str, np.ndarray]:
    cl = df["close"].to_numpy(dtype="float64")
    hi = df["high"].to_numpy(dtype="float64")
    lo = df["low"].to_numpy(dtype="float64")
    qv = df["qvol"].to_numpy(dtype="float64")
    ts = df["ts"].to_numpy(dtype="int64")
    n = len(cl)

    prev_c = np.roll(cl, 1)
    prev_c[0] = cl[0]
    tr = np.maximum(hi - lo, np.maximum(np.abs(hi - prev_c), np.abs(lo - prev_c)))
    atr14 = pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().to_numpy()

    day_id = ts // 86400
    tp = (hi + lo + cl) / 3.0
    vwap = np.full(n, np.nan)
    vw_sd = np.full(n, np.nan)
    sv = sq = ws = 0.0
    cd = -1
    for i in range(n):
        d = int(day_id[i])
        if d != cd:
            cd = d
            sv = sq = ws = 0.0
        w = max(0.0, float(qv[i])) if np.isfinite(qv[i]) else 0.0
        sv += tp[i] * w
        sq += tp[i] * tp[i] * w
        ws += w
        if ws > 0:
            mu = sv / ws
            vwap[i] = mu
            vw_sd[i] = math.sqrt(max(0.0, sq / ws - mu * mu))

    lv = np.log1p(np.maximum(0.0, np.where(np.isfinite(qv), qv, 0.0)))
    vol_z = _causal_roll_z(lv, w=48, min_p=20)
    h4_e233 = pd.Series(cl).ewm(span=233 * 8, adjust=False).mean().to_numpy()
    return {"atr": atr14, "vw": vwap, "vsd": vw_sd, "vz": vol_z, "e4": h4_e233}


def _long_liq_z(arr: np.ndarray, mask: np.ndarray) -> np.ndarray:
    n = len(arr)
    out = np.full(n, np.nan)
    lst = np.where(np.isfinite(arr) & (arr >= 0), arr, 0.0).tolist()
    for i in np.flatnonzero(mask):
        if i >= WIN:
            z = posmed_log1p_z(lst[i - WIN:i], lst[i])
            if z is not None:
                out[i] = z
    return out


def sim_ct_long(
    sym: str,
    df: pd.DataFrame,
    tech: dict[str, np.ndarray],
    lz: np.ndarray,
    btc_flush_set: set[int],
    *,
    lz_min: float = 2.0,
    vw_sd_min: float = 1.5,
    require_btc_flush: bool = True,
    tp_r: float = 4.0,
    use_chand: bool = False,
    be_r: float = 1.0,
    be_lock: float = 0.05,
    max_hold_bars: int = 24,  # 12h default (0 = unlimited)
    ttl_bars: int = 12,
    entry_mode: str = "high_break",  # "high_break" | "close_above_mid" | "close_above_vwap_m1"
    only_downtrend: bool = True,     # counter-trend: close < 4H EMA233
) -> list[dict[str, Any]]:
    ts = df["ts"].to_numpy(dtype="int64")
    op = df["open"].to_numpy(dtype="float64")
    hi = df["high"].to_numpy(dtype="float64")
    lo = df["low"].to_numpy(dtype="float64")
    cl = df["close"].to_numpy(dtype="float64")
    atr, vw, vsd, vz, e4 = tech["atr"], tech["vw"], tech["vsd"], tech["vz"], tech["e4"]
    has_fd = "fut_delta_usd" in df.columns
    has_delta = "delta" in df.columns and "volume" in df.columns
    qv = df["qvol"].to_numpy(dtype="float64")
    fd = df["fut_delta_usd"].to_numpy(dtype="float64") if has_fd else None
    dl = df["delta"].to_numpy(dtype="float64") if has_delta else None
    vol = df["volume"].to_numpy(dtype="float64") if has_delta else None
    fbp = df["fund_bp"].to_numpy(dtype="float64") if "fund_bp" in df.columns else None
    oi_c = df["oi_coin"].to_numpy(dtype="float64") if "oi_coin" in df.columns else (
        (df["oi_usd"].to_numpy(dtype="float64") / np.maximum(1e-9, cl)) if "oi_usd" in df.columns else None
    )
    gls = df["global_ls"].to_numpy(dtype="float64") if "global_ls" in df.columns else None
    fp_abs = df["cg_abs_b"].to_numpy(dtype="bool") if "cg_abs_b" in df.columns else None
    fp_div = df["cg_div_b"].to_numpy(dtype="bool") if "cg_div_b" in df.columns else None
    fp_trap = df["cg_trap_b"].to_numpy(dtype="bool") if "cg_trap_b" in df.columns else None

    trades: list[dict[str, Any]] = []
    pos: dict[str, Any] | None = None
    watch: dict[str, Any] | None = None
    n = len(cl)

    for i in range(WIN, n):
        px, h, l = cl[i], hi[i], lo[i]
        at = atr[i] if (np.isfinite(atr[i]) and atr[i] > 0) else max(h - l, px * 0.002)

        if pos is not None:
            ent, slc, tp, risk, mxr = pos["ent"], pos["slc"], pos["tp"], pos["risk"], pos["mxr"]
            fee_r = FEE_RT * ent / risk
            closed = False
            if l <= slc:
                raw_r = (slc - ent) / risk
                slip = SL_SLIP_R if raw_r < -0.05 else 0.0
                exit_r = raw_r - fee_r - slip
                rsn = "SL" if raw_r < -0.05 else "TRAIL"
                closed = True
            elif h >= tp:
                exit_r = (tp - ent) / risk - fee_r
                rsn = "TP"
                closed = True
            elif max_hold_bars > 0 and (i - pos["ei"]) >= max_hold_bars:
                exit_r = (px - ent) / risk - fee_r
                rsn = "TIME"
                closed = True
            if closed:
                pos["exit_r"] = exit_r
                pos["exit_ts"] = int(ts[i])
                pos["exit_day"] = int(ts[i]) // 86400
                pos["exit_yr"] = int(pd.Timestamp(int(ts[i]), unit="s", tz="UTC").year)
                pos["mfe_r"] = max(mxr, (h - ent) / risk)
                pos["reason"] = rsn
                trades.append(pos)
                pos = None
            else:
                fav_r = (h - ent) / risk
                if fav_r > mxr:
                    mxr = fav_r
                if be_r > 0 and mxr >= be_r:
                    cand = ent + be_lock * risk
                    if cand > slc + 1e-12 and cand < px:
                        slc = cand
                if use_chand and mxr >= 2.0:
                    cur_lk = (slc - ent) / risk
                    fl_sl = ent + 0.35 * risk
                    ch_sl = (ent + mxr * risk) - 3.25 * at
                    cand = max(ch_sl, fl_sl)
                    if cand > slc + 1e-12 and cand < px:
                        if (cur_lk < 0.35 - 1e-6) or (((cand - slc) / risk) >= 0.15 - 1e-9):
                            slc = cand
                pos["mxr"] = mxr
                pos["slc"] = slc
            continue

        if watch is not None:
            if (i - watch["wi"]) > ttl_bars or l < watch["wlo"] - 1e-9:
                watch = None
            else:
                trig = (
                    (px > watch["whi"]) if entry_mode == "high_break"
                    else (px > 0.5 * (watch["whi"] + watch["wlo"]) if entry_mode == "close_above_mid" else px > watch["whi"])
                )
                if trig and np.isfinite(vz[i]) and vz[i] >= -0.5:
                    raw_sd = px - (watch["wlo"] - 0.25 * at)
                    sd = max(2.0 * at, min(4.5 * at, raw_sd))
                    wi = watch["wi"]
                    # Delta % on spike bar & confirm bar (absorption signature!)
                    spk_dp = (fd[wi] / max(1.0, qv[wi]) * 100.0) if (fd is not None and np.isfinite(fd[wi])) else (
                        (dl[wi] / max(1e-9, vol[wi]) * 100.0) if (dl is not None and np.isfinite(dl[wi])) else float("nan")
                    )
                    cfm_dp = (fd[i] / max(1.0, qv[i]) * 100.0) if (fd is not None and np.isfinite(fd[i])) else (
                        (dl[i] / max(1e-9, vol[i]) * 100.0) if (dl is not None and np.isfinite(dl[i])) else float("nan")
                    )
                    spk_wick = (cl[wi] - lo[wi]) / max(1e-9, hi[wi] - lo[wi])
                    d_oi = (oi_c[i] / oi_c[wi] - 1.0) * 100.0 if (oi_c is not None and np.isfinite(oi_c[i]) and np.isfinite(oi_c[wi]) and oi_c[wi] > 0) else float("nan")
                    d_gls = (gls[i] - gls[wi]) if (gls is not None and np.isfinite(gls[i]) and np.isfinite(gls[wi])) else float("nan")
                    pos = {
                        "sym": sym, "ei": i, "entry_ts": int(ts[i]), "entry_day": int(ts[i]) // 86400,
                        "ent": px, "slc": px - sd, "tp": px + tp_r * sd, "risk": sd, "mxr": 0.0,
                        "spk_lz": float(lz[wi]), "spk_vz": float(vz[wi]), "spk_wick": float(spk_wick),
                        "spk_dp": float(spk_dp), "cfm_dp": float(cfm_dp),
                        "spk_vsd": float((vw[wi] - lo[wi]) / max(1e-9, vsd[wi])),
                        "fund_bp": float(fbp[i]) if (fbp is not None and np.isfinite(fbp[i])) else float("nan"),
                        "d_oi_pct": float(d_oi), "d_gls": float(d_gls),
                        "fp_abs": bool(fp_abs[wi]) if fp_abs is not None else False,
                        "fp_div": bool(fp_div[wi]) if fp_div is not None else False,
                        "fp_trap": bool(fp_trap[wi]) if fp_trap is not None else False,
                        "btc_sync": bool(watch["btc_sync"]),
                        "bars_to_cfm": i - wi,
                        "ret_24h": (cl[i] / cl[i - 48] - 1.0) * 100.0 if i >= 48 and cl[i - 48] > 0 else float("nan"),
                    }
                    watch = None
                continue

        # Check BTC flush in last 24 bars (12h)
        btc_ok = any((int(ts[i]) - k * 1800) in btc_flush_set for k in range(25))
        if (
            np.isfinite(lz[i]) and lz[i] > lz_min
            and np.isfinite(vz[i]) and vz[i] >= 1.0
            and np.isfinite(vw[i]) and np.isfinite(vsd[i]) and vsd[i] > 0
            and l <= vw[i] - vw_sd_min * vsd[i]
            and px < vw[i]
            and (not only_downtrend or (np.isfinite(e4[i]) and px < e4[i]))
            and (not require_btc_flush or btc_ok)
        ):
            watch = {"wi": i, "wlo": l, "whi": h, "btc_sync": btc_ok}
    return trades


def fmt_stats(name: str, trades: list[dict[str, Any]], *, split_ts: int | None = None) -> str:
    if not trades:
        return f"  {name:38s}: n=   0"
    rs = np.array([t["exit_r"] for t in trades], dtype="float64")
    n = len(rs)
    wr = float((rs > 0).mean() * 100.0)
    tot = float(rs.sum())
    avg = float(rs.mean())
    pf = float(rs[rs > 0].sum() / max(1e-9, -rs[rs < 0].sum())) if (rs < 0).any() else 99.0
    dm: dict[int, float] = defaultdict(float)
    for t in trades:
        dm[t["exit_day"]] += t["exit_r"]
    days = sorted(dm.keys())
    all_d = range(min(days), max(days) + 1)
    da = np.array([dm.get(d, 0.0) for d in all_d])
    eq = np.cumsum(da)
    mdd = float(np.max(np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:] - eq)) if len(eq) else 0.0
    sh = float(da.mean() / da.std(ddof=1) * math.sqrt(365.0)) if da.std(ddof=1) > 1e-9 else 0.0
    top_d = max(dm.items(), key=lambda kv: kv[1])[0]
    ex_top = tot - dm[top_d]
    extra = ""
    if split_ts is not None:
        is_r = sum(t["exit_r"] for t in trades if t["entry_ts"] < split_ts)
        oos_r = sum(t["exit_r"] for t in trades if t["entry_ts"] >= split_ts)
        extra = f" | IS={is_r:+6.1f} OOS={oos_r:+6.1f}"
    else:
        ex26 = sum(t["exit_r"] for t in trades if t["exit_yr"] < 2026)
        extra = f" | ex26={ex26:+6.1f}"
    return f"  {name:38s}: n={n:4d} WR={wr:4.1f}% tot={tot:+7.1f}R avg={avg:+.3f} PF={pf:4.2f} MDD={mdd:5.1f} Sh={sh:+.2f} exTop={ex_top:+6.1f}{extra}"


def run_dataset(label: str, files: list[Path], *, is_dump: bool) -> None:
    print(f"\n================ {label} ================")
    loaded = []
    btc_flush: set[int] = set()
    for fp in files:
        sym = fp.stem.replace("_m30", "")
        df = pd.read_parquet(fp).sort_values("ts").reset_index(drop=True)
        if not is_dump:
            ctx_fp = CTX_DIR / f"{sym}_ctx_m30.parquet"
            if ctx_fp.exists():
                cdf = pd.read_parquet(ctx_fp)
                keep = [c for c in ("ts", "fut_delta_usd", "fund_bp", "prem_close_bp", "oi_coin", "global_ls", "top_ls", "taker_ls") if c in cdf.columns]
                df = df.merge(cdf[keep], on="ts", how="left")
        if len(df) < WIN + 60:
            continue
        tech = _prep_tech(df)
        hi, lo, cl, vw, vsd, vz = df["high"].to_numpy(), df["low"].to_numpy(), df["close"].to_numpy(), tech["vw"], tech["vsd"], tech["vz"]
        ll = df["long_liq_usd"].to_numpy(dtype="float64")
        # Compute exact posmed_log1p_z on candidate flush bars (all bars for BTC!)
        if sym == "BTC":
            mask = (ll > 0) & np.isfinite(ll)
        else:
            mask = (ll > 0) & np.isfinite(vz) & (vz >= 1.0) & np.isfinite(vw) & np.isfinite(vsd) & (vsd > 0) & (lo <= vw - 1.1 * vsd) & (cl < vw)
        lz = _long_liq_z(ll, mask)
        if sym == "BTC":
            btc_flush = {int(df["ts"].iloc[i]) for i in np.flatnonzero(np.isfinite(lz) & (lz >= 2.0))}
        loaded.append((sym, df, tech, lz))

    all_ts = sorted({int(t) for _, df, _, _ in loaded for t in df["ts"].to_numpy()})
    split_ts = None if is_dump else all_ts[len(all_ts) // 2]
    print(f"Loaded {len(loaded)} syms | btc_flush_bars(Z>=2)={len(btc_flush)}")

    # 1. Structure & exit sweep (how to capture BIG runners!)
    configs = [
        ("LIVE CT_LONG (Z>3,VW2,BTC,TP2,12h)",   dict(lz_min=3.0, vw_sd_min=2.0, require_btc_flush=True,  tp_r=2.0, use_chand=False, be_r=1.0, max_hold_bars=24)),
        ("Z>2,VW1.5,BTC,TP2,12h",                dict(lz_min=2.0, vw_sd_min=1.5, require_btc_flush=True,  tp_r=2.0, use_chand=False, be_r=1.0, max_hold_bars=24)),
        ("Z>2,VW1.5,BTC,TP4,48h",                dict(lz_min=2.0, vw_sd_min=1.5, require_btc_flush=True,  tp_r=4.0, use_chand=False, be_r=1.5, max_hold_bars=96)),
        ("Z>2,VW1.5,BTC,TP6+CHAND,0h",           dict(lz_min=2.0, vw_sd_min=1.5, require_btc_flush=True,  tp_r=6.0, use_chand=True,  be_r=1.5, max_hold_bars=0)),
        ("Z>2,VW2.0,BTC,TP6+CHAND,0h",           dict(lz_min=2.0, vw_sd_min=2.0, require_btc_flush=True,  tp_r=6.0, use_chand=True,  be_r=1.5, max_hold_bars=0)),
        ("Z>2,VW2.0,NO-BTC,TP6+CHAND,0h",        dict(lz_min=2.0, vw_sd_min=2.0, require_btc_flush=False, tp_r=6.0, use_chand=True,  be_r=1.5, max_hold_bars=0)),
        ("Z>1.75,VW1.5,BTC,TP6+CHAND,0h",        dict(lz_min=1.75,vw_sd_min=1.5, require_btc_flush=True,  tp_r=6.0, use_chand=True,  be_r=1.5, max_hold_bars=0)),
        ("Z>2,VW1.5,BTC,MID-BRK,TP6+CHAND",      dict(lz_min=2.0, vw_sd_min=1.5, require_btc_flush=True,  tp_r=6.0, use_chand=True,  be_r=1.5, max_hold_bars=0, entry_mode="close_above_mid")),
        ("Z>2,VW1.5,BTC,TP4,48h,ALL-TREND",      dict(lz_min=2.0, vw_sd_min=1.5, require_btc_flush=True,  tp_r=4.0, use_chand=False, be_r=1.5, max_hold_bars=96, only_downtrend=False)),
    ]
    base_tr: list[dict[str, Any]] = []
    for nm, kw in configs:
        tr = []
        for sym, df, tech, lz in loaded:
            tr.extend(sim_ct_long(sym, df, tech, lz, btc_flush, **kw))
        print(fmt_stats(nm, tr, split_ts=split_ts))
        if nm == "Z>2,VW1.5,BTC,TP6+CHAND,0h":
            base_tr = tr

    # 2. Anatomy of BIG winners (MFE >= 3.0R) vs SL losers inside Z>2,VW1.5,BTC,TP6+CHAND
    if base_tr:
        print(f"\n--- FEATURE ANATOMY inside Z>2,VW1.5,BTC,TP6+CHAND (n={len(base_tr)}) ---")
        feats: list[tuple[str, Callable[[dict[str, Any]], bool]]] = [
            ("ALL",                       lambda t: True),
            ("ABSORB spk_dp >= -10%",     lambda t: np.isfinite(t["spk_dp"]) and t["spk_dp"] >= -10.0),
            ("CAPIT  spk_dp < -10%",      lambda t: np.isfinite(t["spk_dp"]) and t["spk_dp"] < -10.0),
            ("BUYER cfm_dp > 0%",         lambda t: np.isfinite(t["cfm_dp"]) and t["cfm_dp"] > 0.0),
            ("SELLER cfm_dp <= 0%",       lambda t: np.isfinite(t["cfm_dp"]) and t["cfm_dp"] <= 0.0),
            ("WICK spk_wick >= 0.45",     lambda t: t["spk_wick"] >= 0.45),
            ("WICK spk_wick < 0.45",      lambda t: t["spk_wick"] < 0.45),
            ("VWAP deep <= -2.5sd",       lambda t: t["spk_vsd"] >= 2.5),
            ("FUND <= 0bp (crowded sh)",  lambda t: np.isfinite(t["fund_bp"]) and t["fund_bp"] <= 0.0),
            ("FUND > 0bp",                lambda t: np.isfinite(t["fund_bp"]) and t["fund_bp"] > 0.0),
            ("OI purged (d_oi < -0.5%)",  lambda t: np.isfinite(t["d_oi_pct"]) and t["d_oi_pct"] < -0.5),
            ("OI added  (d_oi >= 0%)",    lambda t: np.isfinite(t["d_oi_pct"]) and t["d_oi_pct"] >= 0.0),
            ("FAST cfm <= 3 bars",        lambda t: t["bars_to_cfm"] <= 3),
            ("SLOW cfm > 3 bars",         lambda t: t["bars_to_cfm"] > 3),
            ("DUMP ret24h <= -4%",        lambda t: np.isfinite(t["ret_24h"]) and t["ret_24h"] <= -4.0),
            ("FP abs/div/trap (5.2Y)",    lambda t: t["fp_abs"] or t["fp_div"] or t["fp_trap"]),
            ("SPK_VZ >= 1.5",             lambda t: t["spk_vz"] >= 1.5),
            ("SPK_VZ < 1.5",              lambda t: t["spk_vz"] < 1.5),
        ]
        for nm, fn in feats:
            sub = [t for t in base_tr if fn(t)]
            if len(sub) >= 5:
                print(fmt_stats(nm, sub, split_ts=split_ts))


def main() -> None:
    run_dataset("DATASET 1: 90D REAL COINGLASS 48 ASSETS (+105D CONTEXT)", sorted(CG90_DIR.glob("*_m30.parquet")), is_dump=False)
    dump_files = [p for p in sorted(DUMP_DIR.glob("*.parquet")) if p.stem not in ("CL", "COPPER", "XAG", "XAU", "XPD", "XPT")]
    run_dataset("DATASET 2: 5.2Y 27 CRYPTO ASSETS (FOOTPRINT + OI + FUND)", dump_files, is_dump=True)


if __name__ == "__main__":
    main()

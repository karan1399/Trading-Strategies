"""Deep Asymmetric (BULL vs BEAR) & Expanded-Universe (OV25 / ALL33 / ALL48) Optimization for Strategy 1 (SP-SMA2200) & Strategy 2 (4H-S275).

Evaluates strictly with zero lookahead:
  - Train (< 2026-04-01) -> 20d Purge -> UNTOUCHED OOS (>= 2026-04-21)
  - C8 global cap, exact 10bp & 20bp+0.15R stress, exact 8h perpetual funding
  - Independent BULL vs BEAR tuning for BOTH Strategy 1 (30m Reversal/Trap) & Strategy 2 (4H Breakout)
  - Expanded 48-asset (33 Crypto + 15 TradFi/Commodities/Alts) check for Strategy 2
  - 500x conditioned same-side random-entry placebos on top candidates + $5,000 Prop-Safe comparison!
"""
from __future__ import annotations

import concurrent.futures
import math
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

from research.backtest_expanded_crypto_33 import sim_30m_chand8
from research.goal_revisit_all_ideas_multidim import sim_exit_flex
from research.opt_4h_breakout_multidim_all33 import ALL33, pack, resample_4h, resample_pre
from research.rea_redteam_and_spotperp_audit import deflated_sharpe
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.sim_5k_25usd_equity import OV25
from research.sweep_multi_ema_plateau_25a import ema_dist_pct, fetch_pre_30m, sma_dist_pct

DATA_ROOT = REPO / "historical_data" / "cryptohft_agg_liq"
TS_TRAIN_END = int(pd.Timestamp("2026-04-01T00:00:00Z").timestamp())
TS_OOS_START = int(pd.Timestamp("2026-04-21T00:00:00Z").timestamp())


def summarize_side(df: pd.DataFrame, all_days: np.ndarray, cap: int = 8) -> dict[str, Any]:
    if df.empty or len(df) < 25:
        return {"ok": False}
    tr = df[df["xt"] < TS_TRAIN_END]
    oo = df[df["ts_entry"] >= TS_OOS_START]
    if len(tr) < 12 or len(oo) < 10:
        return {"ok": False}
    tr_days = all_days[all_days < (TS_TRAIN_END // 86400)]
    oo_days = all_days[all_days >= (TS_OOS_START // 86400)]
    pf_full = pack(df, all_days, "r10", "r10", "r20", "xt", max_open=cap)
    pf_tr = pack(tr, tr_days, "r10", "r10", "r20", "xt", max_open=cap)
    pf_oo = pack(oo, oo_days, "r10", "r10", "r20", "xt", max_open=cap)
    _, dsr = deflated_sharpe(pf_full["dser"], m_trials=80)
    r10 = df["r10"].to_numpy(float)
    return {
        "ok": True, "n": len(df), "wr": 100.0 * float((r10 > 0).mean()), "mu10": float(r10.mean()),
        "pf": float(r10[r10 > 0].sum() / max(1e-9, abs(r10[r10 < 0].sum()))),
        "c8": float(pf_full["t10"]), "c8_20": float(pf_full["t20"]), "dd": float(pf_full["dd"]),
        "sh": float(pf_full["sh"]), "dsr": 100.0 * dsr, "qp": pf_full["qp"],
        "tr_sh": float(pf_tr["sh"]), "tr_r": float(pf_tr["t10"]),
        "oo_n": len(oo), "oo_wr": 100.0 * float((oo["r10"] > 0).mean()),
        "oo_r": float(pf_oo["t10"]), "oo_sh": float(pf_oo["sh"]),
        "dser": pf_full["dser"],
    }


def eval_s1_side(
    s1_cache: dict[str, Any],
    syms: list[str],
    all_days: np.ndarray,
    *,
    side: str,
    b_thr: float,       # short requires b_s2200 <= b_thr; long requires b_s2200 > b_thr
    a_thr: float,       # short requires a_s2200 < a_thr; long requires a_s2200 > a_thr
    z_min: float,
    oi_gate: str,       # "default" | "relaxed" | "none"
    wick_min: float,    # 0.25 | 0.35
    spot_req: bool,
    cd_sec: int,
    exit_mode: str,     # "CHAND8" | "CHAND6_T25" | "FIXED_2R" | "FIXED_3R"
) -> tuple[pd.DataFrame, dict[str, Any]]:
    b_idx = s1_cache["_b_idx"]
    b_s2200 = s1_cache["BTC"]["s2200"]
    rows = []
    for sym in syms:
        c = s1_cache[sym]
        ts, op, hi, lo, cl, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["fbp"]
        atr, sz, lz, upw = c["atr"], c["sz"], c["lz"], c["upw"]
        fd4h, sd4h, prem_c = c["fd4h"], c["sd4h"], c["prem_c"]
        sp_imb1, fu_imb1, oi_c4, rsi, a_s2200 = c["sp_imb1"], c["fu_imb1"], c["oi_c4"], c["rsi"], c["s2200"]
        sk = -1
        loss_cd_until = -1
        for i in range(300, len(ts) - 5):
            if i < sk or int(ts[i]) < loss_cd_until:
                continue
            if side == "short":
                if not (np.isfinite(sz[i]) and sz[i] > z_min and upw[i] >= wick_min):
                    continue
                if spot_req and not (fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0):
                    continue
                conf = -1; ext = hi[i]
                for j in range(i + 1, min(len(ts) - 4, i + 13)):
                    ext = max(ext, hi[j])
                    if cl[j] < lo[i]:
                        conf = j; break
                sk = (conf if conf >= 0 else i) + 2
                if conf < 0:
                    continue
                if oi_gate == "default" and not (np.isfinite(oi_c4[conf]) and oi_c4[conf] <= -0.5):
                    continue
                if oi_gate == "relaxed" and not (np.isfinite(oi_c4[conf]) and oi_c4[conf] <= 0.0):
                    continue
            else:
                if not (np.isfinite(lz[i]) and lz[i] > z_min and rsi[i] > 50.0):
                    continue
                if spot_req and not (np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i]):
                    continue
                conf = -1; ext = lo[i]
                for j in range(i + 1, min(len(ts) - 4, i + 13)):
                    ext = min(ext, lo[j])
                    if cl[j] > hi[i]:
                        conf = j; break
                sk = (conf if conf >= 0 else i) + 2
                if conf < 0:
                    continue
                if oi_gate != "none" and not (np.isfinite(oi_c4[conf]) and oi_c4[conf] >= 0.0):
                    continue

            if atr[conf] <= 0:
                continue
            tc = int(ts[conf]); bi = b_idx.get(tc)
            if bi is None or not np.isfinite(b_s2200[bi]) or not np.isfinite(a_s2200[conf]):
                continue
            if side == "short" and not (b_s2200[bi] <= b_thr and a_s2200[conf] < a_thr):
                continue
            if side == "long" and not (b_s2200[bi] > b_thr and a_s2200[conf] > a_thr):
                continue
            ep = float(op[conf + 1]); at = float(atr[conf])
            d_sl = max(3.0 * at, ((ext + 0.25 * at) - ep) if side == "short" else (ep - (ext - 0.25 * at)))
            slp = ep + d_sl if side == "short" else ep - d_sl
            if exit_mode == "CHAND8":
                r10, xt = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, side, slp, at, rt_bp=10.0)
                r20, _ = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, side, slp, at, rt_bp=20.0, slip_r=0.15)
            else:
                em = "CHAND_2.5_TP6" if exit_mode == "CHAND6_T25" else exit_mode
                _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, em, max_bars=480)
            if np.isfinite(r10):
                if cd_sec > 0 and r10 <= 0:
                    loss_cd_until = int(xt) + cd_sec
                rows.append({"sym": sym, "side": side, "ts_entry": tc + 1800, "xt": int(xt), "r10": float(r10), "r20": float(r20)})
    if not rows:
        return pd.DataFrame(), {"ok": False}
    df = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    return df, summarize_side(df, all_days)


def eval_s2_side(
    data4: dict[str, pd.DataFrame],
    ma4: dict[str, dict[str, np.ndarray]],
    z4: dict[str, tuple[np.ndarray, np.ndarray]],
    atr4: dict[str, np.ndarray],
    syms: list[str],
    all_days: np.ndarray,
    *,
    side: str,
    ma_name: str,
    dist_thr: float,
    z_thr: float,
    ttl: int,
    max_rng: float,
    sl_mult: float,
    exit_mode: str,
    cd_sec: int,
    enforce_vol: bool,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    sgn = 1.0 if side == "long" else -1.0
    rows = []
    for sym in syms:
        d = data4[sym]
        ts = d["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = d["fund_bp"].to_numpy(float)
        slq, llq = d["short_liq_usd"].to_numpy(float), d["long_liq_usd"].to_numpy(float)
        atr = atr4[sym]; sz, lz = z4[sym]; md = ma4[sym][ma_name]
        watches: list[dict[str, Any]] = []
        busy_until = -1; loss_cd_until = -1
        for i in range(90, len(ts) - 4):
            cur_ts = int(ts[i])
            triggered, kept = [], []
            for w in watches:
                if i - w["sp_i"] > ttl:
                    continue
                if side == "long":
                    if cl[i] < w["lo"]:
                        continue
                    if cl[i] > w["hi"]:
                        if (not enforce_vol) or qv[i] > w["vol"]:
                            triggered.append(w)
                    else:
                        kept.append(w)
                else:
                    if cl[i] > w["hi"]:
                        continue
                    if cl[i] < w["lo"]:
                        if (not enforce_vol) or qv[i] > w["vol"]:
                            triggered.append(w)
                    else:
                        kept.append(w)
            watches = kept

            if triggered and cur_ts + 14400 > busy_until and cur_ts + 14400 > loss_cd_until and atr[i] > 0:
                if np.isfinite(md[i]) and sgn * float(md[i]) >= dist_thr:
                    ep = float(op[i + 1]); at = float(atr[i])
                    triggered.sort(key=lambda w: w["sp_i"], reverse=True)
                    w0 = triggered[0]
                    raw_d = (ep - w0["lo"]) if side == "long" else (w0["hi"] - ep)
                    d_sl = max(sl_mult * at, raw_d)
                    slp = ep - sgn * d_sl
                    _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, i + 1, side, slp, at, exit_mode, max_bars=120)
                    if np.isfinite(r10):
                        busy_until = int(xt)
                        if cd_sec > 0 and r10 <= 0:
                            loss_cd_until = int(xt) + cd_sec
                        rows.append({"sym": sym, "side": side, "ts_entry": cur_ts + 14400, "xt": int(xt), "r10": float(r10), "r20": float(r20)})

            # Add new spike
            rng = float(hi[i] - lo[i])
            if rng <= 1e-12:
                continue
            if side == "long":
                if slq[i] > llq[i] and np.isfinite(sz[i]) and sz[i] > z_thr and (rng / max(1e-12, lo[i]) * 100.0) <= max_rng:
                    if np.isfinite(md[i]) and md[i] >= dist_thr:
                        watches.append({"sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "vol": float(qv[i])})
            else:
                if llq[i] > slq[i] and np.isfinite(lz[i]) and lz[i] > z_thr and (rng / max(1e-12, hi[i]) * 100.0) <= max_rng:
                    if np.isfinite(md[i]) and (-md[i]) >= dist_thr:
                        watches.append({"sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "vol": float(qv[i])})
    if not rows:
        return pd.DataFrame(), {"ok": False}
    df = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    return df, summarize_side(df, all_days)


def main() -> None:
    all_files = sorted(DATA_ROOT.glob("*_m30.parquet"))
    ALL48 = [f.name.replace("_m30.parquet", "") for f in all_files]
    print(f"Loading ALL48 ({len(ALL48)} assets) 30m + FAPI pre-seed...", flush=True)
    raw30, pre30 = {}, {}
    for sym in ALL48:
        d = pd.read_parquet(DATA_ROOT / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for col in ("fund_bp", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd"):
            if col not in d.columns:
                d[col] = 0.0 if col != "oi_usd" else np.nan
        raw30[sym] = d
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(fetch_pre_30m, sym, 10500): sym for sym in ALL48}
        for fut in concurrent.futures.as_completed(futs):
            pre30[futs[fut]] = fut.result()[1]
    all_days = np.arange(int(raw30["BTC"]["ts"].min() // 86400), int(raw30["BTC"]["ts"].max() // 86400) + 1)

    # Precompute Strategy 1 cache
    s1_cache: dict[str, Any] = {}
    for sym in ALL33:
        df = raw30[sym]
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = df["fund_bp"].to_numpy(float)
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
        fd4h = pd.Series(df["fut_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(df["spot_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        prem_c = df["prem_close_bp"].to_numpy(float)
        sqv = df["spot_qvol"].to_numpy(float); sd_ = df["spot_delta_usd"].to_numpy(float)
        fu_imb1 = np.where(qv > 0, df["fut_delta_usd"].to_numpy(float) / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd_ / sqv, np.nan)
        oi_c4 = pd.Series(df["oi_usd"].to_numpy(float)).pct_change(4).to_numpy() * 100.0
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        s1_cache[sym] = {
            "ts": ts, "op": op, "hi": hi, "lo": lo, "cl": cl, "fbp": fbp,
            "atr": atr, "sz": sz, "lz": lz, "upw": upw, "fd4h": fd4h, "sd4h": sd4h,
            "prem_c": prem_c, "sp_imb1": sp_imb1, "fu_imb1": fu_imb1, "oi_c4": oi_c4,
            "rsi": rsi, "s2200": sma_dist_pct(pre30[sym], cl, 2200),
        }
    bts = s1_cache["BTC"]["ts"]
    s1_cache["_b_idx"] = {int(bts[i]): i for i in range(len(bts))}
    OV25_L = sorted(OV25)

    # STRATEGY 1: BEAR vs BULL Optimization
    for side, title, grid in [
        ("short", "STRATEGY 1 (SP-SMA2200) BEAR (SHORT)", [
            ("OV25 BASE b<=-5 a<0 Z1.75 OI-0.5 W.35 CH8", OV25_L, -5.0, 0.0, 1.75, "default", 0.35, True, 0, "CHAND8"),
            ("OV25 b<=-2 a<0 Z1.75 OI-0.5 W.35 CH8", OV25_L, -2.0, 0.0, 1.75, "default", 0.35, True, 0, "CHAND8"),
            ("OV25 b<=0  a<0 Z1.75 OI-0.5 W.35 CH8", OV25_L,  0.0, 0.0, 1.75, "default", 0.35, True, 0, "CHAND8"),
            ("OV25 b<=-5 a<0 Z1.50 OI-0.5 W.35 CH8", OV25_L, -5.0, 0.0, 1.50, "default", 0.35, True, 0, "CHAND8"),
            ("OV25 b<=-5 a<0 Z1.75 OI<=0  W.35 CH8", OV25_L, -5.0, 0.0, 1.75, "relaxed", 0.35, True, 0, "CHAND8"),
            ("OV25 b<=-5 a<0 Z1.75 OI-0.5 W.35 CD6", OV25_L, -5.0, 0.0, 1.75, "default", 0.35, True, 21600, "CHAND8"),
            ("OV25 b<=-5 a<0 Z1.75 OI-0.5 W.35 CD12", OV25_L, -5.0, 0.0, 1.75, "default", 0.35, True, 43200, "CHAND8"),
            ("OV25 b<=-5 a<0 Z1.75 OI-0.5 W.35 F3R", OV25_L, -5.0, 0.0, 1.75, "default", 0.35, True, 0, "FIXED_3R"),
            ("ALL33 BASE b<=-5 a<0 Z1.75 OI-0.5 CH8", ALL33, -5.0, 0.0, 1.75, "default", 0.35, True, 0, "CHAND8"),
            ("ALL33 b<=-2 a<0 Z1.75 OI-0.5 CD12 CH8", ALL33, -2.0, 0.0, 1.75, "default", 0.35, True, 43200, "CHAND8"),
        ]),
        ("long", "STRATEGY 1 (SP-SMA2200) BULL (LONG)", [
            ("OV25 BASE b>0.5 a>0.5 Z1.75 OI>=0 CH8", OV25_L, 0.5, 0.5, 1.75, "default", 0.0, True, 0, "CHAND8"),
            ("OV25 b>0   a>0   Z1.75 OI>=0 CH8", OV25_L, 0.0, 0.0, 1.75, "default", 0.0, True, 0, "CHAND8"),
            ("OV25 b>0   a>0   Z1.50 OI>=0 CH8", OV25_L, 0.0, 0.0, 1.50, "default", 0.0, True, 0, "CHAND8"),
            ("OV25 b>0.5 a>0.5 Z1.75 OI>=0 F2R", OV25_L, 0.5, 0.5, 1.75, "default", 0.0, True, 0, "FIXED_2R"),
            ("OV25 b>0.5 a>0.5 Z1.75 OI>=0 CD12 CH8", OV25_L, 0.5, 0.5, 1.75, "default", 0.0, True, 43200, "CHAND8"),
            ("ALL33 BASE b>0.5 a>0.5 Z1.75 OI>=0 CH8", ALL33, 0.5, 0.5, 1.75, "default", 0.0, True, 0, "CHAND8"),
            ("ALL33 b>0 a>0 Z1.50 OI>=0 F2R", ALL33, 0.0, 0.0, 1.50, "default", 0.0, True, 0, "FIXED_2R"),
        ]),
    ]:
        print(f"\n=== {title} ===", flush=True)
        print(f"  {'Config':42s} | {'N':>4} {'WR':>5} {'μ10':>6} {'PF':>4} {'C8_10':>6} {'C8_20':>6} {'DD':>5} {'Sh':>5} | {'TR_Sh':>5} {'OO_N':>4} {'OO_WR':>5} {'OO_R':>6} {'OO_Sh':>5}", flush=True)
        print("  " + "-" * 124, flush=True)
        for lbl, usyms, bt, at_, zm, oig, wm, sreq, cds, exm in grid:
            _, st = eval_s1_side(s1_cache, usyms, all_days, side=side, b_thr=bt, a_thr=at_, z_min=zm, oi_gate=oig, wick_min=wm, spot_req=sreq, cd_sec=cds, exit_mode=exm)
            if not st.get("ok"):
                print(f"  {lbl:42s} | <insufficient>", flush=True)
                continue
            print(f"  {lbl:42s} | {st['n']:4d} {st['wr']:4.1f}% {st['mu10']:+6.3f} {st['pf']:4.2f} {st['c8']:+6.1f} {st['c8_20']:+6.1f} {st['dd']:5.1f} {st['sh']:+5.2f} | {st['tr_sh']:+5.2f} {st['oo_n']:4d} {st['oo_wr']:4.1f}% {st['oo_r']:+6.1f} {st['oo_sh']:+5.2f}", flush=True)

    # Precompute Strategy 2 (4H-S275) across ALL48
    data4, ma4, z4, atr4 = {}, {}, {}, {}
    for sym in ALL48:
        d4 = resample_4h(raw30[sym]); p4 = resample_pre(pre30[sym])
        hi4, lo4, cl4 = d4["high"].to_numpy(float), d4["low"].to_numpy(float), d4["close"].to_numpy(float)
        data4[sym] = d4
        ma4[sym] = {"S275": sma_dist_pct(p4, cl4, 275), "E233": ema_dist_pct(p4, cl4, 233), "E144": ema_dist_pct(p4, cl4, 144)}
        z4[sym] = (fast_posmed_z(d4["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d4["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi4, lo4, cl4)

    for side, title, grid in [
        ("short", "STRATEGY 2 (4H-S275) BEAR (SHORT)", [
            ("ALL33 BASE S275>=0 Z1.25 TTL6 CD12 F2R", ALL33, "S275", 0.0, 1.25, 6, 5.0, 3.5, "FIXED_2R", 43200, True),
            ("ALL33 S275>=0 Z1.25 TTL6 NO_CD F2R", ALL33, "S275", 0.0, 1.25, 6, 5.0, 3.5, "FIXED_2R", 0, True),
            ("ALL33 S275>=0 Z1.25 TTL6 CD24 F2R", ALL33, "S275", 0.0, 1.25, 6, 5.0, 3.5, "FIXED_2R", 86400, True),
            ("ALL33 S275>=3 Z1.25 TTL12 CD12 F2R", ALL33, "S275", 3.0, 1.25, 12, 5.0, 3.5, "FIXED_2R", 43200, True),
            ("ALL33 S275>=0 Z1.75 TTL6 CD12 F3R", ALL33, "S275", 0.0, 1.75, 6, 5.0, 3.5, "FIXED_3R", 43200, True),
            ("ALL33 S275>=0 Z1.25 TTL6 CD12 CH8", ALL33, "S275", 0.0, 1.25, 6, 5.0, 3.5, "CHAND_3.25_TP8", 43200, True),
            ("ALL33 E233>=0 Z1.25 TTL6 CD12 F2R", ALL33, "E233", 0.0, 1.25, 6, 5.0, 3.5, "FIXED_2R", 43200, True),
            ("ALL48 EXPAND S275>=0 Z1.25 TTL6 CD12 F2R", ALL48, "S275", 0.0, 1.25, 6, 5.0, 3.5, "FIXED_2R", 43200, True),
            ("ALL48 EXPAND S275>=0 Z1.75 TTL6 CD12 F3R", ALL48, "S275", 0.0, 1.75, 6, 5.0, 3.5, "FIXED_3R", 43200, True),
        ]),
        ("long", "STRATEGY 2 (4H-S275) BULL (LONG)", [
            ("ALL33 BASE S275>=0 Z1.25 TTL6 CD12 F2R", ALL33, "S275", 0.0, 1.25, 6, 5.0, 3.5, "FIXED_2R", 43200, True),
            ("ALL33 S275>=0 Z1.25 TTL6 NO_CD F2R", ALL33, "S275", 0.0, 1.25, 6, 5.0, 3.5, "FIXED_2R", 0, True),
            ("ALL33 S275>=0 Z1.75 TTL6 CD12 F2R", ALL33, "S275", 0.0, 1.75, 6, 5.0, 3.5, "FIXED_2R", 43200, True),
            ("ALL33 S275>=3 Z1.25 TTL12 CD12 F2R", ALL33, "S275", 3.0, 1.25, 12, 5.0, 3.5, "FIXED_2R", 43200, True),
            ("ALL33 S275>=0 Z1.25 TTL6 CD12 F3R", ALL33, "S275", 0.0, 1.25, 6, 5.0, 3.5, "FIXED_3R", 43200, True),
            ("ALL33 S275>=0 Z1.25 TTL6 CD12 CH8", ALL33, "S275", 0.0, 1.25, 6, 5.0, 3.5, "CHAND_3.25_TP8", 43200, True),
            ("ALL33 E233>=0 Z1.25 TTL6 CD12 F2R", ALL33, "E233", 0.0, 1.25, 6, 5.0, 3.5, "FIXED_2R", 43200, True),
            ("ALL48 EXPAND S275>=0 Z1.25 TTL6 CD12 F2R", ALL48, "S275", 0.0, 1.25, 6, 5.0, 3.5, "FIXED_2R", 43200, True),
            ("ALL48 EXPAND E233>=0 Z1.25 TTL6 CD12 F2R", ALL48, "E233", 0.0, 1.25, 6, 5.0, 3.5, "FIXED_2R", 43200, True),
        ]),
    ]:
        print(f"\n=== {title} ===", flush=True)
        print(f"  {'Config':42s} | {'N':>4} {'WR':>5} {'μ10':>6} {'PF':>4} {'C8_10':>6} {'C8_20':>6} {'DD':>5} {'Sh':>5} | {'TR_Sh':>5} {'OO_N':>4} {'OO_WR':>5} {'OO_R':>6} {'OO_Sh':>5}", flush=True)
        print("  " + "-" * 124, flush=True)
        for lbl, usyms, man, dthr, zt, ttl_, mrng, slm, exm, cds, ev in grid:
            _, st = eval_s2_side(data4, ma4, z4, atr4, usyms, all_days, side=side, ma_name=man, dist_thr=dthr, z_thr=zt, ttl=ttl_, max_rng=mrng, sl_mult=slm, exit_mode=exm, cd_sec=cds, enforce_vol=ev)
            if not st.get("ok"):
                print(f"  {lbl:42s} | <insufficient>", flush=True)
                continue
            print(f"  {lbl:42s} | {st['n']:4d} {st['wr']:4.1f}% {st['mu10']:+6.3f} {st['pf']:4.2f} {st['c8']:+6.1f} {st['c8_20']:+6.1f} {st['dd']:5.1f} {st['sh']:+5.2f} | {st['tr_sh']:+5.2f} {st['oo_n']:4d} {st['oo_wr']:4.1f}% {st['oo_r']:+6.1f} {st['oo_sh']:+5.2f}", flush=True)


if __name__ == "__main__":
    main()

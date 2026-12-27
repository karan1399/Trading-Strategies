"""End-to-End Multi-Class Optimization of Strategies 1..4 on CryptoHFT+Binance Multi-TF Store.

Evaluates ALL 4 core strategies across CRYPTO, COMMODITY, INDEX_EQUITY (and FOREX if available),
testing BULL (LONG) vs BEAR (SHORT) separately on the continuous active S3 liquidation window:
  - Strategy 1 (SP-SMA2200): 30M Reversal/Trap (SMA2200 / EMA233, CD0/CD12, SpotReq vs NoSpot for TradFi)
  - Strategy 2 (4H-S275):    4H Trend Breakout (SMA275/EMA233/EMA89, V1/V0, Z1.25/1.5/1.75, CD0/CD12, 2R/3R)
  - Strategy 3 (4H-W9B):     4H Filtered VWAP-Band Breakout (EMA233/SMA275, VWAP bands, OI1d<0 & BF7>=0)
  - Strategy 4 (6H-W9B):     6H (resampled from 1H) Filtered VWAP-Band Breakout (EMA144/EMA233/SMA183)

Also logs per-class breakdowns (CRYPTO, COMMODITY, INDEX_EQUITY) and 10bp / 20bp+0.15R cost stress.
"""
from __future__ import annotations

import concurrent.futures
import json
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
from research.goal_revisit_all_ideas_multidim import compute_weekly_vwap_z, sim_exit_flex
from research.opt_4h_breakout_multidim_all33 import ALL33
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.rea_vwap_sd_liq_breakout_360 import compute_utc_vwap_z
from research.sim_5k_25usd_equity import OV25

DATA_ROOT = REPO / "historical_data" / "cryptohft_agg_liq"
UNI_PATH = DATA_ROOT / "universe.json"


def _dist_sma(cl: np.ndarray, span: int) -> np.ndarray:
    s = pd.Series(cl).rolling(span, min_periods=max(20, span // 2)).mean().to_numpy(dtype=float)
    return np.where(np.isfinite(s) & (s > 0), (cl / s - 1.0) * 100.0, np.nan)


def _dist_ema(cl: np.ndarray, span: int) -> np.ndarray:
    a = 2.0 / (span + 1.0)
    out = np.full(len(cl), np.nan, dtype=float)
    if len(cl) == 0:
        return out
    e = float(cl[0])
    min_i = max(15, span // 2)
    for i in range(1, len(cl)):
        e = a * float(cl[i]) + (1.0 - a) * e
        if i >= min_i and e > 0:
            out[i] = (float(cl[i]) / e - 1.0) * 100.0
    return out


def _resample_from_1h(df1h: pd.DataFrame, sec: int) -> pd.DataFrame:
    df = df1h.copy()
    df["b"] = (df["ts"].to_numpy(np.int64) // sec) * sec
    agg = {
        "open": "first", "high": "max", "low": "min", "close": "last",
        "qvol": "sum", "short_liq_usd": "sum", "long_liq_usd": "sum",
        "oi_usd": "last", "fund_bp": "last",
        "fut_delta_usd": "sum",
    }
    g = df.groupby("b", sort=True).agg(agg).reset_index().rename(columns={"b": "ts"})
    return g


def _stats_line(df: pd.DataFrame) -> str:
    if df.empty:
        return "   0    -       -      -      -       - |       -            -            -"
    r10 = df["r10"].to_numpy(float)
    r20 = df["r20"].to_numpy(float) if "r20" in df.columns else r10
    wr = 100.0 * float((r10 > 0).mean())
    pf = float(r10[r10 > 0].sum() / max(1e-9, abs(r10[r10 < 0].sum())))
    t10, t20 = float(r10.sum()), float(r20.sum())
    parts = []
    for ac in ("CRYPTO", "COMMODITY", "INDEX_EQUITY"):
        s = df[df["asset_class"] == ac]
        parts.append(f"{len(s):3d}:{s['r10'].sum():+5.1f}R" if len(s) else "  0:  +0.0R")
    return f"{len(df):4d} {wr:5.1f}% {r10.mean():+6.3f} {pf:4.2f} {t10:+6.1f}R {t20:+6.1f}R | {' '.join(parts)}"


def load_caches(uni_assets: dict[str, Any], liq_t0: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    targets = [
        (sym, meta) for sym, meta in uni_assets.items()
        if meta.get("source") == "binance_futures"
        and (DATA_ROOT / "30M" / f"{sym}.parquet").exists()
        and (DATA_ROOT / "1H" / f"{sym}.parquet").exists()
        and (DATA_ROOT / "4H" / f"{sym}.parquet").exists()
    ]

    def _one(sym_meta: tuple[str, dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
        sym, meta = sym_meta
        ac = str(meta["asset_class"])
        d30 = pd.read_parquet(
            DATA_ROOT / "30M" / f"{sym}.parquet",
            columns=["ts", "open", "high", "low", "close", "qvol", "fut_delta_usd", "spot_delta_usd", "spot_qvol", "prem_close_bp", "oi_usd", "fund_bp", "short_liq_usd", "long_liq_usd"],
        ).sort_values("ts").reset_index(drop=True)
        if len(d30) < 120:
            return sym, None

        # Precompute full-history MAs BEFORE slicing to active liq window
        cl30 = d30["close"].to_numpy(float)
        s2200 = _dist_sma(cl30, 2200)
        e233_30 = _dist_ema(cl30, 233)
        hi30, lo30, op30 = d30["high"].to_numpy(float), d30["low"].to_numpy(float), d30["open"].to_numpy(float)
        qv30 = d30["qvol"].to_numpy(float)
        atr30 = compute_atr14(hi30, lo30, cl30)
        slq30, llq30 = d30["short_liq_usd"].to_numpy(float), d30["long_liq_usd"].to_numpy(float)
        sz30, lz30 = fast_posmed_z(slq30, 288), fast_posmed_z(llq30, 288)
        upw30 = (hi30 - np.maximum(op30, cl30)) / np.maximum(1e-12, hi30 - lo30)
        fd4h = pd.Series(d30["fut_delta_usd"].fillna(0.0).to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(d30["spot_delta_usd"].to_numpy(float)).rolling(8, min_periods=4).sum().to_numpy()
        sqv30 = d30["spot_qvol"].to_numpy(float)
        sd_30 = d30["spot_delta_usd"].to_numpy(float)
        fu_imb1 = np.where(qv30 > 0, d30["fut_delta_usd"].to_numpy(float) / qv30, np.nan)
        sp_imb1 = np.where(sqv30 > 0, sd_30 / sqv30, np.nan)
        oi_c4 = pd.Series(d30["oi_usd"].to_numpy(float)).pct_change(4).to_numpy() * 100.0
        dc30 = np.diff(cl30, prepend=cl30[0])
        ag = pd.Series(np.where(dc30 > 0, dc30, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc30 < 0, -dc30, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi30 = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))

        ts30 = d30["ts"].to_numpy(np.int64)
        k0_30 = max(0, int(np.searchsorted(ts30, liq_t0)) - 2)
        c30 = {
            "ac": ac, "has_spot": bool(meta.get("spot_pair")),
            "ts": ts30[k0_30:], "op": op30[k0_30:], "hi": hi30[k0_30:], "lo": lo30[k0_30:], "cl": cl30[k0_30:],
            "fbp": d30["fund_bp"].fillna(0.0).to_numpy(float)[k0_30:],
            "atr": atr30[k0_30:], "sz": sz30[k0_30:], "lz": lz30[k0_30:], "upw": upw30[k0_30:],
            "fd4h": fd4h[k0_30:], "sd4h": sd4h[k0_30:],
            "prem_c": d30["prem_close_bp"].to_numpy(float)[k0_30:],
            "sp_imb1": sp_imb1[k0_30:], "fu_imb1": fu_imb1[k0_30:], "oi_c4": oi_c4[k0_30:],
            "rsi": rsi30[k0_30:], "s2200": s2200[k0_30:], "e233": e233_30[k0_30:],
        }

        def _prep_htf(df: pd.DataFrame, sec: int, ma_spans: dict[str, tuple[str, int]]) -> dict[str, Any]:
            ts = df["ts"].to_numpy(np.int64)
            op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
            slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
            atr = compute_atr14(hi, lo, cl)
            z6 = (6 * 86400) // sec
            sz, lz = fast_posmed_z(slq, z6), fast_posmed_z(llq, z6)
            _, _, v_utc = compute_utc_vwap_z(ts, hi, lo, cl, qv)
            v_wk = compute_weekly_vwap_z(ts, hi, lo, cl, qv)
            oi1d = pd.Series(df["oi_usd"].to_numpy(float)).pct_change(max(1, 86400 // sec)).to_numpy() * 100.0
            n7 = max(4, (7 * 86400) // sec)
            f7 = (pd.Series(df["fut_delta_usd"].fillna(0.0).to_numpy(float)).rolling(n7, min_periods=max(2, n7 // 4)).sum()
                  / pd.Series(qv).rolling(n7, min_periods=max(2, n7 // 4)).sum().replace(0, np.nan)).to_numpy() * 100.0
            mas = {nm: (_dist_sma(cl, sp) if kind == "sma" else _dist_ema(cl, sp)) for nm, (kind, sp) in ma_spans.items()}
            k0 = max(0, int(np.searchsorted(ts, liq_t0)) - 2)
            return {
                "ac": ac, "ts": ts[k0:], "op": op[k0:], "hi": hi[k0:], "lo": lo[k0:], "cl": cl[k0:], "qv": qv[k0:],
                "fbp": df["fund_bp"].fillna(0.0).to_numpy(float)[k0:],
                "slq": slq[k0:], "llq": llq[k0:], "atr": atr[k0:], "sz": sz[k0:], "lz": lz[k0:],
                "v_utc": v_utc[k0:], "v_wk": v_wk[k0:], "oi1d": oi1d[k0:], "f7": f7[k0:],
                "ma": {nm: arr[k0:] for nm, arr in mas.items()},
            }

        d4 = pd.read_parquet(
            DATA_ROOT / "4H" / f"{sym}.parquet",
            columns=["ts", "open", "high", "low", "close", "qvol", "fut_delta_usd", "oi_usd", "fund_bp", "short_liq_usd", "long_liq_usd"],
        ).sort_values("ts").reset_index(drop=True)
        d1 = pd.read_parquet(
            DATA_ROOT / "1H" / f"{sym}.parquet",
            columns=["ts", "open", "high", "low", "close", "qvol", "fut_delta_usd", "oi_usd", "fund_bp", "short_liq_usd", "long_liq_usd"],
        ).sort_values("ts").reset_index(drop=True)
        d6 = _resample_from_1h(d1, 21600)

        c4 = _prep_htf(d4, 14400, {"SMA275": ("sma", 275), "EMA233": ("ema", 233), "EMA89": ("ema", 89)})
        c6 = _prep_htf(d6, 21600, {"SMA183": ("sma", 183), "EMA233": ("ema", 233), "EMA144": ("ema", 144), "EMA89": ("ema", 89)})
        return sym, {"c30": c30, "c4": c4, "c6": c6}

    c30_all: dict[str, Any] = {}
    c4_all: dict[str, Any] = {}
    c6_all: dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for sym, res in ex.map(_one, targets):
            if res is not None:
                c30_all[sym] = res["c30"]
                c4_all[sym] = res["c4"]
                c6_all[sym] = res["c6"]
    for d in (c30_all, c4_all, c6_all):
        bts = d["BTC"]["ts"]
        d["_b_idx"] = {int(bts[i]): i for i in range(len(bts))}
    return c30_all, c4_all, c6_all


def run_s1(
    c30_all: dict[str, Any], syms: list[str], *, side: str, ma_key: str,
    b_thr: float, a_thr: float, z_min: float, oi_gate: str, spot_req: bool, cd_sec: int, exit_mode: str,
) -> pd.DataFrame:
    b_idx = c30_all["_b_idx"]
    b_ma = c30_all["BTC"][ma_key]
    rows = []
    for sym in syms:
        c = c30_all.get(sym)
        if not c or len(c["ts"]) < 20:
            continue
        ts, op, hi, lo, cl, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["fbp"]
        atr, sz, lz, upw = c["atr"], c["sz"], c["lz"], c["upw"]
        fd4h, sd4h, prem_c = c["fd4h"], c["sd4h"], c["prem_c"]
        sp_imb1, fu_imb1, oi_c4, rsi, a_ma = c["sp_imb1"], c["fu_imb1"], c["oi_c4"], c["rsi"], c[ma_key]
        sk = -1
        loss_cd_until = -1
        for i in range(2, len(ts) - 5):
            if i < sk or int(ts[i]) < loss_cd_until:
                continue
            if side == "short":
                if not (np.isfinite(sz[i]) and sz[i] > z_min and upw[i] >= 0.35):
                    continue
                if spot_req and not (fd4h[i] > 0 and sd4h[i] < 0 and np.isfinite(prem_c[i]) and prem_c[i] < 0):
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
            if atr[conf] <= 0 or not np.isfinite(atr[conf]):
                continue
            tc = int(ts[conf]); bi = b_idx.get(tc)
            if bi is None or not np.isfinite(b_ma[bi]) or not np.isfinite(a_ma[conf]):
                continue
            if side == "short" and not (b_ma[bi] <= b_thr and a_ma[conf] < a_thr):
                continue
            if side == "long" and not (b_ma[bi] > b_thr and a_ma[conf] > a_thr):
                continue
            ep = float(op[conf + 1]); at = float(atr[conf])
            d_sl = max(3.0 * at, ((ext + 0.25 * at) - ep) if side == "short" else (ep - (ext - 0.25 * at)))
            slp = ep + d_sl if side == "short" else ep - d_sl
            if exit_mode == "CHAND8":
                r10, xt = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, side, slp, at, rt_bp=10.0, fbp=fbp)
                r20, _ = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, side, slp, at, rt_bp=20.0, slip_r=0.15, fbp=fbp)
            else:
                _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, conf + 1, side, slp, at, exit_mode, max_bars=480)
            if np.isfinite(r10):
                if cd_sec > 0 and r10 <= 0:
                    loss_cd_until = int(xt) + cd_sec
                qv_arr = c.get("qvol24")
                qv24 = float(qv_arr[conf]) if qv_arr is not None and np.isfinite(qv_arr[conf]) else 0.0
                rows.append({"sym": sym, "asset_class": c["ac"], "side": side, "ts_entry": tc + 1800, "xt": int(xt), "r10": float(r10), "r20": float(r20), "qvol24": qv24, "entry_px": ep, "sl_px": slp, "atr": at, "exit_mode": exit_mode})
    return pd.DataFrame(rows)


def run_brk(
    cache: dict[str, Any], syms: list[str], bar_sec: int, *,
    sides: tuple[str, ...], ma_name: str, dist_thr: float, z_min: float,
    ttl: int, vwap_kind: str | None, vz_min: float, vz_max: float,
    brk_min: float, brk_max: float, enforce_vol: bool, oi_neg: bool, bf7_ok: bool,
    sl_mult: float, sl_wick: bool, cd_sec: int, exit_mode: str,
) -> pd.DataFrame:
    b_idx = cache["_b_idx"]
    b_f7 = cache["BTC"]["f7"]
    rows = []
    for sym in syms:
        c = cache.get(sym)
        if not c or len(c["ts"]) < 10:
            continue
        ts, op, hi, lo, cl, qv, fbp = c["ts"], c["op"], c["hi"], c["lo"], c["cl"], c["qv"], c["fbp"]
        slq, llq, atr, sz, lz, oi1d = c["slq"], c["llq"], c["atr"], c["sz"], c["lz"], c["oi1d"]
        md = c["ma"][ma_name]
        vz = c[vwap_kind] if vwap_kind else np.zeros(len(ts))
        watches: list[dict[str, Any]] = []
        busy_until = -1; loss_cd_until = -1
        for i in range(1, len(ts) - 4):
            cur_ts = int(ts[i])
            triggered, kept = [], []
            for w in watches:
                if i - w["sp_i"] > ttl:
                    continue
                sd_ = w["side"]
                if sd_ == "long":
                    if cl[i] < w["lo"]:
                        continue
                    bp_v = (cl[i] - w["hi"]) / max(1e-12, w["hi"]) * 100.0
                else:
                    if cl[i] > w["hi"]:
                        continue
                    bp_v = (w["lo"] - cl[i]) / max(1e-12, w["lo"]) * 100.0
                if brk_min < bp_v <= brk_max:
                    if (not enforce_vol) or qv[i] > w["vol"]:
                        triggered.append(w)
                elif bp_v <= brk_min:
                    kept.append(w)
            watches = kept

            if triggered and cur_ts + bar_sec > loss_cd_until and atr[i] > 0 and np.isfinite(atr[i]):
                bi = b_idx.get(cur_ts)
                triggered.sort(key=lambda z: z["sp_i"], reverse=True)
                for w in triggered:
                    sd_ = w["side"]; sgn = 1.0 if sd_ == "long" else -1.0
                    if not (np.isfinite(md[i]) and sgn * float(md[i]) >= dist_thr):
                        continue
                    if oi_neg and not (np.isfinite(oi1d[i]) and oi1d[i] < 0.0):
                        continue
                    if bf7_ok and (bi is None or not np.isfinite(b_f7[bi]) or sgn * float(b_f7[bi]) < 0.0):
                        continue
                    ep = float(op[i + 1]); at = float(atr[i])
                    raw_d = ((ep - w["lo"]) if sd_ == "long" else (w["hi"] - ep)) if sl_wick else 0.0
                    slp = ep - sgn * max(sl_mult * at, raw_d)
                    _, r10, r20, xt = sim_exit_flex(op, hi, lo, cl, ts, fbp, i + 1, sd_, slp, at, exit_mode, max_bars=120)
                    if np.isfinite(r10):
                        qv_arr = c.get("qvol24")
                        qv24 = float(qv_arr[i]) if qv_arr is not None and np.isfinite(qv_arr[i]) else 0.0
                        rows.append({"sym": sym, "asset_class": c["ac"], "side": sd_, "ts_entry": cur_ts + bar_sec, "xt": int(xt), "r10": float(r10), "r20": float(r20), "qvol24": qv24, "entry_px": ep, "sl_px": slp, "atr": at, "exit_mode": exit_mode})
                        break

            rng = float(hi[i] - lo[i])
            if rng <= 1e-12 or not np.isfinite(md[i]):
                continue
            vz_ok = (vwap_kind is None) or np.isfinite(vz[i])
            if not vz_ok:
                continue
            if "long" in sides and slq[i] > llq[i] and np.isfinite(sz[i]) and sz[i] > z_min and md[i] >= dist_thr:
                if (vwap_kind is None or (vz_min <= vz[i] < vz_max)) and (rng / max(1e-12, lo[i]) * 100.0) <= 5.0:
                    watches.append({"side": "long", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "vol": float(qv[i])})
            if "short" in sides and llq[i] > slq[i] and np.isfinite(lz[i]) and lz[i] > z_min and (-md[i]) >= dist_thr:
                if (vwap_kind is None or (-vz_max < vz[i] <= -vz_min)) and (rng / max(1e-12, hi[i]) * 100.0) <= 5.0:
                    watches.append({"side": "short", "sp_i": i, "hi": float(hi[i]), "lo": float(lo[i]), "vol": float(qv[i])})
    return pd.DataFrame(rows)


def main() -> None:
    uni = json.loads(UNI_PATH.read_text(encoding="utf-8"))
    uni_assets = uni["assets"]
    btc5 = pd.read_parquet(DATA_ROOT / "5M" / "BTC.parquet", columns=["ts", "short_liq_usd", "long_liq_usd"])
    act = btc5[(btc5["short_liq_usd"] + btc5["long_liq_usd"]) > 0]
    liq_t0 = int(act["ts"].min()) if not act.empty else 0
    days_cov = (int(btc5["ts"].max()) - liq_t0) / 86400.0

    print(f"Loading 30M/4H/6H caches across universe (active S3 liq window = {days_cov:.1f}d)...", flush=True)
    c30, c4, c6 = load_caches(uni_assets, liq_t0)
    all_syms = sorted(k for k in c4 if k != "_b_idx")
    ov25 = [s for s in sorted(OV25) if s in c30]
    all33 = [s for s in ALL33 if s in c4]
    print(f"Cached {len(all_syms)} assets (CRYPTO={sum(1 for s in all_syms if c4[s]['ac']=='CRYPTO')}, COMMOD={sum(1 for s in all_syms if c4[s]['ac']=='COMMODITY')}, IDX={sum(1 for s in all_syms if c4[s]['ac']=='INDEX_EQUITY')})", flush=True)

    hdr = f"  {'Config':48s} | {'N':>4} {'WR':>5} {'μ10':>6} {'PF':>4} {'Tot10':>7} {'Tot20':>7} | {'CRYPTO':>11} {'COMMOD':>11} {'IDX_EQ':>11}"

    print("\n=== STRATEGY 1: SP-SMA2200 (30M Reversal/Trap) | BULL vs BEAR + SpotReq vs TradFi NoSpot ===", flush=True)
    print(hdr, flush=True)
    for lbl, syms, side, mak, bt, at, zm, og, sr, cd, ex in [
        ("OV25  SHORT BASE b<=0 a<0 SpotReq CD0 CH8", ov25, "short", "s2200", 0.0, 0.0, 1.75, "default", True, 0, "CHAND8"),
        ("OV25  SHORT b<=0 a<0 SpotReq CD12 CH8", ov25, "short", "s2200", 0.0, 0.0, 1.75, "default", True, 43200, "CHAND8"),
        ("OV25  LONG  BASE b>0 a>0 SpotReq CD0 CH8", ov25, "long", "s2200", 0.0, 0.0, 1.75, "default", True, 0, "CHAND8"),
        ("OV25  LONG  Z1.5 b>0 a>0 SpotReq CD12 CH8", ov25, "long", "s2200", 0.0, 0.0, 1.50, "default", True, 43200, "CHAND8"),
        ("ALL   SHORT SMA2200 SpotReq=T CD12 CH8", all_syms, "short", "s2200", 0.0, 0.0, 1.75, "default", True, 43200, "CHAND8"),
        ("ALL   SHORT SMA2200 SpotReq=F CD12 CH8 (all4)", all_syms, "short", "s2200", 0.0, 0.0, 1.75, "default", False, 43200, "CHAND8"),
        ("ALL   SHORT EMA233  SpotReq=F CD12 CH8", all_syms, "short", "e233", 0.0, 0.0, 1.75, "relaxed", False, 43200, "CHAND8"),
        ("ALL   LONG  SMA2200 SpotReq=F CD12 CH8", all_syms, "long", "s2200", 0.0, 0.0, 1.75, "default", False, 43200, "CHAND8"),
        ("ALL   LONG  EMA233  SpotReq=F CD12 CH8", all_syms, "long", "e233", 0.0, 0.0, 1.75, "default", False, 43200, "CHAND8"),
    ]:
        df = run_s1(c30, syms, side=side, ma_key=mak, b_thr=bt, a_thr=at, z_min=zm, oi_gate=og, spot_req=sr, cd_sec=cd, exit_mode=ex)
        print(f"  {lbl:48s} | {_stats_line(df)}", flush=True)

    print("\n=== STRATEGY 2: 4H-S275 (4H Trend Breakout) | ALL33 vs ALL399 + BULL vs BEAR ===", flush=True)
    print(hdr, flush=True)
    for lbl, syms, sds, man, dm, zm, ttl, ev, slw, cd, ex in [
        ("ALL33 BOTH  SMA275 V1 Z1.5 CD0  F2R", all33, ("long", "short"), "SMA275", 0.0, 1.50, 6, True, True, 0, "FIXED_2R"),
        ("ALL33 BOTH  SMA275 V1 Z1.5 CD12 F2R", all33, ("long", "short"), "SMA275", 0.0, 1.50, 6, True, True, 43200, "FIXED_2R"),
        ("ALL   BOTH  SMA275 V1 Z1.5 CD12 F2R", all_syms, ("long", "short"), "SMA275", 0.0, 1.50, 6, True, True, 43200, "FIXED_2R"),
        ("ALL   SHORT SMA275 V1 Z1.5 CD12 F2R", all_syms, ("short",), "SMA275", 0.0, 1.50, 6, True, True, 43200, "FIXED_2R"),
        ("ALL   LONG  SMA275 V1 Z1.5 CD12 F2R", all_syms, ("long",), "SMA275", 0.0, 1.50, 6, True, True, 43200, "FIXED_2R"),
        ("ALL   BOTH  EMA233 V1 Z1.5 CD12 F2R", all_syms, ("long", "short"), "EMA233", 0.0, 1.50, 6, True, True, 43200, "FIXED_2R"),
        ("ALL   BOTH  EMA233 V1 Z1.25 CD12 P2R_CH", all_syms, ("long", "short"), "EMA233", 0.0, 1.25, 9, True, True, 43200, "PARTIAL_2R_CHAND"),
        ("ALL   SHORT EMA89  V1 Z1.5 CD12 F2R", all_syms, ("short",), "EMA89", 0.0, 1.50, 6, True, True, 43200, "FIXED_2R"),
    ]:
        df = run_brk(c4, syms, 14400, sides=sds, ma_name=man, dist_thr=dm, z_min=zm, ttl=ttl, vwap_kind=None, vz_min=0, vz_max=0, brk_min=0.0, brk_max=99.0, enforce_vol=ev, oi_neg=False, bf7_ok=False, sl_mult=3.5, sl_wick=slw, cd_sec=cd, exit_mode=ex)
        print(f"  {lbl:48s} | {_stats_line(df)}", flush=True)

    print("\n=== STRATEGY 3: 4H-W9B (4H Filtered VWAP-Band Breakout) | ALL33 vs ALL399 + BULL vs BEAR ===", flush=True)
    print(hdr, flush=True)
    for lbl, syms, sds, man, vwk, vz, brk, oin, bf7, cd, ex in [
        ("ALL33 BOTH  E233 VW_UTC[1,2.5] b[.25,1.5] F3R", all33, ("long", "short"), "EMA233", "v_utc", (1.0, 2.5), (0.25, 1.5), True, True, 0, "FIXED_3R"),
        ("ALL   BOTH  E233 VW_UTC[1,2.5] b[.25,1.5] F3R", all_syms, ("long", "short"), "EMA233", "v_utc", (1.0, 2.5), (0.25, 1.5), True, True, 0, "FIXED_3R"),
        ("ALL   BOTH  E233 VW_UTC[1,2.5] b[.25,1.5] F2R", all_syms, ("long", "short"), "EMA233", "v_utc", (1.0, 2.5), (0.25, 1.5), True, True, 0, "FIXED_2R"),
        ("ALL   SHORT E233 VW_UTC[1,2.5] b[.25,1.5] F3R", all_syms, ("short",), "EMA233", "v_utc", (1.0, 2.5), (0.25, 1.5), True, True, 0, "FIXED_3R"),
        ("ALL   LONG  E233 VW_UTC[1,2.5] b[.25,1.5] F2R", all_syms, ("long",), "EMA233", "v_utc", (1.0, 2.5), (0.25, 1.5), True, True, 0, "FIXED_2R"),
        ("ALL   BOTH  S275 VW_UTC[1,2.5] b[.25,1.5] F3R", all_syms, ("long", "short"), "SMA275", "v_utc", (1.0, 2.5), (0.25, 1.5), True, True, 0, "FIXED_3R"),
        ("ALL   BOTH  E233 VW_WK[0.5,2.5] b[.25,1.5] F2R", all_syms, ("long", "short"), "EMA233", "v_wk", (0.5, 2.5), (0.25, 1.5), True, True, 0, "FIXED_2R"),
        ("ALL   BOTH  E233 noVWAP W9 b[.25,1.5] F2R", all_syms, ("long", "short"), "EMA233", None, (0.0, 0.0), (0.25, 1.5), True, True, 0, "FIXED_2R"),
    ]:
        df = run_brk(c4, syms, 14400, sides=sds, ma_name=man, dist_thr=0.0, z_min=1.25, ttl=6, vwap_kind=vwk, vz_min=vz[0], vz_max=vz[1], brk_min=brk[0], brk_max=brk[1], enforce_vol=False, oi_neg=oin, bf7_ok=bf7, sl_mult=3.5, sl_wick=False, cd_sec=cd, exit_mode=ex)
        print(f"  {lbl:48s} | {_stats_line(df)}", flush=True)

    print("\n=== STRATEGY 4: 6H-W9B (6H Filtered VWAP-Band Breakout) | ALL33 vs ALL399 + BULL vs BEAR ===", flush=True)
    print(hdr, flush=True)
    for lbl, syms, sds, man, vwk, vz, brk, oin, bf7, cd, ex in [
        ("ALL33 BOTH  E144 VW_UTC[1,2.5] b[.25,1.5] F2R", all33, ("long", "short"), "EMA144", "v_utc", (1.0, 2.5), (0.25, 1.5), True, True, 0, "FIXED_2R"),
        ("ALL   BOTH  E144 VW_UTC[1,2.5] b[.25,1.5] F2R", all_syms, ("long", "short"), "EMA144", "v_utc", (1.0, 2.5), (0.25, 1.5), True, True, 0, "FIXED_2R"),
        ("ALL   BOTH  E144 VW_UTC[1,2.5] b[.25,1.5] F3R", all_syms, ("long", "short"), "EMA144", "v_utc", (1.0, 2.5), (0.25, 1.5), True, True, 0, "FIXED_3R"),
        ("ALL   SHORT E144 VW_UTC[1,2.5] b[.25,1.5] F3R", all_syms, ("short",), "EMA144", "v_utc", (1.0, 2.5), (0.25, 1.5), True, True, 0, "FIXED_3R"),
        ("ALL   LONG  E144 VW_UTC[1,2.5] b[.25,1.5] F2R", all_syms, ("long",), "EMA144", "v_utc", (1.0, 2.5), (0.25, 1.5), True, True, 0, "FIXED_2R"),
        ("ALL   BOTH  E233 VW_UTC[1,2.5] b[.25,1.5] F2R", all_syms, ("long", "short"), "EMA233", "v_utc", (1.0, 2.5), (0.25, 1.5), True, True, 0, "FIXED_2R"),
        ("ALL   BOTH  S183 VW_UTC[1,2.5] b[.25,1.5] F2R", all_syms, ("long", "short"), "SMA183", "v_utc", (1.0, 2.5), (0.25, 1.5), True, True, 0, "FIXED_2R"),
        ("ALL   BOTH  E144 noVWAP W9 b[.25,1.5] F2R", all_syms, ("long", "short"), "EMA144", None, (0.0, 0.0), (0.25, 1.5), True, True, 0, "FIXED_2R"),
    ]:
        df = run_brk(c6, syms, 21600, sides=sds, ma_name=man, dist_thr=0.0, z_min=1.25, ttl=6, vwap_kind=vwk, vz_min=vz[0], vz_max=vz[1], brk_min=brk[0], brk_max=brk[1], enforce_vol=False, oi_neg=oin, bf7_ok=bf7, sl_mult=3.5, sl_wick=False, cd_sec=cd, exit_mode=ex)
        print(f"  {lbl:48s} | {_stats_line(df)}", flush=True)

    tradfi = [s for s in all_syms if c4[s]["ac"] in ("COMMODITY", "INDEX_EQUITY")]
    print(f"\n=== TRADFI-NATIVE ({len(tradfi)}: COMMOD 9 + IDX_EQ 137) | NO BTC GATE, LONG vs SHORT SEPARATE ===", flush=True)
    print(hdr, flush=True)
    for lbl, mak, bt, at, og, side in [
        ("TRD S1 30M LONG  E233 noBTC noSpot OI=none CH8", "e233", -999.0, 0.0, "none", "long"),
        ("TRD S1 30M LONG  S2200 noBTC noSpot OI>=0  CH8", "s2200", -999.0, 0.0, "default", "long"),
        ("TRD S1 30M SHORT E233 noBTC noSpot OI=none CH8", "e233", 999.0, 0.0, "none", "short"),
        ("TRD S1 30M SHORT S2200 noBTC noSpot OI<=0 CH8", "s2200", 999.0, 0.0, "relaxed", "short"),
    ]:
        df = run_s1(c30, tradfi, side=side, ma_key=mak, b_thr=bt, a_thr=at, z_min=1.50, oi_gate=og, spot_req=False, cd_sec=43200, exit_mode="CHAND8")
        print(f"  {lbl:48s} | {_stats_line(df)}", flush=True)
    for lbl, cache_, bsec, sds, man, vwk, oin, ev, slw, ex in [
        ("TRD S2 4H BOTH  E233 V1  CD12 F2R", c4, 14400, ("long", "short"), "EMA233", None, False, True, True, "FIXED_2R"),
        ("TRD S2 4H LONG  E233 V1  CD12 F2R", c4, 14400, ("long",), "EMA233", None, False, True, True, "FIXED_2R"),
        ("TRD S2 4H SHORT E233 V1  CD12 F2R", c4, 14400, ("short",), "EMA233", None, False, True, True, "FIXED_2R"),
        ("TRD S3 4H LONG  E233 noBF7 OI1d<0 VW F2R", c4, 14400, ("long",), "EMA233", "v_utc", True, False, False, "FIXED_2R"),
        ("TRD S3 4H SHORT E233 noBF7 OI1d<0 VW F2R", c4, 14400, ("short",), "EMA233", "v_utc", True, False, False, "FIXED_2R"),
        ("TRD S3 4H BOTH  E233 noBF7 noOI  VW F2R", c4, 14400, ("long", "short"), "EMA233", "v_utc", False, False, False, "FIXED_2R"),
        ("TRD S4 6H BOTH  E144 noBF7 noOI  VW F2R", c6, 21600, ("long", "short"), "EMA144", "v_utc", False, False, False, "FIXED_2R"),
        ("TRD S4 6H LONG  E144 noBF7 noOI  noVW F2R", c6, 21600, ("long",), "EMA144", None, False, False, False, "FIXED_2R"),
        ("TRD S4 6H SHORT E144 noBF7 noOI  noVW F2R", c6, 21600, ("short",), "EMA144", None, False, False, False, "FIXED_2R"),
    ]:
        df = run_brk(cache_, tradfi, bsec, sides=sds, ma_name=man, dist_thr=0.0, z_min=1.25, ttl=6, vwap_kind=vwk, vz_min=1.0, vz_max=2.5, brk_min=0.25 if vwk else 0.0, brk_max=1.5 if vwk else 99.0, enforce_vol=ev, oi_neg=oin, bf7_ok=False, sl_mult=3.5, sl_wick=slw, cd_sec=43200, exit_mode=ex)
        print(f"  {lbl:48s} | {_stats_line(df)}", flush=True)


if __name__ == "__main__":
    main()

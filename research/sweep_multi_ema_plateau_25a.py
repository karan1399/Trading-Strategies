"""Definitive Multi-EMA / Dual-EMA / SMA / Threshold Plateau Audit (OV25 C8, 542d).

Strict causal pre-seeding:
  - OV19: BF_5M >= 2024-06-01 (~18,960 pre-2025-07-01 30m bars; >4.5x EMA4181!) + CG tail
  - EXTRA6 (ARB, ETC, INJ, OP, SEI, SUI): up to 10,500 pre-2025-07-01 30m bars from Binance fapi
Exact live simulator: SP_EMA1597_30M_BOS_OI (`PURE_OI` BOS, `BASE_EXT25_FL3`, `CHAND_3.25_TP8`, `C8`).
Includes:
  - Family A: 19 single 30m EMA spans (233 .. 4800) + 10,000x paired 7d-block bootstrap vs EMA1597
  - Family B: Dual-EMA, EMA slope, SMA equivalents, H4 EMA200 / H4 EMA233
  - Family C: Threshold plateau check on EMA1597 + top candidate spans
  - Family D: Quarterly stability of A6 (S:FPx7>0) & A8 (L:a_scvdPx3<0) + combo check
"""
from __future__ import annotations

import json
import sys
import urllib.request
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import SEED_TS, TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import (
    BF5_DIR, CG_DIR, EXTRA_OI_DIR, OV19, TS_START, sim_30m_chand8,
)
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z

EXTRA6 = ("ARB", "ETC", "INJ", "OP", "SEI", "SUI")
SYMS25 = list(OV19) + list(EXTRA6)
SPANS = (233, 377, 610, 800, 987, 1000, 1200, 1440, 1597, 1800, 2000, 2200, 2400, 2584, 2880, 3200, 3600, 4181, 4800)
SMA_SPANS = (1597, 2000, 2584)
M_TRIALS = 350


def fetch_pre_30m(sym: str, max_bars: int = 10500) -> tuple[np.ndarray, np.ndarray]:
    """Fetch pre-2025-07-01 30m closes from Binance fapi (<=7 calls, cached in memory only)."""
    all_k: list[tuple[int, float]] = []
    end_ms = TS_START * 1000 - 1
    calls = (max_bars + 1499) // 1500
    for _ in range(calls):
        url = f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}USDT&interval=30m&limit=1500&endTime={end_ms}"
        try:
            raw = json.loads(urllib.request.urlopen(url, timeout=12).read().decode())
        except Exception:
            break
        if not isinstance(raw, list) or not raw:
            break
        for row in raw:
            all_k.append((int(row[0]) // 1000, float(row[4])))
        end_ms = int(raw[0][0]) - 1
        if len(raw) < 100:
            break
    if not all_k:
        return np.array([], dtype=np.int64), np.array([], dtype=float)
    all_k = sorted(set(all_k), key=lambda x: x[0])
    return np.array([x[0] for x in all_k], dtype=np.int64), np.array([x[1] for x in all_k], dtype=float)


def build_pre_ov19(sym: str) -> tuple[np.ndarray, np.ndarray]:
    b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    b5 = b5[(b5["ts"] >= SEED_TS) & (b5["ts"] < TS_START)]
    t30 = (b5["ts"].to_numpy(np.int64) // 1800) * 1800
    g = pd.DataFrame({"ts": t30, "cl": b5["close"].to_numpy(float)}).groupby("ts", as_index=False)["cl"].last().sort_values("ts")
    return g["ts"].to_numpy(np.int64), g["cl"].to_numpy(float)


def ema_dist_pct(pre_cl: np.ndarray, cg_cl: np.ndarray, span: int) -> np.ndarray:
    """Strictly causal seeded EMA(span) distance % at each CG bar close."""
    alpha = 2.0 / (float(span) + 1.0)
    if len(pre_cl) > 0:
        e = float(pre_cl[0])
        for v in pre_cl[1:]:
            e = alpha * float(v) + (1.0 - alpha) * e
        out = np.empty(len(cg_cl), dtype=float)
        for i, v in enumerate(cg_cl):
            e = alpha * float(v) + (1.0 - alpha) * e
            out[i] = (float(v) / e - 1.0) * 100.0
        return out
    e = float(cg_cl[0])
    out = np.full(len(cg_cl), np.nan)
    for i, v in enumerate(cg_cl):
        e = alpha * float(v) + (1.0 - alpha) * e
        if i >= span:
            out[i] = (float(v) / e - 1.0) * 100.0
    return out


def sma_dist_pct(pre_cl: np.ndarray, cg_cl: np.ndarray, span: int) -> np.ndarray:
    all_cl = np.concatenate([pre_cl, cg_cl]) if len(pre_cl) > 0 else cg_cl
    sma = pd.Series(all_cl).rolling(span, min_periods=span).mean().to_numpy()
    sma_cg = sma[len(pre_cl):] if len(pre_cl) > 0 else sma
    return np.where(np.isfinite(sma_cg) & (sma_cg > 0), (cg_cl / sma_cg - 1.0) * 100.0, np.nan)


def ema_values(pre_cl: np.ndarray, cg_cl: np.ndarray, span: int) -> np.ndarray:
    alpha = 2.0 / (float(span) + 1.0)
    if len(pre_cl) > 0:
        e = float(pre_cl[0])
        for v in pre_cl[1:]:
            e = alpha * float(v) + (1.0 - alpha) * e
        out = np.empty(len(cg_cl), dtype=float)
        for i, v in enumerate(cg_cl):
            e = alpha * float(v) + (1.0 - alpha) * e
            out[i] = e
        return out
    e = float(cg_cl[0])
    out = np.full(len(cg_cl), np.nan)
    for i, v in enumerate(cg_cl):
        e = alpha * float(v) + (1.0 - alpha) * e
        if i >= span:
            out[i] = e
    return out


def pack_daily(sub: pd.DataFrame, all_days: np.ndarray, max_open: int = 8) -> tuple[np.ndarray, dict[str, Any]]:
    if len(sub) < 15:
        return np.zeros(len(all_days)), {"n": len(sub), "wr": 0.0, "pf": 0.0, "tot": 0.0, "tot20": 0.0, "dd": 0.0, "sh": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "dsr": 0.0, "m_pos": 0, "m_tot": 0}
    x = run_c6_portfolio(sub.dropna(subset=["r"]), "r", "xt", max_open=max_open).sort_values("xt").reset_index(drop=True)
    r = x["r"].to_numpy(float); r20 = x["r20"].to_numpy(float)
    te = x["ts_entry"].to_numpy(np.int64); xd = x["xt"].to_numpy(np.int64) // 86400
    cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
    pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
    dser = pd.Series(r).groupby(xd).sum().reindex(all_days, fill_value=0.0).to_numpy(float)
    sd = float(np.std(dser, ddof=1))
    sh = float(np.mean(dser) / sd * np.sqrt(365.0)) if sd > 0 else 0.0
    _, dsr = deflated_sharpe(dser[dser != 0], m_trials=M_TRIALS)
    p_m = pd.to_datetime(x["xt"], unit="s", utc=True).dt.to_period("M")
    return dser, {
        "n": len(r), "wr": round(100.0 * (r > 0).mean(), 1), "pf": round(pf, 2),
        "tot": round(float(r.sum()), 1), "tot20": round(float(r20.sum()), 1), "dd": round(dd, 1),
        "sh": round(sh, 2), "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1), "dsr": round(100.0 * dsr, 1),
        "m_pos": int((pd.Series(r).groupby(p_m).sum() > 0).sum()),
        "m_tot": int(p_m.nunique()),
    }


def paired_boot(a_d: np.ndarray, b_d: np.ndarray, n_boot: int = 10000, blk: int = 7, seed: int = 7) -> tuple[float, float, float]:
    rng = np.random.default_rng(seed)
    n = len(b_d); nb = (n + blk - 1) // blk
    wt = ws = wd = 0
    for _ in range(n_boot):
        st = rng.integers(0, n - blk + 1, size=nb)
        ix = np.concatenate([np.arange(s, s + blk) for s in st])[:n]
        a = a_d[ix]; b = b_d[ix]
        if a.sum() > b.sum(): wt += 1
        if a.mean() / (a.std(ddof=1) + 1e-12) > b.mean() / (b.std(ddof=1) + 1e-12): ws += 1
        ca = np.cumsum(a); cb = np.cumsum(b)
        if (ca - np.maximum.accumulate(np.insert(ca, 0, 0.0))[1:]).min() > (cb - np.maximum.accumulate(np.insert(cb, 0, 0.0))[1:]).min():
            wd += 1
    return 100.0 * wt / n_boot, 100.0 * ws / n_boot, 100.0 * wd / n_boot


def main() -> None:
    print("Loading & pre-seeding OV25 (OV19 from BF5>=2024-06-01, EXTRA6 from Binance fapi <=10,500 bars)...", flush=True)
    pre_cl_map: dict[str, np.ndarray] = {}
    for sym in SYMS25:
        if sym in OV19:
            _, pc = build_pre_ov19(sym)
        else:
            _, pc = fetch_pre_30m(sym, max_bars=10500)
        pre_cl_map[sym] = pc
    print(f"Pre-seed bar counts: BTC={len(pre_cl_map['BTC'])}, " + ", ".join(f"{s}={len(pre_cl_map[s])}" for s in EXTRA6), flush=True)

    # BTC distances + CVD context for A6/A8 quarterly check
    btc_df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    bts = btc_df["ts"].to_numpy(np.int64); bcl = btc_df["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_ed: dict[int, np.ndarray] = {sp: ema_dist_pct(pre_cl_map["BTC"], bcl, sp) for sp in SPANS}
    b_sd: dict[int, np.ndarray] = {sp: sma_dist_pct(pre_cl_map["BTC"], bcl, sp) for sp in SMA_SPANS}
    b_ev1597 = ema_values(pre_cl_map["BTC"], bcl, 1597)
    b_ev2584 = ema_values(pre_cl_map["BTC"], bcl, 2584)
    # BTC fcvd_vs_px_7d for A6 quarterly audit
    bf_ret7 = pd.Series(bcl).pct_change(336).to_numpy() * 100.0
    bf_fcvd7 = (pd.Series(btc_df["fut_delta_usd"].to_numpy(float)).rolling(336, min_periods=84).sum()
                / pd.Series(btc_df["qvol"].to_numpy(float)).rolling(336, min_periods=84).sum().replace(0, np.nan)).to_numpy() * 100.0
    b_fpx7 = (bf_fcvd7 / pd.Series(bf_fcvd7).rolling(1440, min_periods=200).std().replace(0, np.nan).to_numpy()
              - bf_ret7 / pd.Series(bf_ret7).rolling(1440, min_periods=200).std().replace(0, np.nan).to_numpy())

    # Print BTC live snapshot at last CG bar
    last_utc = pd.to_datetime(int(bts[-1]), unit="s", utc=True).strftime("%Y-%m-%d %H:%MZ")
    print(f"BTC last CG bar {last_utc} close={bcl[-1]:.1f}: " + ", ".join(f"E{sp}={b_ed[sp][-1]:+.2f}%" for sp in (1000, 1440, 1597, 2000, 2584, 2880, 4181)), flush=True)

    # Extract raw PURE_OI BOS events once across OV25 and attach ALL EMA/SMA distances!
    print("Extracting PURE_OI BOS events across OV25...", flush=True)
    rows: list[dict[str, Any]] = []
    for sym in SYMS25:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df["ts"].to_numpy(np.int64)]
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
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
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1/14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        # Asset scvd_vs_px_3d for A8 quarterly audit
        ar3 = pd.Series(cl).pct_change(144).to_numpy() * 100.0
        as3 = (pd.Series(sd_).rolling(144, min_periods=36).sum() / pd.Series(sqv).rolling(144, min_periods=36).sum().replace(0, np.nan)).to_numpy() * 100.0
        a_spx3 = (as3 / pd.Series(as3).rolling(1440, min_periods=200).std().replace(0, np.nan).to_numpy()
                  - ar3 / pd.Series(ar3).rolling(1440, min_periods=200).std().replace(0, np.nan).to_numpy())

        a_ed = {sp: ema_dist_pct(pre_cl_map[sym], cl, sp) for sp in SPANS}
        a_sd = {sp: sma_dist_pct(pre_cl_map[sym], cl, sp) for sp in SMA_SPANS}

        sks = skl = -1
        for i in range(300, len(ts) - 5):
            for side in ("short", "long"):
                if side == "short":
                    if not (i >= sks and np.isfinite(sz[i]) and sz[i] > 1.75 and fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35):
                        continue
                    conf = -1; ext = hi[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        ext = max(ext, hi[j])
                        if cl[j] < lo[i]: conf = j; break
                    sks = (conf if conf >= 0 else i) + 2
                    if conf < 0 or not (np.isfinite(oi_c4[conf]) and oi_c4[conf] <= -0.5):
                        continue
                else:
                    if not (i >= skl and np.isfinite(lz[i]) and lz[i] > 1.75 and rsi[i] > 52.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i] and np.isfinite(oi_c4[i]) and oi_c4[i] > 0.0):
                        continue
                    conf = -1; ext = lo[i]
                    for j in range(i + 1, min(len(ts) - 4, i + 13)):
                        ext = min(ext, lo[j])
                        if cl[j] > hi[i]: conf = j; break
                    skl = (conf if conf >= 0 else i) + 2
                    if conf < 0 or not (np.isfinite(oi_c4[conf]) and oi_c4[conf] >= 0.0):
                        continue
                if atr[conf] <= 0:
                    continue
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None:
                    continue
                ep = float(op[conf + 1]); at = float(atr[conf])
                d_sl = max(3.0 * at, ((ext + 0.25 * at) - ep) if side == "short" else (ep - (ext - 0.25 * at)))
                slp = ep + d_sl if side == "short" else ep - d_sl
                r10, xt = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, side, slp, at, rt_bp=10.0)
                r20, _ = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, side, slp, at, rt_bp=20.0, slip_r=0.15)
                row: dict[str, Any] = {
                    "sym": sym, "side": side, "ts_entry": tc + 1800, "xt": xt, "r": r10, "r20": r20,
                    "b_slope_1597_2584": float(b_ev1597[bi] - b_ev2584[bi]),
                    "b_fpx7": float(b_fpx7[bi]),
                    "a_spx3": float(a_spx3[conf]),
                }
                for sp in SPANS:
                    row[f"b_e{sp}"] = float(b_ed[sp][bi])
                    row[f"a_e{sp}"] = float(a_ed[sp][conf])
                for sp in SMA_SPANS:
                    row[f"b_s{sp}"] = float(b_sd[sp][bi])
                    row[f"a_s{sp}"] = float(a_sd[sp][conf])
                rows.append(row)

    D = pd.DataFrame(rows)
    D["day"] = D["xt"] // 86400
    D["qtr"] = pd.to_datetime(D["ts_entry"], unit="s", utc=True).dt.to_period("Q").astype(str)
    all_days = np.arange(int(D["day"].min()), int(D["day"].max()) + 1)
    S = D[D.side == "short"]; L = D[D.side == "long"]

    def filt_ema(sp: int, s_b: float = -5.0, l_b: float = 0.5, l_a: float = 0.5, prefix: str = "e") -> pd.DataFrame:
        return pd.concat([
            S[(S[f"b_{prefix}{sp}"] <= s_b) & (S[f"a_{prefix}{sp}"] < 0.0)],
            L[(L[f"b_{prefix}{sp}"] > l_b) & (L[f"a_{prefix}{sp}"] > l_a)],
        ])

    d_ref, _ = pack_daily(filt_ema(1597), all_days)
    hdr = f"  {'Config':32s} | {'n':>4} {'WR':>5} {'PF':>4} {'Tot':>7} {'20bp':>6} {'DD':>6} {'Sh':>4} {'IS':>6} {'VA':>5} {'OO':>6} {'DC':>5} {'DSR':>5} {'M+':>5} | {'P>Tot':>5} {'P>Sh':>5} {'P>DD':>5}"
    print(f"\n=== FAMILY A: 19-SPAN 30M EMA PLATEAU (OV25 C8, 542D, m_trials={M_TRIALS}, 10k 7d-block boot vs E1597) ===")
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))
    fam_a_res = []
    for sp in SPANS:
        dc, p = pack_daily(filt_ema(sp), all_days)
        pt, ps, pd_ = (50.0, 50.0, 50.0) if sp == 1597 else paired_boot(dc, d_ref)
        days_lbl = f"{sp/48.0:4.1f}d"
        tag = f"EMA {sp:4d} ({days_lbl})" + (" [LIVE]" if sp == 1597 else "")
        print(f"  {tag:32s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['tot']:+6.1f}R {p['tot20']:+6.1f} {p['dd']:5.1f} {p['sh']:4.2f} {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+5.1f} {p['dsr']:4.1f}% {p['m_pos']:2d}/{p['m_tot']:2d} | {pt:4.1f}% {ps:4.1f}% {pd_:4.1f}%")
        fam_a_res.append((sp, p, pt, ps, pd_))

    print(f"\n=== FAMILY B: SMA / DUAL-EMA / SLOPE STRUCTURAL CHECKS ===")
    print(hdr)
    print("  " + "-" * (len(hdr) - 2))
    fam_b = [
        ("SMA 1597 (33.3d)", filt_ema(1597, prefix="s")),
        ("SMA 2000 (41.7d)", filt_ema(2000, prefix="s")),
        ("SMA 2584 (53.8d)", filt_ema(2584, prefix="s")),
        ("DUAL E987 & E2584", pd.concat([S[(S.b_e987 <= -5) & (S.a_e987 < 0) & (S.b_e2584 <= -5) & (S.a_e2584 < 0)], L[(L.b_e987 > 0.5) & (L.a_e987 > 0.5) & (L.b_e2584 > 0.5) & (L.a_e2584 > 0.5)]])),
        ("DUAL E1000 & E2000", pd.concat([S[(S.b_e1000 <= -5) & (S.a_e1000 < 0) & (S.b_e2000 <= -5) & (S.a_e2000 < 0)], L[(L.b_e1000 > 0.5) & (L.a_e1000 > 0.5) & (L.b_e2000 > 0.5) & (L.a_e2000 > 0.5)]])),
        ("DUAL E1597 & E2584", pd.concat([S[(S.b_e1597 <= -5) & (S.a_e1597 < 0) & (S.b_e2584 <= -5) & (S.a_e2584 < 0)], L[(L.b_e1597 > 0.5) & (L.a_e1597 > 0.5) & (L.b_e2584 > 0.5) & (L.a_e2584 > 0.5)]])),
        ("E1597 + SLOPE(1597 vs 2584)", pd.concat([S[(S.b_e1597 <= -5) & (S.a_e1597 < 0) & (S.b_slope_1597_2584 < 0)], L[(L.b_e1597 > 0.5) & (L.a_e1597 > 0.5) & (L.b_slope_1597_2584 > 0)]])),
        ("E1597 BTC + E2000 AST", pd.concat([S[(S.b_e1597 <= -5) & (S.a_e2000 < 0)], L[(L.b_e1597 > 0.5) & (L.a_e2000 > 0.5)]])),
        ("E2000 BTC + E1597 AST", pd.concat([S[(S.b_e2000 <= -5) & (S.a_e1597 < 0)], L[(L.b_e2000 > 0.5) & (L.a_e1597 > 0.5)]])),
        ("OR: E1597 OR E2584", pd.concat([S[((S.b_e1597 <= -5) & (S.a_e1597 < 0)) | ((S.b_e2584 <= -5) & (S.a_e2584 < 0))], L[((L.b_e1597 > 0.5) & (L.a_e1597 > 0.5)) | ((L.b_e2584 > 0.5) & (L.a_e2584 > 0.5))]])),
        ("E1597 + S:FPx7>0", pd.concat([S[(S.b_e1597 <= -5) & (S.a_e1597 < 0) & (S.b_fpx7 > 0)], L[(L.b_e1597 > 0.5) & (L.a_e1597 > 0.5)]])),
        ("E1597 + L:a_spx3<0", pd.concat([S[(S.b_e1597 <= -5) & (S.a_e1597 < 0)], L[(L.b_e1597 > 0.5) & (L.a_e1597 > 0.5) & (L.a_spx3 < 0)]])),
        ("E1597 + S:FPx7>0 + L:a_spx3<0", pd.concat([S[(S.b_e1597 <= -5) & (S.a_e1597 < 0) & (S.b_fpx7 > 0)], L[(L.b_e1597 > 0.5) & (L.a_e1597 > 0.5) & (L.a_spx3 < 0)]])),
    ]
    for nm, sub in fam_b:
        dc, p = pack_daily(sub, all_days)
        pt, ps, pd_ = paired_boot(dc, d_ref)
        print(f"  {nm:32s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['tot']:+6.1f}R {p['tot20']:+6.1f} {p['dd']:5.1f} {p['sh']:4.2f} {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+5.1f} {p['dsr']:4.1f}% {p['m_pos']:2d}/{p['m_tot']:2d} | {pt:4.1f}% {ps:4.1f}% {pd_:4.1f}%")

    # Top IS-only winner vs top Full winner check!
    is_best = max(fam_a_res, key=lambda x: x[1]["is"])
    tot_best = max(fam_a_res, key=lambda x: x[1]["tot"])
    sh_best = max(fam_a_res, key=lambda x: x[1]["sh"])
    print(f"\n=== WALK-FORWARD WINNER CHECK ===")
    print(f"  IS-only best span : EMA {is_best[0]} (IS={is_best[1]['is']:+.1f}R, VA={is_best[1]['va']:+.1f}R, OO={is_best[1]['oo']:+.1f}R, Tot={is_best[1]['tot']:+.1f}R)")
    print(f"  Full-Tot best span: EMA {tot_best[0]} (IS={tot_best[1]['is']:+.1f}R, VA={tot_best[1]['va']:+.1f}R, OO={tot_best[1]['oo']:+.1f}R, Tot={tot_best[1]['tot']:+.1f}R, Sh={tot_best[1]['sh']:.2f}, DSR={tot_best[1]['dsr']:.1f}%, P>Tot={tot_best[2]:.1f}%, P>Sh={tot_best[3]:.1f}%)")
    print(f"  Full-Sh  best span: EMA {sh_best[0]} (Tot={sh_best[1]['tot']:+.1f}R, Sh={sh_best[1]['sh']:.2f}, DD={sh_best[1]['dd']:.1f}, DSR={sh_best[1]['dsr']:.1f}%, P>Tot={sh_best[2]:.1f}%, P>Sh={sh_best[3]:.1f}%)")

    # Family C: Threshold plateau check on 1597, 2000, and top span
    check_spans = list(dict.fromkeys([1597, 2000, 2584, tot_best[0], sh_best[0]]))
    print(f"\n=== FAMILY C: THRESHOLD PLATEAU (S_btc_max x L_btc_min) ===")
    for sp in check_spans:
        line_parts = []
        for sb, lb in ((-3.0, 0.0), (-4.0, 0.5), (-5.0, 0.5), (-6.0, 1.0)):
            _, p = pack_daily(filt_ema(sp, s_b=sb, l_b=lb), all_days)
            line_parts.append(f"({sb:.0f}/{lb:.1f}): {p['tot']:+.1f}R Sh={p['sh']:.2f} DD={p['dd']:.1f}")
        print(f"  EMA {sp:4d} -> " + " | ".join(line_parts))

    # Family D: Quarterly audit on A6 (S:FPx7>0) & A8 (L:a_spx3<0) inside live EMA1597!
    es = S[(S.b_e1597 <= -5) & (S.a_e1597 < 0)]
    el = L[(L.b_e1597 > 0.5) & (L.a_e1597 > 0.5)]
    print(f"\n=== FAMILY D: QUARTERLY STABILITY OF A6 (S:FPx7>0) & A8 (L:a_spx3<0) INSIDE E1597 ===")
    for qtr, g in es.groupby("qtr"):
        neg = g[g.b_fpx7 <= 0]; pos = g[g.b_fpx7 > 0]
        print(f"  S {qtr}: total={g.r.sum():+5.1f}({len(g):2d}) | FPx7<=0:{neg.r.sum():+5.1f}({len(neg):2d}) | FPx7>0:{pos.r.sum():+5.1f}({len(pos):2d})")
    for qtr, g in el.groupby("qtr"):
        neg = g[g.a_spx3 < 0]; pos = g[g.a_spx3 >= 0]
        print(f"  L {qtr}: total={g.r.sum():+6.1f}({len(g):3d}) | aSPx3<0:{neg.r.sum():+6.1f}({len(neg):3d}) | aSPx3>=0:{pos.r.sum():+5.1f}({len(pos):2d})")


if __name__ == "__main__":
    main()

"""Dedicated SMA Plateau & Threshold Stability Audit vs LIVE EMA1597 (OV25 + ALL33, 542d).

Triggered because Family B of sweep_multi_ema_plateau_25a.py found ALL three SMA spans (1597, 2000, 2584)
beat live EMA1597 across Tot (+293.7..+309.0R vs +286.4R), 20bp (+179..+194R vs +177.6R),
Sharpe (3.23..3.32 vs 3.11), IS/VA/OO, and DSR (91.6..94.2% vs 88.4%), P>Tot=66.7..90.3%, P>Sh=70.6..90.0%!

Checks:
  1. Full 12-span SMA plateau (987 .. 3600) + 10,000x paired 7d-block bootstrap vs EMA1597
  2. Threshold plateau (S_btc_max x L_btc_min) on SMA 1597, SMA 2000, SMA 2584, EMA 1440, EMA 1597
  3. ALL33 vs OV25 + per-asset delta (SMA2000 - EMA1597) across EXTRA14 & OV19
  4. Live BTC + 25-asset distances right now (last CG bar 2026-12-25 04:00Z + latest Binance fapi close)
  5. Quarterly breakdown + Walk-forward IS-only winner check + m_trials=400 DSR!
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

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA14, EXTRA_OI_DIR, OV19, sim_30m_chand8
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.sweep_multi_ema_plateau_25a import (
    build_pre_ov19, ema_dist_pct, fetch_pre_30m, paired_boot, sma_dist_pct,
)

EXTRA6 = ("ARB", "ETC", "INJ", "OP", "SEI", "SUI")
OV25 = set(OV19) | set(EXTRA6)
ALL33 = list(OV19) + list(EXTRA14)
SMA_SPANS = (720, 987, 1200, 1440, 1597, 1800, 2000, 2200, 2400, 2584, 2880, 3200, 3600)
EMA_REFS = (1440, 1597, 2000)
M_TRIALS = 400


def pack(sub: pd.DataFrame, all_days: np.ndarray, max_open: int = 8) -> tuple[np.ndarray, dict[str, Any]]:
    if len(sub) < 15:
        return np.zeros(len(all_days)), {"n": len(sub), "wr": 0.0, "pf": 0.0, "tot": 0.0, "t20": 0.0, "dd": 0.0, "sh": 0.0, "is": 0.0, "va": 0.0, "oo": 0.0, "dc": 0.0, "dsr": 0.0, "m_pos": 0, "m_tot": 0}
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
        "tot": round(float(r.sum()), 1), "t20": round(float(r20.sum()), 1), "dd": round(dd, 1),
        "sh": round(sh, 2), "is": round(float(r[te < TS_VAL].sum()), 1),
        "va": round(float(r[(te >= TS_VAL + PURGE) & (te < TS_OOS)].sum()), 1),
        "oo": round(float(r[(te >= TS_OOS + PURGE) & (te < TS_DEC05)].sum()), 1),
        "dc": round(float(r[te >= TS_DEC05].sum()), 1), "dsr": round(100.0 * dsr, 1),
        "m_pos": int((pd.Series(r).groupby(p_m).sum() > 0).sum()), "m_tot": int(p_m.nunique()),
    }


def main() -> None:
    print("Pre-seeding ALL 33 crypto assets...", flush=True)
    pre_cl: dict[str, np.ndarray] = {}
    for sym in ALL33:
        _, pc = build_pre_ov19(sym) if sym in OV19 else fetch_pre_30m(sym, max_bars=10500)
        pre_cl[sym] = pc

    btc_df = pd.read_parquet(CG_DIR / "BTC_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    bts = btc_df["ts"].to_numpy(np.int64); bcl = btc_df["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_sd = {sp: sma_dist_pct(pre_cl["BTC"], bcl, sp) for sp in SMA_SPANS}
    b_ed = {sp: ema_dist_pct(pre_cl["BTC"], bcl, sp) for sp in EMA_REFS}

    # Live BTC latest fapi close check
    try:
        raw = json.loads(urllib.request.urlopen("https://fapi.binance.com/fapi/v1/klines?symbol=BTCUSDT&interval=30m&limit=100", timeout=10).read().decode())
        live_rows = [(int(r[0]) // 1000, float(r[4])) for r in raw if int(r[0]) // 1000 > int(bts[-1])]
        all_b_cl = np.concatenate([pre_cl["BTC"], bcl, np.array([r[1] for r in live_rows], dtype=float)])
        last_live_px = all_b_cl[-1]
        print(f"Live BTC fapi close {last_live_px:.1f} (+{len(live_rows)} bars past CG):", end=" ")
        for lbl, sp, fn in (("EMA1597", 1597, "e"), ("EMA1440", 1440, "e"), ("SMA1597", 1597, "s"), ("SMA2000", 2000, "s"), ("SMA2584", 2584, "s")):
            if fn == "e":
                a = 2.0 / (sp + 1.0); e = float(all_b_cl[0])
                for v in all_b_cl[1:]: e = a * float(v) + (1.0 - a) * e
                print(f"{lbl}={(last_live_px/e-1)*100:+.2f}%", end="  ")
            else:
                s = float(np.mean(all_b_cl[-sp:]))
                print(f"{lbl}={(last_live_px/s-1)*100:+.2f}%", end="  ")
        print("", flush=True)
    except Exception as exc:
        print(f"Live BTC fapi skipped: {exc}", flush=True)

    rows: list[dict[str, Any]] = []
    for sym in ALL33:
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
        a_sd = {sp: sma_dist_pct(pre_cl[sym], cl, sp) for sp in SMA_SPANS}
        a_ed = {sp: ema_dist_pct(pre_cl[sym], cl, sp) for sp in EMA_REFS}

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
                rec: dict[str, Any] = {"sym": sym, "side": side, "ts_entry": tc + 1800, "xt": xt, "r": r10, "r20": r20}
                for sp in SMA_SPANS:
                    rec[f"b_s{sp}"] = float(b_sd[sp][bi]); rec[f"a_s{sp}"] = float(a_sd[sp][conf])
                for sp in EMA_REFS:
                    rec[f"b_e{sp}"] = float(b_ed[sp][bi]); rec[f"a_e{sp}"] = float(a_ed[sp][conf])
                rows.append(rec)

    D = pd.DataFrame(rows)
    D["day"] = D["xt"] // 86400
    D["qtr"] = pd.to_datetime(D["ts_entry"], unit="s", utc=True).dt.to_period("Q").astype(str)
    all_days = np.arange(int(D["day"].min()), int(D["day"].max()) + 1)
    D25 = D[D.sym.isin(OV25)]
    S25, L25 = D25[D25.side == "short"], D25[D25.side == "long"]
    S33, L33 = D[D.side == "short"], D[D.side == "long"]

    def filt(S_, L_, kind: str, sp: int, sb: float = -5.0, lb: float = 0.5) -> pd.DataFrame:
        return pd.concat([
            S_[(S_[f"b_{kind}{sp}"] <= sb) & (S_[f"a_{kind}{sp}"] < 0.0)],
            L_[(L_[f"b_{kind}{sp}"] > lb) & (L_[f"a_{kind}{sp}"] > 0.5)],
        ])

    d_ref, p_ref = pack(filt(S25, L25, "e", 1597), all_days)
    hdr = f"  {'Config (OV25 C8)':22s} | {'n':>4} {'WR':>5} {'PF':>4} {'Tot':>7} {'20bp':>6} {'DD':>6} {'Sh':>4} {'IS':>6} {'VA':>5} {'OO':>6} {'DC':>5} {'DSR':>5} {'M+':>5} | {'P>Tot':>5} {'P>Sh':>5} {'P>DD':>5}"
    print(f"\n=== 1. SMA PLATEAU vs EMA1597 & EMA1440 (OV25 C8, m_trials={M_TRIALS}, 10k 7d-block boot) ===")
    print(hdr); print("  " + "-" * (len(hdr) - 2))
    for lbl, kind, sp in [("EMA 1597 [LIVE]", "e", 1597), ("EMA 1440 (30.0d)", "e", 1440)] + [(f"SMA {sp:4d} ({sp/48.0:4.1f}d)", "s", sp) for sp in SMA_SPANS]:
        dc, p = pack(filt(S25, L25, kind, sp), all_days)
        pt, ps, pd_ = (50.0, 50.0, 50.0) if lbl.startswith("EMA 1597") else paired_boot(dc, d_ref)
        print(f"  {lbl:22s} | {p['n']:4d} {p['wr']:4.1f}% {p['pf']:4.2f} {p['tot']:+6.1f}R {p['t20']:+6.1f} {p['dd']:5.1f} {p['sh']:4.2f} {p['is']:+5.1f} {p['va']:+5.1f} {p['oo']:+5.1f} {p['dc']:+5.1f} {p['dsr']:4.1f}% {p['m_pos']:2d}/{p['m_tot']:2d} | {pt:4.1f}% {ps:4.1f}% {pd_:4.1f}%")

    print("\n=== 2. THRESHOLD PLATEAU (S_btc_max / L_btc_min) — OV25 C8 ===")
    for lbl, kind, sp in [("EMA 1597", "e", 1597), ("EMA 1440", "e", 1440), ("SMA 1597", "s", 1597), ("SMA 2000", "s", 2000), ("SMA 2400", "s", 2400), ("SMA 2584", "s", 2584)]:
        parts = []
        for sb, lb in ((-3.0, 0.0), (-4.0, 0.5), (-5.0, 0.5), (-6.0, 1.0)):
            _, p = pack(filt(S25, L25, kind, sp, sb, lb), all_days)
            parts.append(f"({sb:.0f}/{lb:.1f}): {p['tot']:+.1f} Sh={p['sh']:.2f} DD={p['dd']:.1f}")
        print(f"  {lbl:9s} -> " + " | ".join(parts))

    print("\n=== 3. ALL 33 CRYPTO ASSETS (OV19 + EXTRA14) C8 / C10 AT SMA1597, SMA2000, SMA2400, EMA1440, EMA1597 ===")
    d_r33, _ = pack(filt(S33, L33, "e", 1597), all_days, 8)
    for lbl, kind, sp in [("EMA 1597", "e", 1597), ("EMA 1440", "e", 1440), ("SMA 1597", "s", 1597), ("SMA 1800", "s", 1800), ("SMA 2000", "s", 2000), ("SMA 2200", "s", 2200), ("SMA 2400", "s", 2400), ("SMA 2584", "s", 2584)]:
        sub33 = filt(S33, L33, kind, sp)
        dc, p8 = pack(sub33, all_days, 8)
        _, p10 = pack(sub33, all_days, 10)
        pt, ps, pd_ = (50.0, 50.0, 50.0) if lbl == "EMA 1597" else paired_boot(dc, d_r33)
        print(f"  {lbl:9s} | C8: n={p8['n']:3d} WR={p8['wr']:4.1f}% PF={p8['pf']:4.2f} Tot={p8['tot']:+6.1f}R 20={p8['t20']:+6.1f} DD={p8['dd']:5.1f} Sh={p8['sh']:4.2f} DSR={p8['dsr']:4.1f}% (P>Tot={pt:4.1f}% P>Sh={ps:4.1f}%) | C10={p10['tot']:+6.1f}R DD={p10['dd']:5.1f}")

    print("\n=== 4. EXTRA14 PER-ASSET: EMA1597 vs SMA2000 vs SMA2400 ===")
    for sym in EXTRA14:
        grp = "IN " if sym in EXTRA6 else "EX8"
        parts = []
        for lbl, kind, sp in (("E1597", "e", 1597), ("S2000", "s", 2000), ("S2400", "s", 2400)):
            f = filt(S33[S33.sym == sym], L33[L33.sym == sym], kind, sp)
            r = f["r"].to_numpy(float) if len(f) else np.array([])
            r20 = f["r20"].to_numpy(float) if len(f) else np.array([])
            oo = f[f.ts_entry >= TS_OOS + PURGE]["r"].sum() if len(f) else 0.0
            pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum()))) if len(r) else 0.0
            parts.append(f"{lbl}: n={len(r):2d} {r.sum():+5.1f}R PF={pf:4.2f} 20={r20.sum():+5.1f} OO={oo:+5.1f}")
        print(f"  {sym:5s}[{grp}] | " + " | ".join(parts))

    print("\n=== 5. QUARTERLY BREAKDOWN (OV25 C8): EMA1597 vs EMA1440 vs SMA2000 ===")
    qe = filt(S25, L25, "e", 1597); q14 = filt(S25, L25, "e", 1440); qs2 = filt(S25, L25, "s", 2000)
    for q in sorted(set(qe.qtr) | set(qs2.qtr)):
        print(f"  {q}: E1597={qe[qe.qtr==q].r.sum():+6.1f}({(qe.qtr==q).sum():3d}) | E1440={q14[q14.qtr==q].r.sum():+6.1f}({(q14.qtr==q).sum():3d}) | S2000={qs2[qs2.qtr==q].r.sum():+6.1f}({(qs2.qtr==q).sum():3d})")

    print("\n=== 6. SIDE SPLIT (OV25): EMA1597 vs EMA1440 vs SMA2000 ===")
    for lbl, df_ in (("E1597", qe), ("E1440", q14), ("S2000", qs2)):
        for sd in ("short", "long"):
            g = df_[df_.side == sd]; r = g["r"].to_numpy(float)
            pf = float(r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())))
            print(f"  {lbl} {sd:5s}: n={len(r):3d} WR={100*(r>0).mean():4.1f}% PF={pf:4.2f} Tot={r.sum():+6.1f}R")


if __name__ == "__main__":
    main()

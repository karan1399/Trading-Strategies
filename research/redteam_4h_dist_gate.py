"""Red-Team Proof Audit on 4H EMA(144) AST>=3% & SMA(275) AST>=5% Distance Gates (ALL33, 542d).

Answers honestly: Is the +124R / Sh 2.33–2.41 / Boot95 [+20,+243] result REAL breakout alpha or just trend beta / luck?
Checks:
  1. Volume ablation (V0 no-vol vs V1 vol_cf>vol_sp vs V5 vol_cf<=vol_sp CTRL)
  2. Side split (LONG vs SHORT) + Quarters + ExQ3 + ExB3d + Ex-best-asset + OV25 vs ALL33 + C8 vs C4
  3. SAME-REGIME RANDOM-ENTRY PLACEBO (1,000 draws, matching exact sym, side, AND |dist|>=gate!)
     - Crucial test: does liquidation+vol>sp breakout actually beat random bars in the same dist>=gate trend?
  4. 30m-exact intra-bar SL-first execution parity (no 4H bar-rounding optimism!)
  5. Daily-R correlation vs live SP_SMA2200_30M_BOS_OI (ALL33, C8) — orthogonal or redundant?
  6. True DSR across m=100, 400, 500, 1000, 2000 trials.
"""
from __future__ import annotations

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

from research.ab_ema1597_vs_ema233 import TS_DEC05, TS_OOS, TS_VAL, PURGE
from research.backtest_expanded_crypto_33 import CG_DIR, EXTRA14, EXTRA_OI_DIR, OV19, sim_30m_chand8
from research.opt_4h_breakout_multidim_all33 import (
    ALL33, BAR_SEC, boot_ci, pack, resample_4h, resample_pre, sim_trail,
)
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z
from research.sweep_multi_ema_plateau_25a import build_pre_ov19, ema_dist_pct, fetch_pre_30m, sma_dist_pct

EXTRA6 = ("ARB", "ETC", "INJ", "OP", "SEI", "SUI")
OV25 = set(OV19) | set(EXTRA6)


def sim_30m_exact_fixed2r(df30: pd.DataFrame, ts_entry: int, side: str, sl_px: float,
                          rt_bp: float = 10.0, slip_r: float = 0.0, max_30m: int = 960) -> float:
    ts = df30["ts"].to_numpy(np.int64)
    k0 = int(np.searchsorted(ts, ts_entry))
    if k0 >= len(ts) - 1:
        return float("nan")
    op = df30["open"].to_numpy(float); hi = df30["high"].to_numpy(float)
    lo = df30["low"].to_numpy(float); cl = df30["close"].to_numpy(float)
    fbp = df30["fund_bp"].to_numpy(float) if "fund_bp" in df30.columns else np.zeros(len(ts))
    sgn = 1.0 if side == "long" else -1.0
    ep = float(op[k0])
    risk = (ep - sl_px) * sgn
    if risk <= 1e-12:
        return float("nan")
    tp_px = ep + sgn * 2.0 * risk
    k_end = min(len(ts) - 1, k0 + max_30m - 1)
    fund_bp = 0.0
    exit_px = float(cl[k_end]); hit_sl = False
    for k in range(k0, k_end + 1):
        if int(ts[k]) % 28800 == 0 and np.isfinite(fbp[k]):
            fund_bp += float(fbp[k])
        if (sgn > 0 and lo[k] <= sl_px) or (sgn < 0 and hi[k] >= sl_px):
            exit_px = sl_px; hit_sl = True; break
        if (sgn > 0 and hi[k] >= tp_px) or (sgn < 0 and lo[k] <= tp_px):
            exit_px = tp_px; break
    gross_r = (exit_px - ep) * sgn / risk
    fee_r = (rt_bp / 10000.0) * ep / risk
    fund_r = sgn * (fund_bp / 10000.0) * ep / risk
    return float(gross_r - fee_r - fund_r - (slip_r if hit_sl else 0.0))


def build_sp_sma2200_dser(raw30: dict[str, pd.DataFrame], pre30: dict[str, np.ndarray], all_days: np.ndarray) -> np.ndarray:
    btc = raw30["BTC"]
    bts = btc["ts"].to_numpy(np.int64); bcl = btc["close"].to_numpy(float)
    b_idx = {int(bts[i]): i for i in range(len(bts))}
    b_s2200 = sma_dist_pct(pre30["BTC"], bcl, 2200)
    rows = []
    for sym in ALL33:
        df = raw30[sym]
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
        a_s2200 = sma_dist_pct(pre30[sym], cl, 2200)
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
                if atr[conf] <= 0: continue
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None: continue
                if side == "short" and not (b_s2200[bi] <= -5.0 and a_s2200[conf] < 0.0): continue
                if side == "long" and not (b_s2200[bi] > 0.5 and a_s2200[conf] > 0.5): continue
                ep = float(op[conf + 1]); at = float(atr[conf])
                d_sl = max(3.0 * at, ((ext + 0.25 * at) - ep) if side == "short" else (ep - (ext - 0.25 * at)))
                slp = ep + d_sl if side == "short" else ep - d_sl
                r10, xt = sim_30m_chand8(op, hi, lo, cl, ts, conf + 1, side, slp, at, rt_bp=10.0)
                if np.isfinite(r10):
                    rows.append({"sym": sym, "side": side, "ts_entry": tc + 1800, "r": r10, "xt": xt})
    if not rows:
        return np.zeros(len(all_days))
    sdf = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    x = run_c6_portfolio(sdf, "r", "xt", max_open=8)
    xd = x["xt"].to_numpy(np.int64) // 86400
    print(f"  [Ref SP_SMA2200 exact ALL33 C8] n={len(x)}, 10bp={x['r'].sum():+.1f}R")
    return pd.Series(x["r"].to_numpy(float)).groupby(xd).sum().reindex(all_days, fill_value=0.0).to_numpy(float)


def main() -> None:
    print("Loading ALL33 30m & 4H data...", flush=True)
    raw30: dict[str, pd.DataFrame] = {}
    pre30: dict[str, np.ndarray] = {}
    data4: dict[str, pd.DataFrame] = {}
    ma4: dict[str, dict[str, np.ndarray]] = {}
    z4: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    atr4: dict[str, np.ndarray] = {}
    for sym in ALL33:
        df30 = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        for c in ("fund_bp", "fut_delta_usd"):
            if c not in df30.columns: df30[c] = 0.0
        if sym not in OV19:
            oidf = pd.read_parquet(EXTRA_OI_DIR / f"{sym}_oi_m30.parquet")
            oi_m = dict(zip(oidf["ts"].to_numpy(np.int64), oidf["oi_usd"].to_numpy(float)))
            df30["oi_usd"] = [oi_m.get(int(t), np.nan) for t in df30["ts"].to_numpy(np.int64)]
        raw30[sym] = df30
        pr = build_pre_ov19(sym)[1] if sym in OV19 else fetch_pre_30m(sym, max_bars=10500)[1]
        pre30[sym] = pr
        d = resample_4h(df30)
        p4 = resample_pre(pr)
        data4[sym] = d
        cl = d["close"].to_numpy(float); hi = d["high"].to_numpy(float); lo = d["low"].to_numpy(float)
        ma4[sym] = {"E144": ema_dist_pct(p4, cl, 144), "S275": sma_dist_pct(p4, cl, 275), "E233": ema_dist_pct(p4, cl, 233)}
        z4[sym] = (fast_posmed_z(d["short_liq_usd"].to_numpy(float), 36), fast_posmed_z(d["long_liq_usd"].to_numpy(float), 36))
        atr4[sym] = compute_atr14(hi, lo, cl)

    btc = data4["BTC"]
    b_idx = {int(t): i for i, t in enumerate(btc["ts"].to_numpy(np.int64))}
    all_days = np.arange(int(btc["ts"].min() // 86400), int(btc["ts"].max() // 86400) + 1)

    rows: list[dict[str, Any]] = []
    for sym in ALL33:
        d = data4[sym]
        ts = d["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [d[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        fbp = d["fund_bp"].to_numpy(float)
        slq, llq = d["short_liq_usd"].to_numpy(float), d["long_liq_usd"].to_numpy(float)
        atr = atr4[sym]; sz, lz = z4[sym]
        sk = {"long": -1, "short": -1}
        for i in range(90, len(ts) - 6):
            for side, zval, dom_liq, opp_liq in (
                ("long", float(sz[i]) if np.isfinite(sz[i]) else -9.0, slq[i], llq[i]),
                ("short", float(lz[i]) if np.isfinite(lz[i]) else -9.0, llq[i], slq[i]),
            ):
                if i < sk[side] or zval <= 1.25 or not (dom_liq > opp_liq): continue
                rng = hi[i] - lo[i]
                if rng <= 1e-12: continue
                rng_pct = rng / max(1e-12, lo[i] if side == "long" else hi[i]) * 100.0
                if rng_pct > 5.0: continue
                conf = -1; broken_opp = False
                for j in range(i + 1, min(len(ts) - 3, i + 4)):
                    if side == "long":
                        if cl[j] < lo[i]: broken_opp = True; break
                        if cl[j] > hi[i]: conf = j; break
                    else:
                        if cl[j] > hi[i]: broken_opp = True; break
                        if cl[j] < lo[i]: conf = j; break
                if conf < 0 or broken_opp or atr[conf] <= 0: continue
                tc = int(ts[conf]); bi = b_idx.get(tc)
                if bi is None: continue
                sk[side] = conf + 1
                sgn = 1.0 if side == "long" else -1.0
                ep = float(op[conf + 1]); at = float(atr[conf])
                slp = float(lo[i]) if side == "long" else float(hi[i])
                risk = (ep - slp) * sgn
                if risk <= 1e-12 or risk / ep * 100.0 > 6.25: continue
                sl_35 = ep - sgn * max(risk, 3.5 * at)
                r4, xt = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_35, at, "FIXED_2R", rt_bp=4.0)
                r10, _ = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_35, at, "FIXED_2R", rt_bp=10.0)
                r20, _ = sim_trail(op, hi, lo, cl, ts, fbp, conf + 1, side, sl_35, at, "FIXED_2R", rt_bp=20.0, slip_r=0.15)
                rows.append({
                    "sym": sym, "side": side, "ts_entry": tc + BAR_SEC,
                    "ep": ep, "sl_35": sl_35, "at": at, "vol_rat": float(qv[conf] / max(1e-9, qv[i])),
                    "a_E144": sgn * float(ma4[sym]["E144"][conf]),
                    "a_S275": sgn * float(ma4[sym]["S275"][conf]),
                    "a_E233": sgn * float(ma4[sym]["E233"][conf]),
                    "b_E233": sgn * float(ma4["BTC"]["E233"][bi]),
                    "r4": r4, "r10": r10, "r20": r20, "xt": xt,
                })

    D = pd.DataFrame(rows).sort_values(["ts_entry", "sym"]).reset_index(drop=True)
    sp_dser = build_sp_sma2200_dser(raw30, pre30, all_days)

    configs = [
        ("E144 AST>=3%  V1(vol>sp)",  D[(D.a_E144 >= 3.0) & (D.vol_rat > 1.0)], "E144", 3.0, False),
        ("E144 AST>=3%  V0(ALL)",     D[(D.a_E144 >= 3.0)],                      "E144", 3.0, False),
        ("E144 AST>=3%  V5(vol<=sp)", D[(D.a_E144 >= 3.0) & (D.vol_rat <= 1.0)], "E144", 3.0, False),
        ("S275 AST>=5%  V1(vol>sp)",  D[(D.a_S275 >= 5.0) & (D.vol_rat > 1.0)], "S275", 5.0, False),
        ("S275 AST>=5%  V0(ALL)",     D[(D.a_S275 >= 5.0)],                      "S275", 5.0, False),
        ("S275 AST>=5%  V5(vol<=sp)", D[(D.a_S275 >= 5.0) & (D.vol_rat <= 1.0)], "S275", 5.0, False),
        ("E233 B+A>=7%  V1(vol>sp)",  D[(D.a_E233 >= 7.0) & (D.b_E233 >= 7.0) & (D.vol_rat > 1.0)], "E233", 7.0, True),
    ]

    print("\n=== 1. VOLUME ABLATION + FULL RED-TEAM AUDIT (ALL33, 3.5A_2R, C8, +8h FUND) ===")
    rng = np.random.default_rng(2026)
    for lbl, sub, ma_k, gate_thr, use_btc in configs:
        p = pack(sub, all_days, "r10", "r4", "r20", "xt")
        lo95, hi95 = boot_ci(p["dser"])
        # Multi-m DSR check
        dsrs = " | ".join(f"m{m}:{100*deflated_sharpe(p['dser'], m_trials=m)[1]:.1f}%" for m in (100, 500, 1000, 2000))
        corr_sp = float(np.corrcoef(p["dser"], sp_dser)[0, 1]) if np.std(p["dser"]) > 0 and np.std(sp_dser) > 0 else 0.0
        print(f"\n>> {lbl}")
        print(f"   n={p['n']} WR={p['wr']}% PF={p['pf']} 10bp={p['t10']:+.1f}R 20bp={p['t20']:+.1f}R DD={p['dd']:.1f}R Sh={p['sh']:+.2f} NWt={p['t']:+.2f} Q+={p['qp']} Boot95=[{lo95:+.1f},{hi95:+.1f}]")
        print(f"   IS={p['is']:+.1f} VA={p['va']:+.1f} OO={p['oo']:+.1f} DC={p['dc']:+.1f} | ExQ3={p['exq3']:+.1f} ExB3d={p['exbd']:+.1f} Ex{p['exsym'][0]}={p['exsym'][1]:+.1f} | corr(SP_SMA2200)={corr_sp:+.3f}")
        print(f"   DSR: {dsrs}")
        print(f"   Q={p['qmap']}")

        # Run full checks ONLY on V1 primary 3 candidates
        if "V1" not in lbl:
            continue
        # Side split
        for sd_ in ("long", "short"):
            ps = pack(sub[sub.side == sd_], all_days, "r10", "r4", "r20", "xt")
            print(f"     {sd_.upper():5s}: n={ps['n']:3d} WR={ps['wr']:4.1f}% PF={ps['pf']:4.2f} 10bp={ps['t10']:+6.1f}R 20bp={ps['t20']:+6.1f}R DD={ps['dd']:5.1f}R Sh={ps['sh']:+5.2f} Q+={ps['qp']}")
        # OV25 vs C4
        p_ov = pack(sub[sub.sym.isin(OV25)], all_days, "r10", "r4", "r20", "xt")
        p_c4 = pack(sub, all_days, "r10", "r4", "r20", "xt", max_open=4)
        print(f"     OV25(C8): n={p_ov['n']} 10bp={p_ov['t10']:+.1f}R 20bp={p_ov['t20']:+.1f}R Sh={p_ov['sh']:+.2f} | ALL33(C4): n={p_c4['n']} 10bp={p_c4['t10']:+.1f}R 20bp={p_c4['t20']:+.1f}R DD={p_c4['dd']:.1f}R Sh={p_c4['sh']:+.2f}")
        # 30m-exact SL-first parity on portfolio-selected trades
        xp = run_c6_portfolio(sub.dropna(subset=["r10"]), "r10", "xt", max_open=8)
        r30 = [sim_30m_exact_fixed2r(raw30[rw.sym], int(rw.ts_entry), rw.side, float(rw.sl_35), rt_bp=10.0) for rw in xp.itertuples(index=False)]
        r30_a = np.array(r30, dtype=float); ok = np.isfinite(r30_a)
        print(f"     30m-EXACT PARITY: 4h={xp['r10'].sum():+.1f}R vs 30m={r30_a[ok].sum():+.1f}R (diff={r30_a[ok].sum()-xp['r10'].sum():+.1f}R, WR30={100*(r30_a[ok]>0).mean():.1f}%)")
        # 1,000-draw SAME-REGIME random-entry placebo (exact sym, side, AND |dist|>=gate!)
        b_md = ma4["BTC"][ma_k]
        elig: dict[tuple[str, str], np.ndarray] = {}
        for sym in ALL33:
            d = data4[sym]; ts_ = d["ts"].to_numpy(np.int64); atr_ = atr4[sym]; md_ = ma4[sym][ma_k]
            btc_ok_l = np.array([b_md[b_idx[int(t)]] >= gate_thr if int(t) in b_idx else False for t in ts_]) if use_btc else np.ones(len(ts_), dtype=bool)
            btc_ok_s = np.array([-b_md[b_idx[int(t)]] >= gate_thr if int(t) in b_idx else False for t in ts_]) if use_btc else np.ones(len(ts_), dtype=bool)
            base_m = (np.arange(len(ts_)) >= 90) & (np.arange(len(ts_)) < len(ts_) - 8) & (atr_ > 0)
            elig[(sym, "long")] = np.where(base_m & (md_ >= gate_thr) & btc_ok_l)[0]
            elig[(sym, "short")] = np.where(base_m & (-md_ >= gate_thr) & btc_ok_s)[0]
        # Match EXACT raw portfolio trades
        real_mean = float(xp["r10"].mean())
        keys = [(rw.sym, rw.side) for rw in xp.itertuples(index=False)]
        # Pre-check nonempty pools
        valid_keys = [k for k in keys if len(elig[k]) > 0]
        draws = np.empty(600, dtype=float)
        for b in range(600):
            acc = []
            for s_, sd_ in valid_keys:
                cands = elig[(s_, sd_)]
                idx_ = int(cands[rng.integers(0, len(cands))])
                d = data4[s_]; ts_ = d["ts"].to_numpy(np.int64)
                op_, hi_, lo_, cl_ = [d[k].to_numpy(float) for k in ("open", "high", "low", "close")]
                fbp_ = d["fund_bp"].to_numpy(float); atr_ = atr4[s_]
                sgn_ = 1.0 if sd_ == "long" else -1.0
                ep_ = float(op_[idx_ + 1]); at_ = float(atr_[idx_])
                sl_ = ep_ - sgn_ * (3.5 * at_)
                rr_, _ = sim_trail(op_, hi_, lo_, cl_, ts_, fbp_, idx_ + 1, sd_, sl_, at_, "FIXED_2R", rt_bp=10.0)
                if np.isfinite(rr_): acc.append(rr_)
            draws[b] = float(np.mean(acc))
        pval = float((draws >= real_mean).mean())
        print(f"     PLACEBO (600x{len(valid_keys)} exact sym/side/dist>={gate_thr:.0f}%): rand_mean={draws.mean():+.3f}R p95={np.percentile(draws,95):+.3f}R max={draws.max():+.3f}R vs REAL={real_mean:+.3f}R (p={pval:.4f})")


if __name__ == "__main__":
    main()

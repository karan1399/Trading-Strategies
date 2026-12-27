"""Exact Tick-Ladder POC vs H/L BOS A/B Backtest (SP_EMA1597 PURE_OI, 19/19 assets, 518d: 2025-07-01..2026-11-30).

Uses TRUE Binance aggTrades 1-minute price-bucket ladder (`aggtrades_1m_ladder/monthly/{SYM}USDT/*.parquet`)
to compute exact 30m liquidation-spike bar:
  - POC  : price_bucket with max(buy_usd + sell_usd) across the 30 1m bars
  - VAH/VAL : exact 70% Value Area expanded from POC bucket by volume
  - VWAP : sum(buy_usd + sell_usd) / sum(buy_qty + sell_qty)
  - MID  : (high + low) / 2
Plus exact footprint signal flags (`cg_exh`, `cg_trap`, `cg_abs`) from `15M/*.parquet` on the spike bar!

Compares confirm triggers on IDENTICAL SP_EMA1597 PURE_OI spikes (TTL=12 x 30m = 6h, CHAND_3.25_TP8, exact 3m SL-first):
  1. HL_30M          : 30m close < spike_low (S) / > spike_high (L)  [CURRENT LIVE]
  2. POC_30M         : 30m close < POC (S) / > POC (L)
  3. POC_RECLAIM_30M : spike closed wrong side OR next 30m crosses back across POC (strict reclaim)
  4. VALVAH_30M      : 30m close < VAL (S) / > VAH (L)
  5. VWAP_30M        : 30m close < bar_VWAP (S) / > bar_VWAP (L)
  6. MID_30M         : 30m close < (H+L)/2 (S) / > (H+L)/2 (L)
  7. POC_3M          : 3m close < POC (S) / > POC (L)
  8. HL_OR_POC_30M   : 30m close < max/min? Wait: BOTH (i.e. HL + spike POC absorbed favorable half)
  9. Bonus: HL_30M conditioned on POC position inside spike bar (absorption tercile) + Footprint Exh/Trap/Abs tags!
"""
from __future__ import annotations

import datetime as dt
import sys
import warnings
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import TS_OOS, TS_VAL, PURGE, lookup_ema_for_ts30
from research.ab_user_3m_sl_trail_19a import (
    BF5_DIR, CG_DIR, SYMS_19, TS_START, TTL_SEC,
    load_3m_5m_from_1m, paired_day_boot, sim_3m_exit, summarize,
)
from research.exhaustive_coinglass_scan_542d import build_m30_ema_ext
from research.rea_reversal_70wr_lab import compute_atr14, fast_posmed_z

LAD_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "aggtrades_1m_ladder" / "monthly"
FP15_DIR = REPO / "historical_data" / "binance_footprint" / "15M"
TS_END_LAD = 1796083200  # 2026-12-01T00:00:00Z (last complete monthly ladder file is 2026-11)


def compute_poc_va_vwap_for_bars(sym: str, bar30_ts_list: list[int]) -> dict[int, dict[str, float]]:
    """Load ONLY monthly ladder files & ONLY the needed 30m spike bar timestamps."""
    if not bar30_ts_list:
        return {}
    by_month: dict[str, set[int]] = defaultdict(set)
    for t30 in bar30_ts_list:
        # Handle 30m bar spanning midnight/month safely (it starts at :00/:30, stays inside one UTC month)
        d = dt.datetime.fromtimestamp(t30, tz=dt.timezone.utc)
        by_month[f"{d.year:04d}-{d.month:02d}"].add(t30)
    out: dict[int, dict[str, float]] = {}
    for ym, t30_set in sorted(by_month.items()):
        p = LAD_DIR / f"{sym}USDT" / f"{sym}USDT_{ym}.parquet"
        if not p.exists():
            continue
        df = pd.read_parquet(p, columns=["bar_1m", "price_bucket", "buy_qty", "sell_qty", "buy_usd", "sell_usd"])
        b30 = (df["bar_1m"].to_numpy(np.int64) // 1800) * 1800
        mask = np.isin(b30, list(t30_set))
        if not mask.any():
            continue
        sub = df.loc[mask].copy()
        sub["b30"] = b30[mask]
        sub["usd"] = sub["buy_usd"] + sub["sell_usd"]
        sub["qty"] = sub["buy_qty"] + sub["sell_qty"]
        sub["d_usd"] = sub["buy_usd"] - sub["sell_usd"]
        for t30, g in sub.groupby("b30"):
            prof = g.groupby("price_bucket", sort=True)["usd"].sum()
            if prof.empty:
                continue
            prices = prof.index.to_numpy(float)
            vols = prof.to_numpy(float)
            tot_v = vols.sum()
            if tot_v <= 0:
                continue
            pi = int(np.argmax(vols))
            poc = float(prices[pi])
            # Exact 70% Value Area expansion from POC
            lo_i = hi_i = pi
            acc = vols[pi]
            target = 0.70 * tot_v
            m = len(vols)
            while acc < target and (lo_i > 0 or hi_i < m - 1):
                up_v = vols[hi_i + 1] if hi_i < m - 1 else -1.0
                dn_v = vols[lo_i - 1] if lo_i > 0 else -1.0
                if up_v >= dn_v:
                    hi_i += 1
                    acc += vols[hi_i]
                else:
                    lo_i -= 1
                    acc += vols[lo_i]
            val = float(prices[lo_i])
            vah = float(prices[hi_i])
            tot_q = float(g["qty"].sum())
            vwap = float(tot_v / tot_q) if tot_q > 0 else poc
            out[int(t30)] = {"poc": poc, "val": val, "vah": vah, "vwap": vwap, "delta_usd": float(g["d_usd"].sum()), "tot_usd": float(tot_v)}
    return out


def load_fp15_flags(sym: str, bar30_ts_list: list[int]) -> dict[int, dict[str, int]]:
    """Aggregate exact 15M CoinGlass footprint flags (abs/div/exh/trap/sdiv) onto each 30m spike bar."""
    p = FP15_DIR / f"{sym}USDT.parquet"
    if not p.exists() or not bar30_ts_list:
        return {}
    cols = ["ts", "cg_abs_b", "cg_abs_s", "cg_div_b", "cg_div_s", "cg_exh_b", "cg_exh_s", "cg_trap_b", "cg_trap_s", "cg_sdiv_b", "cg_sdiv_s"]
    df = pd.read_parquet(p, columns=cols)
    t_arr = df["ts"].to_numpy(np.int64)
    # Handle ms vs s defensively
    if t_arr.max() > 1e11:
        t_arr = t_arr // 1000
    b30 = (t_arr // 1800) * 1800
    mask = np.isin(b30, bar30_ts_list)
    if not mask.any():
        return {}
    sub = df.loc[mask].copy()
    sub["b30"] = b30[mask]
    out: dict[int, dict[str, int]] = {}
    for t30, g in sub.groupby("b30"):
        out[int(t30)] = {c: int((g[c].fillna(0) > 0).any()) for c in cols[1:]}
    return out


def main() -> None:
    print("Loading BTC EMA1597...", flush=True)
    b5_btc = pd.read_parquet(BF5_DIR / "BTCUSDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    btc_cg = pd.read_parquet(CG_DIR / "BTC_m30.parquet", columns=["ts", "close"]).sort_values("ts").reset_index(drop=True)
    bts30 = btc_cg["ts"].to_numpy(np.int64); bcl30 = btc_cg["close"].to_numpy(float)
    b_e1597 = lookup_ema_for_ts30(bts30, build_m30_ema_ext(b5_btc["ts"].to_numpy(np.int64), b5_btc["close"].to_numpy(float), bts30, bcl30, 1597), 1800)
    btc_ema_map = {int(bts30[i]): float((bcl30[i] / b_e1597[i] - 1.0) * 100.0) for i in range(len(bts30)) if np.isfinite(b_e1597[i])}

    modes = [
        "HL_30M",
        "POC_30M",
        "POC_RECLAIM_30M",
        "VALVAH_30M",
        "VWAP_30M",
        "MID_30M",
        "POC_3M",
        "POC_RECLAIM_3M",
        "POC_EXT25_30M",   # POC trigger + tighter EXT_PAD25 SL
    ]
    rows: list[dict[str, Any]] = []
    poc_diag_rows: list[dict[str, Any]] = []

    for sym in SYMS_19:
        print(f"Processing {sym}...", flush=True)
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        ts = df["ts"].to_numpy(np.int64)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        upw = (hi - np.maximum(op, cl)) / np.maximum(1e-12, hi - lo)
        fd = df["fut_delta_usd"].to_numpy(float)
        sd = df["spot_delta_usd"].to_numpy(float)
        sqv = df["spot_qvol"].to_numpy(float)
        prem_c = df["prem_close_bp"].to_numpy(float)
        oi = df["oi_usd"].to_numpy(float)
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd).rolling(8, min_periods=4).sum().to_numpy()
        fu_imb1 = np.where(qv > 0, fd / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd / sqv, np.nan)
        oi_c4 = pd.Series(oi).pct_change(4).to_numpy() * 100.0
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))

        b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
        a_e1597 = lookup_ema_for_ts30(ts, build_m30_ema_ext(b5["ts"].to_numpy(np.int64), b5["close"].to_numpy(float), ts, cl, 1597), 1800)
        ts30_to_i = {int(ts[k]): k for k in range(len(ts))}

        spikes: list[tuple[int, str]] = []
        for i in range(300, len(ts) - 5):
            if ts[i] < TS_START or ts[i] + 1800 >= TS_END_LAD:
                continue
            if np.isfinite(sz[i]) and sz[i] > 1.75 and fd4h[i] > 0 and sd4h[i] < 0 and prem_c[i] < 0 and upw[i] >= 0.35:
                spikes.append((i, "short"))
            if np.isfinite(lz[i]) and lz[i] > 1.75 and rsi[i] > 52.0 and np.isfinite(sp_imb1[i]) and np.isfinite(fu_imb1[i]) and sp_imb1[i] > fu_imb1[i] and np.isfinite(oi_c4[i]) and oi_c4[i] > 0.0:
                spikes.append((i, "long"))
        if not spikes:
            continue

        sp_ts_list = sorted({int(ts[i]) for i, _ in spikes})
        poc_map = compute_poc_va_vwap_for_bars(sym, sp_ts_list)
        fp_map = load_fp15_flags(sym, sp_ts_list)
        (ts3, op3, hi3, lo3, cl3), _ = load_3m_5m_from_1m(sym, TS_START - 3 * 86400)
        ts3_map = {int(ts3[k]): k for k in range(len(ts3))}

        # Test each trigger mode cleanly
        for mode in modes:
            is_3m = mode.endswith("_3M")
            skip_until = {"short": 0, "long": 0}
            for sp_i, side in spikes:
                sp_ts = int(ts[sp_i])
                if sp_ts < skip_until[side]:
                    continue
                pm = poc_map.get(sp_ts)
                if pm is None:
                    continue
                is_l = side == "long"
                sp_hi = float(hi[sp_i]); sp_lo = float(lo[sp_i]); sp_cl = float(cl[sp_i])
                sp_rng = max(1e-12, sp_hi - sp_lo)
                poc_px = pm["poc"]
                poc_pos = float(np.clip((poc_px - sp_lo) / sp_rng, 0.0, 1.0))  # 0=bottom, 1=top
                if mode == "HL_30M":
                    trig = sp_hi if is_l else sp_lo
                elif mode in ("POC_30M", "POC_RECLAIM_30M", "POC_3M", "POC_RECLAIM_3M", "POC_EXT25_30M"):
                    trig = poc_px
                elif mode == "VALVAH_30M":
                    trig = pm["vah"] if is_l else pm["val"]
                elif mode == "VWAP_30M":
                    trig = pm["vwap"]
                elif mode == "MID_30M":
                    trig = 0.5 * (sp_hi + sp_lo)
                else:
                    continue

                strict_reclaim = "RECLAIM" in mode
                sp_ext = sp_lo if is_l else sp_hi
                run_ext = sp_ext
                conf_close = -1
                conf_bar_c = np.nan
                bars_wait = 0
                prev_ok = (sp_cl < trig) if is_l else (sp_cl > trig)

                if not is_3m:
                    for j in range(sp_i + 1, min(len(ts) - 2, sp_i + 13)):
                        if is_l:
                            run_ext = min(run_ext, float(lo[j]))
                            hit = float(cl[j]) > trig and ((not strict_reclaim) or prev_ok)
                            prev_ok = float(cl[j]) <= trig
                        else:
                            run_ext = max(run_ext, float(hi[j]))
                            hit = float(cl[j]) < trig and ((not strict_reclaim) or prev_ok)
                            prev_ok = float(cl[j]) >= trig
                        if hit:
                            conf_close = int(ts[j]) + 1800
                            conf_bar_c = float(cl[j])
                            bars_wait = j - sp_i
                            break
                else:
                    sp_close = sp_ts + 1800
                    ks = int(np.searchsorted(ts3, sp_close, side="left"))
                    ke = int(np.searchsorted(ts3, sp_close + TTL_SEC - 180, side="right"))
                    for k in range(ks, min(len(ts3) - 2, ke)):
                        if is_l:
                            run_ext = min(run_ext, float(lo3[k]))
                            hit = float(cl3[k]) > trig and ((not strict_reclaim) or prev_ok)
                            prev_ok = float(cl3[k]) <= trig
                        else:
                            run_ext = max(run_ext, float(hi3[k]))
                            hit = float(cl3[k]) < trig and ((not strict_reclaim) or prev_ok)
                            prev_ok = float(cl3[k]) >= trig
                        if hit:
                            conf_close = int(ts3[k]) + 180
                            conf_bar_c = float(cl3[k])
                            bars_wait = max(1, (conf_close - sp_close) // 180)
                            break
                if conf_close < 0 or conf_close >= TS_END_LAD:
                    continue
                ref30 = ((conf_close - 1800) // 1800) * 1800
                ri = ts30_to_i.get(ref30)
                if ri is None or atr[ri] <= 0 or not np.isfinite(a_e1597[ri]):
                    continue
                bd15 = btc_ema_map.get(ref30)
                if bd15 is None:
                    continue
                ad15 = (conf_bar_c / float(a_e1597[ri]) - 1.0) * 100.0
                oi_cf = float(oi_c4[ri]) if np.isfinite(oi_c4[ri]) else np.nan
                if not np.isfinite(oi_cf):
                    continue
                if is_l and not (bd15 > 0.5 and ad15 > 0.5 and oi_cf >= 0.0):
                    continue
                if (not is_l) and not (bd15 <= -5.0 and ad15 < 0.0 and oi_cf <= -0.5):
                    continue

                k3_0 = ts3_map.get(conf_close)
                if k3_0 is None or k3_0 >= len(ts3) - 10:
                    continue
                skip_until[side] = conf_close + 1800
                ep = float(op3[k3_0])
                at = float(atr[ri])
                if mode == "POC_EXT25_30M":
                    dist = (ep - (run_ext - 0.25 * at)) if is_l else ((run_ext + 0.25 * at) - ep)
                else:
                    dist = max(3.0 * at, (ep - (run_ext - 0.25 * at)) if is_l else ((run_ext + 0.25 * at) - ep))
                if dist <= ep * 0.0005:
                    continue
                slp = ep - dist if is_l else ep + dist
                r10, xt = sim_3m_exit(ts3, op3, hi3, lo3, cl3, k3_0, side, slp, at, "CHAND_3.25_TP8", rt_bp=10.0)
                r20, _ = sim_3m_exit(ts3, op3, hi3, lo3, cl3, k3_0, side, slp, at, "CHAND_3.25_TP8", rt_bp=20.0, slip_r=0.15)
                rows.append({"mode": mode, "sym": sym, "side": side, "ts_entry": conf_close, "xt": xt, "r": r10, "r20": r20, "bars_wait": bars_wait, "poc_pos": poc_pos})
                if mode == "HL_30M":
                    fp = fp_map.get(sp_ts, {})
                    # Directional alignment: LONG wants exh_b/abs_b/trap_s/div_b/sdiv_b; SHORT wants exh_s/abs_s/trap_b/div_s/sdiv_s
                    poc_fav = (1.0 - poc_pos) if is_l else poc_pos  # >0.5 means POC sat near liquidation extreme!
                    poc_diag_rows.append({
                        "sym": sym, "side": side, "r": r10, "r20": r20, "poc_fav": poc_fav,
                        "fp_exh": fp.get("cg_exh_b" if is_l else "cg_exh_s", 0),
                        "fp_abs": fp.get("cg_abs_b" if is_l else "cg_abs_s", 0),
                        "fp_trap": fp.get("cg_trap_s" if is_l else "cg_trap_b", 0),
                        "fp_div": fp.get("cg_div_b" if is_l else "cg_div_s", 0),
                        "fp_sdiv": fp.get("cg_sdiv_b" if is_l else "cg_sdiv_s", 0),
                    })

    D = pd.DataFrame(rows)
    P = pd.DataFrame(poc_diag_rows)
    d_base = D[D["mode"] == "HL_30M"]
    print(f"\n=== 1. TRIGGER LEVEL A/B (TRUE TICK-LADDER POC/VA/VWAP, SP_EMA1597 PURE_OI, 19A, 518d, C6, 3m SL-first) ===")
    out_rows = []
    for m in modes:
        sub = D[D["mode"] == m]
        pk = summarize(sub, "r", "xt", col_r20="r20")
        pb = 50.0 if m == "HL_30M" else paired_day_boot(d_base, sub, n_boot=5000)
        med_w = float(sub["bars_wait"].median()) if len(sub) else 0.0
        out_rows.append({"mode": m, **pk, "med_wait": med_w, "p_gt_hl": pb})
    odf = pd.DataFrame(out_rows).sort_values("tot", ascending=False).reset_index(drop=True)
    for _, x in odf.iterrows():
        print(f"  {x['mode']:16s} | n={int(x['n']):3d} WR={x['wr']:4.1f}% PF={x['pf']:4.2f} Tot={x['tot']:+6.1f}R (20bp:{x['tot20']:+6.1f}) exBD={x['ex_bd']:+5.1f} DD={x['dd']:5.1f} | IS={x['is']:+5.1f} VA={x['va']:+5.1f} OO={x['oo']:+5.1f} | w={x['med_wait']:.1f}b | DSR={x['dsr']:4.1f}% P>HL={x['p_gt_hl']:4.1f}%")

    print("\n=== 2. SPLIT BY SIDE (SHORT vs LONG) — HL_30M vs POC_30M vs POC_RECLAIM_30M vs VWAP_30M ===")
    for sd in ("short", "long"):
        print(f"  --- {sd.upper()} ---")
        for m in ("HL_30M", "POC_30M", "POC_RECLAIM_30M", "VALVAH_30M", "VWAP_30M", "MID_30M"):
            sub = D[(D["mode"] == m) & (D["side"] == sd)]
            if len(sub) < 5:
                continue
            r = sub["r"].to_numpy(float); r20 = sub["r20"].to_numpy(float)
            gw = r[r > 0].sum(); gl = abs(r[r < 0].sum())
            pf = gw / gl if gl > 1e-9 else 99.0
            print(f"    {m:16s} | n={len(r):3d} WR={100*(r>0).mean():4.1f}% PF={pf:4.2f} Avg={r.mean():+.3f}R Tot={r.sum():+6.1f}R (20bp:{r20.sum():+6.1f})")

    if len(P) >= 30:
        print("\n=== 3. BONUS: POC POSITION & FOOTPRINT FLAGS ON HL_30M SPIKE BAR (un-capped) ===")
        P["poc_q"] = pd.cut(P["poc_fav"], [-0.01, 0.33, 0.67, 1.01], labels=["AWAY(0-33%)", "MID(33-67%)", "NEAR_LIQ_EXT(67-100%)"])
        for lbl, g in P.groupby("poc_q", observed=False):
            r = g["r"].to_numpy(float)
            gw = r[r > 0].sum(); gl = abs(r[r < 0].sum())
            print(f"  POC {str(lbl):22s}: n={len(r):3d} WR={100*(r>0).mean():4.1f}% PF={gw/max(1e-9,gl):4.2f} Avg={r.mean():+.3f}R Tot={r.sum():+6.1f}R")
        for col in ("fp_exh", "fp_abs", "fp_trap", "fp_div", "fp_sdiv"):
            g1 = P[P[col] == 1]["r"].to_numpy(float)
            g0 = P[P[col] == 0]["r"].to_numpy(float)
            p1 = g1[g1 > 0].sum() / max(1e-9, abs(g1[g1 < 0].sum())) if len(g1) else 0.0
            p0 = g0[g0 > 0].sum() / max(1e-9, abs(g0[g0 < 0].sum())) if len(g0) else 0.0
            print(f"  {col:8s}=1: n={len(g1):3d} Avg={g1.mean() if len(g1) else 0:+.3f}R PF={p1:4.2f} Tot={g1.sum():+6.1f}R | =0: n={len(g0):3d} Avg={g0.mean() if len(g0) else 0:+.3f}R PF={p0:4.2f} Tot={g0.sum():+6.1f}R")

    out_csv = REPO / "research" / "ab_poc_vs_hl_bos_19a.csv"
    odf.to_csv(out_csv, index=False)
    print(f"\nSaved -> {out_csv}")


if __name__ == "__main__":
    main()

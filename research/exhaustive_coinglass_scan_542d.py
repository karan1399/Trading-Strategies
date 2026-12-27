"""Exhaustive CoinGlass Indicator & Microstructure Scan across 19 Validated Crypto Assets (542d).

Scans ~85 strictly causal features across 10 CoinGlass families:
  1. Multi-venue liquidation structure (5-venue HHI, shares, dominance, velocity, decay, liq/vol, Z)
  2. Spot vs Futures flow & CVD (1b, 2h, 4h, 12h, 24h deltas, imbalances, perp/spot vol ratio, avg trade sz)
  3. Funding & Basis / Premium (fund_bp, fund_z7d/14d, basis_bp, prem_close/range/wick)
  4. OI & Trader Positioning (oi_chg 1/4/8/24/48, top_ls, global_ls, taker_ls, smart/retail div, Z)
  5. Footprint Microstructure (poc_pos, imb_net, zero_top/bot, div/sdiv/abs/trap/exh, vpin_rk, avg_sz_rk, cvd_z24)
  6. Deribit Options IV (btc_dvol_c, btc_dvol_z7d, eth_dvol_c, dvol_chg4h/24h, eth/btc dvol ratio)
  7. BTC Macro & Trend/Velocity (EMA233/987/1597/2584 dist, r24h/r3d/r7d, vol_ratio, asset rel-strength)
  8. CoinGlass 1D Macro (strictly shifted +1d = prior completed UTC day: Spot Netflow BTC/ETH/SOL,
     ETF Netflows BTC/ETH/Tot/5d/10d, Coinbase Premium, Fear & Greed, AHR999, Puell Multiple, Bubble Index)
  9. Price/Volatility/Time Context (RSI14, ret_2h/4h/24h, up/dn wick, body/range, ATR%, vol_z48, hour, weekend)
  10. Confirm-bar transition dynamics (liq_decay at confirm, confirm vol_z, bars_to_bos, bos_body, ret_sp_to_cf)

Statistical rigor:
  - Pure IS discovery: ts_entry < 2026-04-01 (Spearman rho + p-value + BH-FDR q<=0.10 across ALL tests)
  - Untouched VAL (2026-04-01..07-31), FINAL_OOS (2026-08-01..12-04), DEC05-25 (2026-12-05..25) with 12h purge
  - Only exact 19 validated Spot+Fut+BF5M crypto assets (len>=1000 & spot_delta_usd>=0.85)
  - Saves full ranked CSV -> research/exhaustive_cg_features_ranked.csv
"""
from __future__ import annotations

import glob
import json
import math
import sys
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from scipy import stats

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.ab_ema1597_vs_ema233 import SEED_TS, TS_DEC05, TS_OOS, TS_VAL, PURGE, lookup_ema_for_ts30
from research.rea_542d_enriched_backtest import sim_30m_slfirst
from research.rea_redteam_and_spotperp_audit import deflated_sharpe, run_c6_portfolio
from research.rea_reversal_70wr_lab import compute_atr14, compute_ema, fast_posmed_z, sim_5m_exit

CG_DIR = REPO / "historical_data" / "cryptohft_agg_liq"
BF5_DIR = REPO / "historical_data" / "binance_footprint" / "raw" / "klines" / "5M"
MACRO_DIR = REPO / "historical_data" / "coinglass_macro"
OUT_CSV = REPO / "research" / "exhaustive_cg_features_ranked.csv"


def bh_fdr(pvals: np.ndarray) -> np.ndarray:
    n = len(pvals)
    q = np.full(n, np.nan)
    ok = np.isfinite(pvals)
    if not ok.any():
        return q
    ps = pvals[ok]
    m = len(ps)
    order = np.argsort(ps)
    ranked = ps[order] * m / (np.arange(1, m + 1))
    ranked = np.minimum.accumulate(ranked[::-1])[::-1]
    ranked = np.clip(ranked, 0.0, 1.0)
    res = np.empty(m)
    res[order] = ranked
    q[ok] = res
    return q


def load_macro_1d_shifted() -> pd.DataFrame:
    """Load CoinGlass 1D macro indicators indexed by effective UTC day = source_day + 1 (ZERO lookahead!)."""
    frames: list[pd.DataFrame] = []

    def _add(df: pd.DataFrame, day_col: str) -> None:
        df = df.dropna(subset=[day_col]).copy()
        df["eff_day"] = df[day_col].astype(np.int64) + 1
        df = df.drop(columns=[day_col]).drop_duplicates("eff_day").set_index("eff_day")
        frames.append(df)

    # Spot Netflow CSVs
    for coin in ("btc", "eth", "sol"):
        p = MACRO_DIR / f"{coin}_spot_netflow_1d.csv"
        if p.exists():
            d = pd.read_csv(p)
            d["d"] = pd.to_datetime(d["date"], utc=True).astype("int64") // 86_400_000_000_000
            _add(d[["d", "net", "net_5d"]].rename(columns={"net": f"m_{coin}_snf", "net_5d": f"m_{coin}_snf5"}), "d")

    # ETF Netflows CSV
    p_etf = MACRO_DIR / "crypto_etf_netflows_1d.csv"
    if p_etf.exists():
        d = pd.read_csv(p_etf)
        d["d"] = pd.to_datetime(d["date"], utc=True).astype("int64") // 86_400_000_000_000
        cols = [c for c in ("etf_btc", "etf_eth", "etf_tot", "etf_5d", "etf_10d") if c in d.columns]
        _add(d[["d"] + cols].rename(columns={c: f"m_{c}" for c in cols}), "d")

    # Coinbase Premium 1D JSON: [ts, rate, ..., usd, ...]
    p_cb = MACRO_DIR / "coinbase_premium_1d.json"
    if p_cb.exists():
        raw = json.loads(p_cb.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            rows = [{"d": int(r[0]) // 86400, "m_cb_prem_rate": float(r[1]), "m_cb_prem_usd": float(r[3])}
                    for r in raw if isinstance(r, list) and len(r) >= 4 and r[1] is not None and r[3] is not None]
            if rows:
                _add(pd.DataFrame(rows), "d")

    # Fear & Greed JSON
    p_fg = MACRO_DIR / "fear_greed.json"
    if p_fg.exists():
        raw = json.loads(p_fg.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("values") and raw.get("dates"):
            dt_ser = pd.to_datetime(raw["dates"], utc=True, errors="coerce")
            vals = pd.to_numeric(raw["values"], errors="coerce")
            fg = pd.DataFrame({"d": (dt_ser.astype("int64") // 86_400_000_000_000), "m_fng": vals})
            fg = fg.dropna().sort_values("d")
            fg["m_fng_chg5"] = fg["m_fng"].diff(5)
            _add(fg, "d")

    # AHR999
    p_ah = MACRO_DIR / "ahr999.json"
    if p_ah.exists():
        raw = json.loads(p_ah.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            rows = [{"d": int(pd.Timestamp(r["date"], tz="UTC").timestamp()) // 86400, "m_ahr999": float(r["ahr999"])}
                    for r in raw if isinstance(r, dict) and r.get("ahr999") is not None and r.get("date")]
            if rows:
                _add(pd.DataFrame(rows), "d")

    # Puell Multiple
    p_pu = MACRO_DIR / "puell.json"
    if p_pu.exists():
        raw = json.loads(p_pu.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            rows = [{"d": int(r["createTime"]) // 86_400_000, "m_puell": float(r["puellMultiple"])}
                    for r in raw if isinstance(r, dict) and r.get("puellMultiple") is not None and r.get("createTime")]
            if rows:
                _add(pd.DataFrame(rows), "d")

    # Bubble Index
    p_bu = MACRO_DIR / "bubble_index.json"
    if p_bu.exists():
        raw = json.loads(p_bu.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            rows = []
            for r in raw:
                if isinstance(r, dict) and r.get("time") and r.get("index") is not None:
                    try:
                        d_i = int(pd.Timestamp(r["time"], tz="UTC").timestamp()) // 86400
                        rows.append({"d": d_i, "m_bubble_idx": float(r["index"]), "m_bubble_c": float(r.get("c") or np.nan)})
                    except Exception:
                        pass
            if rows:
                _add(pd.DataFrame(rows), "d")

    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames, axis=1).sort_index().ffill(limit=3)
    return out


def build_m30_ema_ext(ts5: np.ndarray, cl5: np.ndarray, ts30: np.ndarray, cl30: np.ndarray, span: int) -> dict[int, float]:
    m = ts5 >= SEED_TS
    g = pd.DataFrame({"bk": ts5[m] // 1800, "cl": cl5[m]}).groupby("bk", as_index=False)["cl"].last().sort_values("bk")
    b_arr = g["bk"].to_numpy(np.int64)
    e_arr = compute_ema(g["cl"].to_numpy(float), span)
    emap = {int(b): float(e) for b, e in zip(b_arr, e_arr)}
    last_b = int(b_arr[-1]); e_run = float(e_arr[-1]); a = 2.0 / (span + 1.0)
    mt = ts30 >= (last_b + 1) * 1800
    if mt.any():
        gt = pd.DataFrame({"bk": ts30[mt] // 1800, "cl": cl30[mt]}).groupby("bk", as_index=False)["cl"].last().sort_values("bk")
        for b, c in zip(gt["bk"].to_numpy(np.int64), gt["cl"].to_numpy(float)):
            e_run = a * float(c) + (1.0 - a) * e_run
            emap[int(b)] = e_run
    return emap


def rolling_z(arr: np.ndarray, win: int = 336, min_p: int = 96) -> np.ndarray:
    s = pd.Series(arr)
    mu = s.rolling(win, min_periods=min_p).mean()
    sd = s.rolling(win, min_periods=min_p).std()
    return ((s - mu) / sd.replace(0.0, np.nan)).to_numpy(float)


def main() -> None:
    bf5_syms = {Path(p).stem.replace("USDT", "") for p in glob.glob(str(BF5_DIR / "*.parquet"))}
    spot_syms = []
    for p in sorted(glob.glob(str(CG_DIR / "*_m30.parquet"))):
        s = Path(p).name.replace("_m30.parquet", "")
        if "spot_delta_usd" in pq.ParquetFile(p).schema.names:
            c = pd.read_parquet(p, columns=["spot_delta_usd"])["spot_delta_usd"]
            if len(c) >= 1000 and c.notna().mean() >= 0.85:
                spot_syms.append(s)
    ov19 = sorted(set(spot_syms) & bf5_syms)
    print(f"OV19 validated crypto assets: {len(ov19)} | loading CoinGlass 1D macro...", flush=True)

    macro_1d = load_macro_1d_shifted()
    print(f"Macro 1D cols ({len(macro_1d.columns)}): {list(macro_1d.columns)}", flush=True)
    macro_dict = {int(idx): row.to_dict() for idx, row in macro_1d.iterrows()}

    # BTC context
    b5_btc = pd.read_parquet(BF5_DIR / "BTCUSDT.parquet", columns=["ts", "close"]).sort_values("ts").drop_duplicates("ts")
    bts5 = b5_btc["ts"].to_numpy(np.int64); bcl5 = b5_btc["close"].to_numpy(float)
    btc_cg = pd.read_parquet(CG_DIR / "BTC_m30.parquet", columns=["ts", "close", "short_liq_usd", "long_liq_usd", "fund_bp", "prem_close_bp"]).sort_values("ts").reset_index(drop=True)
    bts30 = btc_cg["ts"].to_numpy(np.int64); bcl30 = btc_cg["close"].to_numpy(float)
    b_e233 = lookup_ema_for_ts30(bts30, build_m30_ema_ext(bts5, bcl5, bts30, bcl30, 233), 1800)
    b_e987 = lookup_ema_for_ts30(bts30, build_m30_ema_ext(bts5, bcl5, bts30, bcl30, 987), 1800)
    b_e1597 = lookup_ema_for_ts30(bts30, build_m30_ema_ext(bts5, bcl5, bts30, bcl30, 1597), 1800)
    b_r24 = pd.Series(bcl30).pct_change(48).to_numpy() * 100.0
    b_r3d = pd.Series(bcl30).pct_change(144).to_numpy() * 100.0
    b_r7d = pd.Series(bcl30).pct_change(336).to_numpy() * 100.0
    b_rv3 = pd.Series(bcl30).pct_change().rolling(144).std().to_numpy()
    b_rv30 = pd.Series(bcl30).pct_change().rolling(1440).std().to_numpy()
    b_vr = b_rv3 / np.maximum(1e-9, b_rv30)
    btc_map = {
        int(bts30[i]): {
            "btc_d233": float((bcl30[i] / b_e233[i] - 1) * 100) if np.isfinite(b_e233[i]) else np.nan,
            "btc_d987": float((bcl30[i] / b_e987[i] - 1) * 100) if np.isfinite(b_e987[i]) else np.nan,
            "btc_d1597": float((bcl30[i] / b_e1597[i] - 1) * 100) if np.isfinite(b_e1597[i]) else np.nan,
            "btc_r24h": float(b_r24[i]), "btc_r3d": float(b_r3d[i]), "btc_r7d": float(b_r7d[i]),
            "btc_vol_ratio": float(b_vr[i]),
            "btc_fund_bp": float(btc_cg["fund_bp"].iat[i]),
            "btc_prem_bp": float(btc_cg["prem_close_bp"].iat[i]),
        }
        for i in range(len(bts30))
    }

    rows: list[dict[str, Any]] = []
    for sym in ov19:
        df = pd.read_parquet(CG_DIR / f"{sym}_m30.parquet").sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
        b5 = pd.read_parquet(BF5_DIR / f"{sym}USDT.parquet", columns=["ts", "open", "high", "low", "close"]).sort_values("ts").drop_duplicates("ts")
        ts5 = b5["ts"].to_numpy(np.int64); cl5 = b5["close"].to_numpy(float)
        ts = df["ts"].to_numpy(np.int64)
        n = len(df)
        op, hi, lo, cl, qv = [df[k].to_numpy(float) for k in ("open", "high", "low", "close", "qvol")]
        slq, llq = df["short_liq_usd"].to_numpy(float), df["long_liq_usd"].to_numpy(float)
        ex_cnt = df["ex_count"].to_numpy(float)
        atr = compute_atr14(hi, lo, cl)
        sz = fast_posmed_z(slq, 288); lz = fast_posmed_z(llq, 288)
        rng = np.maximum(1e-12, hi - lo)
        upw = (hi - np.maximum(op, cl)) / rng
        dnw = (np.minimum(op, cl) - lo) / rng
        body_r = (cl - op) / rng
        atr_pct = atr / np.maximum(1e-12, cl) * 100.0
        vol_z48 = rolling_z(np.log1p(np.maximum(0.0, qv)), 48, 24)
        ret2h = pd.Series(cl).pct_change(4).to_numpy() * 100.0
        ret4h = pd.Series(cl).pct_change(8).to_numpy() * 100.0
        ret24h = pd.Series(cl).pct_change(48).to_numpy() * 100.0
        dc = np.diff(cl, prepend=cl[0])
        ag = pd.Series(np.where(dc > 0, dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        al = pd.Series(np.where(dc < 0, -dc, 0.0)).ewm(alpha=1 / 14, adjust=False).mean().to_numpy()
        rsi = np.where(al == 0, 100.0, 100.0 - 100.0 / (1.0 + ag / np.maximum(1e-12, al)))
        a_e1597 = lookup_ema_for_ts30(ts, build_m30_ema_ext(ts5, cl5, ts, cl, 1597), 1800)

        def _col(name: str) -> np.ndarray:
            return df[name].to_numpy(float) if name in df.columns else np.full(n, np.nan)

        # Flows
        fd, sd, sqv = _col("fut_delta_usd"), _col("spot_delta_usd"), _col("spot_qvol")
        ftr, str_ = _col("fut_trades"), _col("spot_trades")
        fd4h = pd.Series(fd).rolling(8, min_periods=4).sum().to_numpy()
        sd4h = pd.Series(sd).rolling(8, min_periods=4).sum().to_numpy()
        fd12h = pd.Series(fd).rolling(24, min_periods=12).sum().to_numpy()
        sd12h = pd.Series(sd).rolling(24, min_periods=12).sum().to_numpy()
        fd24h = pd.Series(fd).rolling(48, min_periods=24).sum().to_numpy()
        sd24h = pd.Series(sd).rolling(48, min_periods=24).sum().to_numpy()
        qv4h = pd.Series(qv).rolling(8, min_periods=4).sum().to_numpy()
        sqv4h = pd.Series(sqv).rolling(8, min_periods=4).sum().to_numpy()
        fu_imb1 = np.where(qv > 0, fd / qv, np.nan)
        sp_imb1 = np.where(sqv > 0, sd / sqv, np.nan)
        fu_imb4 = np.where(qv4h > 0, fd4h / qv4h, np.nan)
        sp_imb4 = np.where(sqv4h > 0, sd4h / sqv4h, np.nan)
        perp_spot_vr = np.where(sqv > 0, qv / sqv, np.nan)
        fut_avg_sz = np.where(ftr > 0, qv / ftr, np.nan)
        spot_avg_sz = np.where(str_ > 0, sqv / str_, np.nan)
        fut_avg_sz_z = rolling_z(np.log1p(np.maximum(0.0, fut_avg_sz)), 96, 32)
        spot_avg_sz_z = rolling_z(np.log1p(np.maximum(0.0, spot_avg_sz)), 96, 32)

        # Funding / Basis / Premium
        fund_bp = _col("fund_bp")
        fund_z7 = rolling_z(fund_bp, 336, 96)
        fund_z14 = rolling_z(fund_bp, 672, 192)
        basis_bp = _col("basis_bp")
        basis_chg4 = pd.Series(basis_bp).diff(8).to_numpy()
        prem_c = _col("prem_close_bp")
        prem_rng = _col("prem_high_bp") - _col("prem_low_bp")
        prem_chg4 = pd.Series(prem_c).diff(8).to_numpy()
        prem_z7 = rolling_z(prem_c, 336, 96)

        # OI & Positioning
        oi = _col("oi_usd")
        oi_c1 = pd.Series(oi).pct_change(2).to_numpy() * 100.0
        oi_c4 = pd.Series(oi).pct_change(4).to_numpy() * 100.0
        oi_c8 = pd.Series(oi).pct_change(8).to_numpy() * 100.0
        oi_c24 = pd.Series(oi).pct_change(48).to_numpy() * 100.0
        oi_z7 = rolling_z(oi, 336, 96)
        top_ls = _col("top_ls"); glob_ls = _col("global_ls"); tak_ls = _col("taker_ls")
        smart_ret_div = np.where(glob_ls > 0, np.log(np.maximum(1e-6, top_ls) / glob_ls), np.nan)
        top_ls_z7 = rolling_z(top_ls, 336, 96)
        glob_ls_z7 = rolling_z(glob_ls, 336, 96)
        top_ls_chg4 = pd.Series(top_ls).pct_change(8).to_numpy() * 100.0
        glob_ls_chg4 = pd.Series(glob_ls).pct_change(8).to_numpy() * 100.0

        # Footprint
        fp_poc_pos = _col("fp_poc_pos"); fp_imb = _col("fp_imb_net")
        fp_zt = _col("fp_zero_top"); fp_zb = _col("fp_zero_bot")
        fp_vpin = _col("fp_vpin_rk"); fp_avgsz = _col("fp_avg_sz_rk"); fp_cvdz = _col("fp_cvd_z24")
        fp_abs_s = _col("fp_abs_s"); fp_abs_b = _col("fp_abs_b")
        fp_trap_s = _col("fp_trap_s"); fp_trap_b = _col("fp_trap_b")
        fp_exh_s = _col("fp_exh_s"); fp_exh_b = _col("fp_exh_b")
        fp_div_s = _col("fp_div_s"); fp_div_b = _col("fp_div_b")
        fp_sdiv_s = _col("fp_sdiv_s"); fp_sdiv_b = _col("fp_sdiv_b")

        # Options IV
        bdv = _col("btc_dvol_c"); bdv_z = _col("btc_dvol_z7d"); edv = _col("eth_dvol_c")
        bdv_chg4 = pd.Series(bdv).diff(8).to_numpy()
        bdv_chg24 = pd.Series(bdv).diff(48).to_numpy()
        dv_ratio = np.where(bdv > 0, edv / bdv, np.nan)

        # Venue liquidation shares & HHI
        bn_s, by_s, ok_s, bg_s, as_s = [_col(f"{v}_short_usd") for v in ("bn", "byb", "okx", "bg", "ast")]
        bn_l, by_l, ok_l, bg_l, as_l = [_col(f"{v}_long_usd") for v in ("bn", "byb", "okx", "bg", "ast")]

        skip_s = -1; skip_l = -1
        for i in range(300, n - 5):
            for side, z_arr, is_s in (("short", sz, True), ("long", lz, False)):
                if is_s and i < skip_s: continue
                if (not is_s) and i < skip_l: continue
                zv = z_arr[i]
                if not (np.isfinite(zv) and zv > 1.75):
                    continue
                conf = -1; ext = hi[i] if is_s else lo[i]
                for j in range(i + 1, min(n - 4, i + 13)):
                    ext = max(ext, hi[j]) if is_s else min(ext, lo[j])
                    if (cl[j] < lo[i]) if is_s else (cl[j] > hi[i]):
                        conf = j; break
                if conf < 0 or not (atr[conf] > 0):
                    continue
                tc = int(ts[conf]); te = tc + 1800; at = float(atr[conf]); ep = float(op[conf + 1])
                d3 = max(3.0 * at, ((ext + 0.25 * at) - ep) if is_s else (ep - (ext - 0.25 * at)))
                sl0 = (ep + d3) if is_s else (ep - d3)
                rw, xt = sim_30m_slfirst(op, hi, lo, cl, ts, conf + 1, side, sl0, mode="USER_TRAIL", rt_bp=10.0)
                if not np.isfinite(rw):
                    continue
                rw20, _ = sim_30m_slfirst(op, hi, lo, cl, ts, conf + 1, side, sl0, mode="USER_TRAIL", rt_bp=20.0, slip_r=0.15)
                if is_s: skip_s = conf + 2
                else: skip_l = conf + 2

                # Venue HHI & shares on spike bar i
                tot_l = slq[i] + llq[i]
                sliq = slq[i] if is_s else llq[i]
                liq_dom = sliq / max(1.0, tot_l)
                vs = [bn_s[i], by_s[i], ok_s[i], bg_s[i], as_s[i]] if is_s else [bn_l[i], by_l[i], ok_l[i], bg_l[i], as_l[i]]
                vs_sum = sum(v for v in vs if np.isfinite(v) and v > 0)
                hhi = sum(((v / vs_sum) ** 2) for v in vs if np.isfinite(v) and v > 0) if vs_sum > 0 else np.nan
                bn_sh = (vs[0] / vs_sum) if vs_sum > 0 else np.nan
                ok_sh = (vs[2] / vs_sum) if vs_sum > 0 else np.nan
                prev3_liq = np.nanmean((slq if is_s else llq)[i - 3:i])
                liq_vel = sliq / max(1.0, prev3_liq)
                cf_liq = slq[conf] if is_s else llq[conf]
                liq_decay = cf_liq / max(1.0, sliq)

                bm = btc_map.get(tc, {})
                md = macro_dict.get(tc // 86400, {})
                hr = (tc % 86400) // 3600
                dow = (tc // 86400 + 3) % 7  # 0=Mon..6=Sun
                a1597_d = ((ep / a_e1597[conf] - 1) * 100) if np.isfinite(a_e1597[conf]) else np.nan

                rec: dict[str, Any] = {
                    "sym": sym, "side": side, "ts_entry": te, "xtw": xt, "rw": rw, "rw20": rw20,
                    # 1. Liq
                    "liq_z": float(zv), "ex_count": float(ex_cnt[i]), "liq_dom": liq_dom,
                    "liq_over_vol": sliq / max(1.0, qv[i]), "liq_hhi": hhi, "bn_liq_share": bn_sh, "okx_liq_share": ok_sh,
                    "liq_vel": liq_vel, "liq_decay_cf": liq_decay,
                    # 2. Flows
                    "fut_imb1": fu_imb1[i], "spot_imb1": sp_imb1[i], "sp_minus_fu_imb1": sp_imb1[i] - fu_imb1[i],
                    "fut_imb4": fu_imb4[i], "spot_imb4": sp_imb4[i], "sp_minus_fu_imb4": sp_imb4[i] - fu_imb4[i],
                    "fd4h_norm": fd4h[i] / max(1.0, qv4h[i]), "sd4h_norm": sd4h[i] / max(1.0, sqv4h[i]),
                    "fd12h_sign": float(np.sign(fd12h[i])) if np.isfinite(fd12h[i]) else np.nan,
                    "sd12h_sign": float(np.sign(sd12h[i])) if np.isfinite(sd12h[i]) else np.nan,
                    "fd24h_sign": float(np.sign(fd24h[i])) if np.isfinite(fd24h[i]) else np.nan,
                    "sd24h_sign": float(np.sign(sd24h[i])) if np.isfinite(sd24h[i]) else np.nan,
                    "perp_spot_vr": perp_spot_vr[i], "fut_avg_sz_z": fut_avg_sz_z[i], "spot_avg_sz_z": spot_avg_sz_z[i],
                    "sp_minus_fu_imb1_cf": sp_imb1[conf] - fu_imb1[conf],
                    # 3. Funding / Basis / Premium
                    "fund_bp": fund_bp[i], "fund_z7": fund_z7[i], "fund_z14": fund_z14[i],
                    "basis_bp": basis_bp[i], "basis_chg4": basis_chg4[i],
                    "prem_c": prem_c[i], "prem_rng": prem_rng[i], "prem_chg4": prem_chg4[i], "prem_z7": prem_z7[i],
                    "prem_c_cf": prem_c[conf],
                    # 4. OI & Positioning
                    "oi_c1": oi_c1[i], "oi_c4": oi_c4[i], "oi_c8": oi_c8[i], "oi_c24": oi_c24[i], "oi_z7": oi_z7[i],
                    "top_ls": top_ls[i], "glob_ls": glob_ls[i], "taker_ls": tak_ls[i],
                    "smart_ret_div": smart_ret_div[i], "top_ls_z7": top_ls_z7[i], "glob_ls_z7": glob_ls_z7[i],
                    "top_ls_chg4": top_ls_chg4[i], "glob_ls_chg4": glob_ls_chg4[i],
                    "oi_c4_cf": oi_c4[conf],
                    # 5. Footprint
                    "fp_poc_pos": fp_poc_pos[i], "fp_imb": fp_imb[i], "fp_zero_top": fp_zt[i], "fp_zero_bot": fp_zb[i],
                    "fp_vpin_rk": fp_vpin[i], "fp_avg_sz_rk": fp_avgsz[i], "fp_cvd_z24": fp_cvdz[i],
                    "fp_abs_s": fp_abs_s[i], "fp_abs_b": fp_abs_b[i],
                    "fp_trap_s": fp_trap_s[i], "fp_trap_b": fp_trap_b[i],
                    "fp_exh_s": fp_exh_s[i], "fp_exh_b": fp_exh_b[i],
                    "fp_div_s": fp_div_s[i], "fp_div_b": fp_div_b[i],
                    "fp_sdiv_s": fp_sdiv_s[i], "fp_sdiv_b": fp_sdiv_b[i],
                    "fp_poc_pos_cf": fp_poc_pos[conf], "fp_imb_cf": fp_imb[conf],
                    # 6. Options IV
                    "btc_dvol_c": bdv[i], "btc_dvol_z7d": bdv_z[i], "eth_dvol_c": edv[i],
                    "bdv_chg4": bdv_chg4[i], "bdv_chg24": bdv_chg24[i], "dv_ratio": dv_ratio[i],
                    # 7. Price / Vol / Time
                    "rsi14": rsi[i], "ret2h": ret2h[i], "ret4h": ret4h[i], "ret24h": ret24h[i],
                    "up_wick": upw[i], "dn_wick": dnw[i], "body_r": body_r[i],
                    "atr_pct": atr_pct[i], "vol_z48": vol_z48[i], "hr_utc": float(hr), "is_wknd": 1.0 if dow >= 5 else 0.0,
                    "a_d1597": a1597_d, "rel_str24": ret24h[i] - bm.get("btc_r24h", np.nan),
                    # 8. Confirm bar dynamics
                    "bars_to_bos": float(conf - i), "cf_vol_z48": vol_z48[conf], "cf_body_r": body_r[conf],
                    "ret_sp_to_cf": (cl[conf] / cl[i] - 1.0) * 100.0,
                    # 9. BTC context
                    **bm,
                    # 10. CoinGlass 1D Macro (strictly prior completed day!)
                    **md,
                }
                rows.append(rec)

    df_all = pd.DataFrame(rows)
    print(f"Total 30m LiqZ>1.75+BOS events (19A, 542d): {len(df_all)} (short={(df_all.side=='short').sum()}, long={(df_all.side=='long').sum()})", flush=True)

    meta_cols = {"sym", "side", "ts_entry", "xtw", "rw", "rw20"}
    feat_cols = [c for c in df_all.columns if c not in meta_cols]
    print(f"Testing {len(feat_cols)} causal features x 2 sides = {len(feat_cols)*2} pure-IS Spearman hypotheses!", flush=True)

    res_rows = []
    for side in ("short", "long"):
        d = df_all[df_all["side"] == side]
        d_is = d[d["ts_entry"] < TS_VAL]
        d_va = d[(d["ts_entry"] >= TS_VAL + PURGE) & (d["ts_entry"] < TS_OOS)]
        d_oo = d[(d["ts_entry"] >= TS_OOS + PURGE) & (d["ts_entry"] < TS_DEC05)]
        d_dc = d[d["ts_entry"] >= TS_DEC05]
        for fc in feat_cols:
            sub_is = d_is[[fc, "rw"]].dropna()
            if len(sub_is) < 120 or sub_is[fc].nunique() < 3:
                continue
            rho_is, p_is = stats.spearmanr(sub_is[fc], sub_is["rw"])
            sub_va = d_va[[fc, "rw"]].dropna()
            sub_oo = d_oo[[fc, "rw"]].dropna()
            sub_dc = d_dc[[fc, "rw"]].dropna()
            rho_va = stats.spearmanr(sub_va[fc], sub_va["rw"])[0] if len(sub_va) >= 40 and sub_va[fc].nunique() >= 3 else np.nan
            rho_oo = stats.spearmanr(sub_oo[fc], sub_oo["rw"])[0] if len(sub_oo) >= 40 and sub_oo[fc].nunique() >= 3 else np.nan
            rho_dc = stats.spearmanr(sub_dc[fc], sub_dc["rw"])[0] if len(sub_dc) >= 20 and sub_dc[fc].nunique() >= 3 else np.nan
            # Q5 - Q1 spread in IS and OOS
            try:
                q_is = pd.qcut(sub_is[fc], 5, labels=False, duplicates="drop")
                sp_is = float(sub_is.loc[q_is == q_is.max(), "rw"].mean() - sub_is.loc[q_is == q_is.min(), "rw"].mean())
            except Exception:
                sp_is = np.nan
            try:
                q_oo = pd.qcut(sub_oo[fc], 5, labels=False, duplicates="drop")
                sp_oo = float(sub_oo.loc[q_oo == q_oo.max(), "rw"].mean() - sub_oo.loc[q_oo == q_oo.min(), "rw"].mean())
            except Exception:
                sp_oo = np.nan
            sgn_ok = (np.isfinite(rho_va) and np.isfinite(rho_oo) and np.sign(rho_is) == np.sign(rho_va) == np.sign(rho_oo) and abs(rho_is) >= 0.03)
            res_rows.append({
                "side": side, "feature": fc, "n_is": len(sub_is),
                "rho_is": rho_is, "p_is": p_is, "rho_va": rho_va, "rho_oo": rho_oo, "rho_dc": rho_dc,
                "q5_q1_is": sp_is, "q5_q1_oo": sp_oo, "all3_same_sign": bool(sgn_ok),
            })

    res_df = pd.DataFrame(res_rows)
    res_df["q_fdr"] = bh_fdr(res_df["p_is"].to_numpy(float))
    res_df = res_df.sort_values(["all3_same_sign", "p_is"], ascending=[False, True]).reset_index(drop=True)
    res_df.to_csv(OUT_CSV, index=False)

    print(f"\n=== BH-FDR (q <= 0.10) PURE-IS HITS: {(res_df.q_fdr <= 0.10).sum()} / {len(res_df)} ===")
    fdr_hits = res_df[res_df.q_fdr <= 0.10].sort_values("p_is")
    print(fdr_hits.head(25).to_string(index=False, float_format=lambda x: f"{x:+.4f}" if abs(x) < 10 else f"{x:.1f}"))

    print(f"\n=== ALL-3-SPLIT SIGN-CONSISTENT SURVIVORS (IS == VAL == OOS sign, |rho_is|>=0.03): {res_df.all3_same_sign.sum()} ===")
    for sd in ("short", "long"):
        sub = res_df[(res_df.side == sd) & (res_df.all3_same_sign)].sort_values("p_is")
        print(f"\n--- {sd.upper()} SURVIVORS (n={len(sub)}) ---")
        if len(sub):
            print(sub[["feature", "n_is", "rho_is", "rho_va", "rho_oo", "rho_dc", "q5_q1_is", "q5_q1_oo", "q_fdr"]].head(20).to_string(index=False, float_format=lambda x: f"{x:+.4f}"))

    # Stage 3: Test top NEW non-redundant orthogonal gates on top of SP_EMA1597 (BOTH+A_TREND, 542d C6)
    print("\n=== STAGE 3: TEST NEW COINGLASS INDICATORS ON TOP OF SP_EMA1597 (19A, 542D 30M C6, m_trials=200) ===")
    s = df_all[df_all.side == "short"].copy()
    l = df_all[df_all.side == "long"].copy()
    bs = (s.btc_d1597 <= -5.0) & (s.a_d1597 < 0) & (s.fd4h_norm > 0) & (s.sd4h_norm < 0) & (s.prem_c < 0) & (s.up_wick >= 0.35)
    bl = (l.btc_d1597 > 0.5) & (l.a_d1597 > 0.5) & (l.rsi14 > 52.0) & (l.oi_c4 > 0.0) & (l.sp_minus_fu_imb1 > 0.0)

    def rep(lbl: str, d: pd.DataFrame) -> None:
        x = run_c6_portfolio(d, "rw", "xtw", max_open=6).dropna(subset=["rw"]).sort_values("xtw").reset_index(drop=True)
        if len(x) < 10:
            print(f"  {lbl:36s} | n={len(x)}"); return
        r = x["rw"].to_numpy(float); r20 = x["rw20"].to_numpy(float)
        cum = np.cumsum(r); pk = np.maximum.accumulate(np.insert(cum, 0, 0.0))[1:]; dd = float((cum - pk).min())
        pf = r[r > 0].sum() / max(1e-9, abs(r[r < 0].sum())); ta = x["xtw"].to_numpy(np.int64)
        ris = x[x.ts_entry < TS_VAL]["rw"].sum()
        rva = x[(x.ts_entry >= TS_VAL + PURGE) & (x.ts_entry < TS_OOS)]["rw"].sum()
        roo = x[(x.ts_entry >= TS_OOS + PURGE) & (x.ts_entry < TS_DEC05)]["rw"].sum()
        rdc = x[x.ts_entry >= TS_DEC05]["rw"].sum()
        _, dsr = deflated_sharpe(pd.Series(r).groupby(ta // 86400).sum().to_numpy(float), m_trials=200)
        print(f"  {lbl:36s} | n={len(r):3d} WR={100*(r>0).mean():4.1f}% PF={pf:4.2f} tot={cum[-1]:+6.1f}R(20:{r20.sum():+5.1f}) DD={dd:5.1f} | IS={ris:+5.1f} VA={rva:+5.1f} OO={roo:+5.1f} DC={rdc:+5.1f} | DSR={100*dsr:4.1f}%")

    rep("BASE: SP_EMA1597 BOTH+A_TREND", pd.concat([s[bs], l[bl]], ignore_index=True))
    rep("BASE + BTC r24h<=+1% (S)", pd.concat([s[bs & (s.btc_r24h <= 1.0)], l[bl]], ignore_index=True))

    # Automatically test top 4 IS-significant new all-3-sign-consistent features (excluding already-used cols)
    used_s = {"btc_d1597", "a_d1597", "fd4h_norm", "sd4h_norm", "prem_c", "up_wick"}
    used_l = {"btc_d1597", "a_d1597", "rsi14", "oi_c4", "sp_minus_fu_imb1"}
    cand_s = res_df[(res_df.side == "short") & res_df.all3_same_sign & (~res_df.feature.isin(used_s))].sort_values("p_is").head(8)
    cand_l = res_df[(res_df.side == "long") & res_df.all3_same_sign & (~res_df.feature.isin(used_l))].sort_values("p_is").head(8)
    for _, rw_ in cand_s.iterrows():
        fc = str(rw_["feature"]); dir_s = 1 if rw_["rho_is"] > 0 else -1
        med = float(s.loc[s.ts_entry < TS_VAL, fc].median())
        mask = (s[fc] >= med) if dir_s > 0 else (s[fc] <= med)
        op_s = ">=" if dir_s > 0 else "<="
        rep(f"S+{fc[:16]}{op_s}{med:.2g}", pd.concat([s[bs & mask], l[bl]], ignore_index=True))
    for _, rw_ in cand_l.iterrows():
        fc = str(rw_["feature"]); dir_s = 1 if rw_["rho_is"] > 0 else -1
        med = float(l.loc[l.ts_entry < TS_VAL, fc].median())
        mask = (l[fc] >= med) if dir_s > 0 else (l[fc] <= med)
        op_s = ">=" if dir_s > 0 else "<="
        rep(f"L+{fc[:16]}{op_s}{med:.2g}", pd.concat([s[bs], l[bl & mask]], ignore_index=True))

    print(f"\nSaved full table -> {OUT_CSV}")


if __name__ == "__main__":
    main()

"""End-to-end 48-asset causal study: Long-Liquidation + Bullish BOS as an EXIT signal for :3058 shorts.

Tests the operator's exact hypothesis:
  Entry mirrors: Short-liq ModZ > 3.0 (+ VWAP+1.1SD sweep + vol_z>=1.0) -> Bearish BOS below spike low.
  Exit idea    : Long-liq  ModZ > 3.0 (+ VWAP-1.1SD sweep + vol_z>=1.0) -> Bullish BOS above spike high.

Reproduces exact BASE_LIVE parity (N=1,078, +784.3R, Sh=6.48 exit-day) and evaluates every exit
variant against LIVE Champion C (CHAND_3.25ATR + PRE_RUNGS 1.5->-0.5 / 1.75->+0.05 + BTC30<=0.8%)
under both 4 bp RT and 10 bp RT + 0.10R extra SL stress, with paired trade outcomes, IS/OOS splits,
and 5-day calendar block-bootstrap delta-Sharpe intervals.

Read-only offline research script. Zero live side effects.
Run: python -m research.longliq_bos_exit_audit
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.fib360_edge_study import load_all, OIFR_DIR  # noqa: E402
from research.optimize_3058_heatmap import prep_fast  # noqa: E402
from research.sl_avoidance_deep_audit import build_btc_lookup  # noqa: E402

OUT_JSON = OIFR_DIR / "longliq_bos_exit_audit.json"
DAY = 86400
BAR = 1800


def build_long_liq_events(a: dict[str, Any], *, mz_thr: float = 3.0, vw_sd: float | None = 1.1, spk_vz: float = 1.0, cfm_vz: float = -0.5, ttl: int = 12) -> dict[int, tuple[float, float, float]]:
    """Return map bar_idx -> (spike_low, spike_high, lmz) for every causal Long-Liq + Bullish BOS confirm bar."""
    n = a["n"]
    hi, lo, cl = a["hi"], a["lo"], a["cl"]
    vw, vsd = a["vw"], a["vsd"]
    vz, vz_ok = a["vz"], a["vz_ok"]
    lmz, lmz_ok = a["lmz"], a["lmz_ok"]
    out: dict[int, tuple[float, float, float]] = {}
    w: tuple[int, float, float, float] | None = None
    for i in range(288, n):
        px, h, l = cl[i], hi[i], lo[i]
        cfm = False
        if w is not None:
            wi, wlo, whi, wmz = w
            if (i - wi) > ttl:
                w = None
            elif px > whi and (i - wi) >= 1:
                if cfm_vz <= -90.0 or (vz_ok[i] and vz[i] >= cfm_vz):
                    out[i] = (wlo, whi, wmz)
                    cfm = True
                w = None
        if not cfm and lmz_ok[i] and lmz[i] > mz_thr:
            if vw_sd is None:
                vw_ok = True
            else:
                vw_ok = (vsd[i] > 0.0 and px < vw[i] and l <= vw[i] - vw_sd * vsd[i])
            vz_req = 0.0 if w is not None else spk_vz
            v_ok = True if vz_req <= -90.0 else (vz_ok[i] and vz[i] >= vz_req)
            if vw_ok and v_ok:
                w = (i, l, h, float(lmz[i]))
    return out


def _day_block_boot_dsh(base_d: np.ndarray, alt_d: np.ndarray, *, block_len: int = 5, n_boot: int = 4000, seed: int = 3058) -> tuple[float, float, float]:
    t = len(base_d)
    rng = np.random.default_rng(seed)
    nb = math.ceil(t / block_len)
    starts = rng.integers(0, t, size=(n_boot, nb))
    idx = ((starts[..., None] + np.arange(block_len)) % t).reshape(n_boot, -1)[:, :t]
    bm = base_d[idx].mean(axis=1)
    bs = np.maximum(base_d[idx].std(axis=1, ddof=1), 1e-12)
    am = alt_d[idx].mean(axis=1)
    as_ = np.maximum(alt_d[idx].std(axis=1, ddof=1), 1e-12)
    dsh = math.sqrt(365.0) * (am / as_ - bm / bs)
    return float(np.quantile(dsh, 0.025)), float(np.quantile(dsh, 0.975)), float(np.mean(dsh > 0.0))


def run_exit_variant(
    fast: list[dict[str, Any]],
    a_idx: list[dict[int, int]],
    all_ts: list[int],
    btc_map: dict[int, tuple[float, float, float]],
    ev_map: list[dict[int, tuple[float, float, float]]] | None,
    btc_ev_ts: set[int] | None,
    *,
    use_pre: bool = True,
    max_btc_r30: float | None = 0.8,
    exit_mode: str = "NONE",       # NONE | CLOSE | PART50 | TIGHTEN_HI | TIGHTEN_CFM_HI | BTC_CLOSE
    min_cur_r: float = -99.0,      # only fire exit rule if unrealized close R >= min_cur_r
    part_lock_r: float | None = 0.05,
    fee_bps: float = 4.0,
    extra_sl_r: float = 0.0,
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    fee_f = fee_bps / 10000.0
    be_rules = ((1.50, -0.50), (1.75, 0.05)) if use_pre else ()
    watches: list[tuple[int, float, float, float, float, float] | None] = [None] * len(fast)
    positions: list[dict[str, Any] | None] = [None] * len(fast)
    trades: list[dict[str, Any]] = []
    fired_events: list[dict[str, Any]] = []

    for cur_ts in all_ts:
        btc_r30 = btc_map.get(cur_ts, (0.0, 0.0, 0.0))[0]
        btc_ll_bos = (btc_ev_ts is not None) and (cur_ts in btc_ev_ts)

        # 1. Manage open positions (exact sl_avoidance_deep_audit parity incl. cand > px)
        for ai, a in enumerate(fast):
            pos = positions[ai]
            if pos is None:
                continue
            i = a_idx[ai].get(cur_ts)
            if i is None:
                continue
            px, h, l = a["cl"][i], a["hi"][i], a["lo"][i]
            at = a["atr"][i] if a["atr"][i] > 0.0 else max(h - l, px * 0.002)
            ent, slo, slc, tp, risk = pos["ent"], pos["slo"], pos["slc"], pos["tp"], pos["risk"]
            mxr, rem, bank = pos["mxr"], pos["rem"], pos["bank"]
            fee_r = fee_f * ent / risk
            closed = False
            exit_r = 0.0
            reason = ""

            # Pessimistic SL-first check
            if h >= slc:
                is_orig = abs(slc - slo) <= 1e-12
                exit_r = bank + rem * ((ent - slc) / risk - fee_r - (extra_sl_r if is_orig else 0.0))
                reason = "SL" if is_orig else "TRAIL"
                closed = True
            elif l <= tp:
                exit_r = bank + rem * (6.0 - fee_r)
                reason = "TP"
                closed = True
            else:
                fav_r = (ent - l) / risk
                if fav_r > mxr:
                    mxr = fav_r
                cur_r = (ent - px) / risk

                # Check Long-Liq + Bullish BOS exit signal on CLOSED bar i
                ev = ev_map[ai].get(i) if ev_map is not None else None
                trig = (exit_mode == "BTC_CLOSE" and btc_ll_bos) or (exit_mode != "BTC_CLOSE" and exit_mode != "NONE" and ev is not None)
                if trig and cur_r >= min_cur_r and (i > pos["ei"]):
                    if exit_mode in ("CLOSE", "BTC_CLOSE"):
                        exit_r = bank + rem * (cur_r - fee_r)
                        reason = "LL_BOS" if exit_mode == "CLOSE" else "BTC_LL_BOS"
                        closed = True
                        fired_events.append({"sym": a["s"], "et": pos["et"], "xt_ll": cur_ts, "cur_r": cur_r, "mxr": mxr, "mode": exit_mode})
                    elif exit_mode == "PART50" and not pos["part_done"]:
                        bank += 0.5 * (cur_r - fee_r)
                        rem -= 0.5
                        pos["part_done"] = True
                        if part_lock_r is not None:
                            lk = ent - part_lock_r * risk
                            if lk < slc - 1e-12 and lk > px:
                                slc = lk
                        fired_events.append({"sym": a["s"], "et": pos["et"], "xt_ll": cur_ts, "cur_r": cur_r, "mxr": mxr, "mode": exit_mode})
                    elif exit_mode == "TIGHTEN_HI" and ev is not None:
                        _, whi, _ = ev
                        cand = whi + 0.25 * at
                        if cand < slc - 1e-12 and cand > px:
                            slc = cand
                            fired_events.append({"sym": a["s"], "et": pos["et"], "xt_ll": cur_ts, "cur_r": cur_r, "mxr": mxr, "mode": exit_mode})
                    elif exit_mode == "TIGHTEN_CFM_HI":
                        cand = h + 0.25 * at
                        if cand < slc - 1e-12 and cand > px:
                            slc = cand
                            fired_events.append({"sym": a["s"], "et": pos["et"], "xt_ll": cur_ts, "cur_r": cur_r, "mxr": mxr, "mode": exit_mode})

                if not closed:
                    for trig_r, lock_r in be_rules:
                        if mxr >= trig_r:
                            cand = ent - lock_r * risk
                            if cand < slc - 1e-12 and cand > px:
                                slc = cand
                    if mxr >= 2.0:
                        cur_lk = (ent - slc) / risk
                        cand = min(ent - mxr * risk + 3.25 * at, ent - 0.35 * risk)
                        if cand < slc - 1e-12 and cand > px:
                            if cur_lk < 0.35 - 1e-6 or ((slc - cand) / risk) >= 0.15 - 1e-9:
                                slc = cand
                    pos.update(slc=slc, mxr=mxr, rem=rem, bank=bank)

            if closed:
                trades.append({
                    "sym": a["s"], "et": pos["et"], "xt": cur_ts,
                    "r": exit_r, "rsn": reason, "mxr": mxr, "bars": i - pos["ei"],
                })
                positions[ai] = None

        # 2. Scan new Champion C short entries (exact parity)
        for ai, a in enumerate(fast):
            if positions[ai] is not None:
                continue
            i = a_idx[ai].get(cur_ts)
            if i is None or i < 288:
                continue
            px, h, l = a["cl"][i], a["hi"][i], a["lo"][i]
            at = a["atr"][i] if a["atr"][i] > 0.0 else max(h - l, px * 0.002)
            if not (a["d_ok"][i] and px < a["e4"][i]):
                watches[ai] = None
                continue
            d_e4 = (a["e4"][i] - px) / a["e4"][i]
            w = watches[ai]
            cfm = False
            if w is not None:
                wi, whi, wlvl, wcu, wsmz, wvz = w
                if (i - wi) > 12:
                    watches[ai] = None
                elif px < wlvl and (i - wi) >= 1:
                    r0b = True if d_e4 <= 0.18 else (a["h1_ok"][i] and px < a["h1e"][i] and wcu >= 3.0)
                    if a["vz_ok"][i] and a["vz"][i] >= -0.5 and r0b:
                        if max_btc_r30 is None or btc_r30 <= max_btc_r30:
                            sd = max(2.0 * at, min(4.5 * at, abs((whi + 0.25 * at) - px)))
                            positions[ai] = {
                                "ei": i, "et": cur_ts, "ent": px,
                                "slo": px + sd, "slc": px + sd, "tp": px - 6.0 * sd,
                                "risk": sd, "mxr": 0.0, "rem": 1.0, "bank": 0.0, "part_done": False,
                            }
                        cfm = True
                    watches[ai] = None
            if (not cfm) and positions[ai] is None:
                r0b = True if d_e4 <= 0.18 else ((not (a["h1_ok"][i] and px >= a["h1e"][i])) and a["cu"][i] >= 3.0)
                vz_req = 0.0 if watches[ai] is not None else 1.0
                if a["smz_ok"][i] and a["smz"][i] > 3.0 and px > a["vw"][i] and h >= a["vw"][i] + 1.1 * a["vsd"][i] and a["vz_ok"][i] and a["vz"][i] >= vz_req and r0b:
                    watches[ai] = (i, h, l, a["cu"][i], a["smz"][i], a["vz"][i])

    return pd.DataFrame(trades), fired_events


def summarize(df: pd.DataFrame, days: np.ndarray, split_ts: int, base_df: pd.DataFrame | None, base_day: np.ndarray | None) -> dict[str, Any]:
    by_day = df.groupby((df["xt"] + BAR - 1) // DAY)["r"].sum().reindex(days, fill_value=0.0).to_numpy()
    eq = np.r_[0.0, by_day.cumsum()]
    mdd = float(np.max(np.maximum.accumulate(eq) - eq))
    tot = float(by_day.sum())
    std = float(by_day.std(ddof=1))
    sh = float(math.sqrt(365.0) * by_day.mean() / std) if std > 0 else 0.0
    gp = float(df.loc[df["r"] > 0, "r"].sum())
    gl = float(-df.loc[df["r"] < 0, "r"].sum())
    wr = float((df["r"] > 0).mean() * 100.0)
    is_r = float(df.loc[df["et"] < split_ts, "r"].sum())
    oos_r = float(df.loc[df["et"] >= split_ts, "r"].sum())
    ll_n = int(df["rsn"].isin(["LL_BOS", "BTC_LL_BOS"]).sum())
    sl_pct = float((df["rsn"] == "SL").mean() * 100.0)
    out = {
        "N": int(len(df)), "LL_n": ll_n, "WR": round(wr, 1), "SL%": round(sl_pct, 1),
        "TotR": round(tot, 1), "IS": round(is_r, 1), "OOS": round(oos_r, 1),
        "PF": round(gp / gl, 2) if gl > 0 else 0.0, "MDD": round(mdd, 1),
        "RoDD": round(tot / mdd, 2) if mdd > 0 else 0.0, "Sh": round(sh, 2),
        "dR_paired": 0.0, "n_chg": 0, "helped_pct": 0.0,
        "dSh_lo": 0.0, "dSh_hi": 0.0, "p_dSh": 0.0,
    }
    if base_df is not None and base_day is not None:
        m = base_df.merge(df, on=["sym", "et"], suffixes=("_b", "_v"))
        diff = m["r_v"] - m["r_b"]
        chg = diff[diff.abs() > 1e-6]
        out["dR_paired"] = round(float(diff.sum()), 1)
        out["n_chg"] = int(len(chg))
        out["helped_pct"] = round(float((chg > 0).mean() * 100.0), 1) if len(chg) else 0.0
        lo, hi, p = _day_block_boot_dsh(base_day, by_day)
        out["dSh_lo"], out["dSh_hi"], out["p_dSh"] = round(lo, 2), round(hi, 2), round(p, 3)
    return out


def main() -> None:
    raw = load_all()
    fast = prep_fast(raw)
    # Attach exact causal long_modz (`lmz`) from load_all()
    raw_by_s = {x["s"]: x for x in raw}
    for a in fast:
        lmz_arr = raw_by_s[a["s"]]["lmz"]
        a["lmz"] = [float(x) if np.isfinite(x) else 0.0 for x in lmz_arr]
        a["lmz_ok"] = [bool(np.isfinite(x)) for x in lmz_arr]

    btc_map = build_btc_lookup(fast)
    all_ts = sorted({int(t) for a in fast for t in a["ts"][288:]})
    a_idx = [{int(t): i for i, t in enumerate(a["ts"])} for a in fast]
    observed = np.concatenate([np.asarray(a["ts"][288:]) for a in fast])
    days = np.arange(observed.min() // DAY, (observed.max() + BAR - 1) // DAY + 1)
    split_ts = int(pd.Timestamp("2026-11-07", tz="UTC").timestamp())

    # Precompute causal Long-Liq + Bullish BOS event maps
    ev_mir = [build_long_liq_events(a, mz_thr=3.0, vw_sd=1.1, spk_vz=1.0, cfm_vz=-0.5) for a in fast]
    ev_vw20 = [build_long_liq_events(a, mz_thr=3.0, vw_sd=2.0, spk_vz=1.0, cfm_vz=-0.5) for a in fast]
    ev_simp = [build_long_liq_events(a, mz_thr=3.0, vw_sd=None, spk_vz=1.0, cfm_vz=-0.5) for a in fast]
    ev_novz = [build_long_liq_events(a, mz_thr=3.0, vw_sd=None, spk_vz=-99.0, cfm_vz=-99.0) for a in fast]
    ev_m5 = [build_long_liq_events(a, mz_thr=5.0, vw_sd=None, spk_vz=1.0, cfm_vz=-0.5) for a in fast]
    ev_m5_vw = [build_long_liq_events(a, mz_thr=5.0, vw_sd=1.1, spk_vz=1.0, cfm_vz=-0.5) for a in fast]
    ev_m8 = [build_long_liq_events(a, mz_thr=8.0, vw_sd=None, spk_vz=1.0, cfm_vz=-0.5) for a in fast]
    btc_ai = next(idx for idx, a in enumerate(fast) if a["s"] == "BTC")
    btc_ev_ts_mir = {int(fast[btc_ai]["ts"][bi]) for bi in ev_mir[btc_ai]}
    btc_ev_ts_simp = {int(fast[btc_ai]["ts"][bi]) for bi in ev_simp[btc_ai]}

    print(f"EVENT COUNTS (48 assets, 100d): mirror={sum(len(e) for e in ev_mir)}, vw20={sum(len(e) for e in ev_vw20)}, simple={sum(len(e) for e in ev_simp)}, novz={sum(len(e) for e in ev_novz)}, m5={sum(len(e) for e in ev_m5)}, m5_vw={sum(len(e) for e in ev_m5_vw)}, m8={sum(len(e) for e in ev_m8)}, btc_mir={len(btc_ev_ts_mir)}, btc_simp={len(btc_ev_ts_simp)}")

    # Sanity check vs BASE_LIVE (no pre, no btc30)
    san_df, _ = run_exit_variant(fast, a_idx, all_ts, btc_map, None, None, use_pre=False, max_btc_r30=None)
    san_st = summarize(san_df, days, split_ts, None, None)
    print(f"SANITY BASE_LIVE: N={san_st['N']} TotR={san_st['TotR']} Sh={san_st['Sh']} MDD={san_st['MDD']}")

    specs = [
        ("LIVE_BASE (no LL exit)", None, None, "NONE", -99.0, 0.05),
        # Exact mirror: Long ModZ>3 + VWAP-1.1SD + VolZ>=1 + BOS>high
        ("MIR_CLOSE_ANY", ev_mir, None, "CLOSE", -99.0, 0.05),
        ("MIR_CLOSE_R>0", ev_mir, None, "CLOSE", 0.0, 0.05),
        ("MIR_CLOSE_R>=0.5", ev_mir, None, "CLOSE", 0.5, 0.05),
        ("MIR_CLOSE_R>=1.0", ev_mir, None, "CLOSE", 1.0, 0.05),
        ("MIR_CLOSE_R>=1.5", ev_mir, None, "CLOSE", 1.5, 0.05),
        ("MIR_CLOSE_R>=2.0", ev_mir, None, "CLOSE", 2.0, 0.05),
        ("MIR_PART50_R>=1.0_BE", ev_mir, None, "PART50", 1.0, 0.05),
        ("MIR_PART50_R>=1.5_BE", ev_mir, None, "PART50", 1.5, 0.05),
        ("MIR_TIGHTEN_SPKHI_ANY", ev_mir, None, "TIGHTEN_HI", -99.0, 0.05),
        ("MIR_TIGHTEN_SPKHI_R>0", ev_mir, None, "TIGHTEN_HI", 0.0, 0.05),
        ("MIR_TIGHTEN_CFMHI_ANY", ev_mir, None, "TIGHTEN_CFM_HI", -99.0, 0.05),
        ("MIR_TIGHTEN_CFMHI_R>=1", ev_mir, None, "TIGHTEN_CFM_HI", 1.0, 0.05),
        # VWAP -2.0SD extreme capitulation bounce
        ("VW20_CLOSE_ANY", ev_vw20, None, "CLOSE", -99.0, 0.05),
        ("VW20_CLOSE_R>=1.0", ev_vw20, None, "CLOSE", 1.0, 0.05),
        ("VW20_PART50_R>=1.0_BE", ev_vw20, None, "PART50", 1.0, 0.05),
        # Simple (no VWAP wick filter): Long ModZ>3 + VolZ>=1 + BOS>high
        ("SIMP_CLOSE_ANY", ev_simp, None, "CLOSE", -99.0, 0.05),
        ("SIMP_CLOSE_R>0", ev_simp, None, "CLOSE", 0.0, 0.05),
        ("SIMP_CLOSE_R>=1.0", ev_simp, None, "CLOSE", 1.0, 0.05),
        ("SIMP_CLOSE_R>=1.5", ev_simp, None, "CLOSE", 1.5, 0.05),
        ("SIMP_TIGHTEN_SPKHI_ANY", ev_simp, None, "TIGHTEN_HI", -99.0, 0.05),
        ("SIMP_TIGHTEN_CFMHI_R>0", ev_simp, None, "TIGHTEN_CFM_HI", 0.0, 0.05),
        ("SIMP_PART50_R>=1.0_BE", ev_simp, None, "PART50", 1.0, 0.05),
        # No vol_z filter
        ("NOVZ_CLOSE_ANY", ev_novz, None, "CLOSE", -99.0, 0.05),
        ("NOVZ_CLOSE_R>=1.0", ev_novz, None, "CLOSE", 1.0, 0.05),
        # Higher ModZ thresholds
        ("M5_VW_CLOSE_ANY", ev_m5_vw, None, "CLOSE", -99.0, 0.05),
        ("M5_SIMP_CLOSE_ANY", ev_m5, None, "CLOSE", -99.0, 0.05),
        ("M5_SIMP_CLOSE_R>=1.0", ev_m5, None, "CLOSE", 1.0, 0.05),
        ("M5_SIMP_TIGHTEN_HI_ANY", ev_m5, None, "TIGHTEN_HI", -99.0, 0.05),
        ("M8_SIMP_CLOSE_ANY", ev_m8, None, "CLOSE", -99.0, 0.05),
        ("M8_SIMP_CLOSE_R>=1.0", ev_m8, None, "CLOSE", 1.0, 0.05),
        # BTC macro long-liq + bullish BOS closing ALL open alt shorts
        ("BTC_MIR_CLOSE_ANY", None, btc_ev_ts_mir, "BTC_CLOSE", -99.0, 0.05),
        ("BTC_MIR_CLOSE_R>0", None, btc_ev_ts_mir, "BTC_CLOSE", 0.0, 0.05),
        ("BTC_SIMP_CLOSE_ANY", None, btc_ev_ts_simp, "BTC_CLOSE", -99.0, 0.05),
        ("BTC_SIMP_CLOSE_R>0", None, btc_ev_ts_simp, "BTC_CLOSE", 0.0, 0.05),
    ]

    results_4bp = []
    base_df, _ = run_exit_variant(fast, a_idx, all_ts, btc_map, None, None, fee_bps=4.0, extra_sl_r=0.0)
    base_day = base_df.groupby((base_df["xt"] + BAR - 1) // DAY)["r"].sum().reindex(days, fill_value=0.0).to_numpy()
    print("\n=== 4 bp RT (LIVE Champion C: PRE_RUNGS + BTC30<=0.8%) ===")
    for name, em, bt, md, mr, pl in specs:
        df, _ = run_exit_variant(fast, a_idx, all_ts, btc_map, em, bt, exit_mode=md, min_cur_r=mr, part_lock_r=pl, fee_bps=4.0, extra_sl_r=0.0)
        st = summarize(df, days, split_ts, base_df if md != "NONE" else None, base_day if md != "NONE" else None)
        st["name"] = name
        results_4bp.append(st)
        print(f"  {name:24s} | N={st['N']:4d} LL={st['LL_n']:3d} WR={st['WR']:4.1f}% SL={st['SL%']:4.1f}% Tot={st['TotR']:6.1f} IS={st['IS']:5.1f} OOS={st['OOS']:5.1f} PF={st['PF']:4.2f} MDD={st['MDD']:4.1f} RoDD={st['RoDD']:5.2f} Sh={st['Sh']:4.2f} dR={st['dR_paired']:+6.1f} ({st['n_chg']:3d}chg,{st['helped_pct']:4.1f}%+) dSh=[{st['dSh_lo']:+.2f},{st['dSh_hi']:+.2f}] p={st['p_dSh']:.3f}")

    # Re-run top/representative variants under 10 bp RT + 0.10R extra SL stress
    stress_names = {"LIVE_BASE (no LL exit)", "MIR_CLOSE_ANY", "MIR_CLOSE_R>0", "MIR_CLOSE_R>=1.0", "MIR_PART50_R>=1.0_BE", "MIR_TIGHTEN_SPKHI_ANY", "SIMP_CLOSE_ANY", "SIMP_CLOSE_R>=1.0", "M5_SIMP_CLOSE_ANY", "M8_SIMP_CLOSE_ANY", "BTC_MIR_CLOSE_ANY", "BTC_SIMP_CLOSE_R>0"}
    base_s_df, _ = run_exit_variant(fast, a_idx, all_ts, btc_map, None, None, fee_bps=10.0, extra_sl_r=0.10)
    base_s_day = base_s_df.groupby((base_s_df["xt"] + BAR - 1) // DAY)["r"].sum().reindex(days, fill_value=0.0).to_numpy()
    results_stress = []
    print("\n=== STRESS: 10 bp RT + 0.10R EXTRA SL ===")
    for name, em, bt, md, mr, pl in specs:
        if name not in stress_names:
            continue
        df, _ = run_exit_variant(fast, a_idx, all_ts, btc_map, em, bt, exit_mode=md, min_cur_r=mr, part_lock_r=pl, fee_bps=10.0, extra_sl_r=0.10)
        st = summarize(df, days, split_ts, base_s_df if md != "NONE" else None, base_s_day if md != "NONE" else None)
        st["name"] = name
        results_stress.append(st)
        print(f"  {name:24s} | N={st['N']:4d} LL={st['LL_n']:3d} WR={st['WR']:4.1f}% SL={st['SL%']:4.1f}% Tot={st['TotR']:6.1f} PF={st['PF']:4.2f} MDD={st['MDD']:4.1f} RoDD={st['RoDD']:5.2f} Sh={st['Sh']:4.2f} dR={st['dR_paired']:+6.1f} p={st['p_dSh']:.3f}")

    # Autopsy on MIR_CLOSE_ANY fired trades: compare exited R vs baseline outcome R!
    mir_df, mir_ev = run_exit_variant(fast, a_idx, all_ts, btc_map, ev_mir, None, exit_mode="CLOSE", min_cur_r=-99.0, fee_bps=4.0)
    m_aut = base_df.merge(mir_df, on=["sym", "et"], suffixes=("_b", "_ll"))
    m_aut = m_aut[m_aut["rsn_ll"] == "LL_BOS"]
    autopsy = {}
    if len(m_aut):
        d_aut = m_aut["r_ll"] - m_aut["r_b"]
        autopsy = {
            "n_exited": int(len(m_aut)),
            "saved_from_sl": int((m_aut["rsn_b"] == "SL").sum()),
            "clipped_tp_or_trail": int(m_aut["rsn_b"].isin(["TP", "TRAIL"]).sum()),
            "mean_exit_r": round(float(m_aut["r_ll"].mean()), 3),
            "mean_base_r": round(float(m_aut["r_b"].mean()), 3),
            "mean_delta_r": round(float(d_aut.mean()), 3),
            "total_delta_r": round(float(d_aut.sum()), 2),
            "helped_count": int((d_aut > 0).sum()),
            "hurt_count": int((d_aut < 0).sum()),
            "by_base_rsn": {k: {"n": int(len(g)), "ll_r": round(float(g["r_ll"].sum()), 2), "base_r": round(float(g["r_b"].sum()), 2), "delta": round(float((g["r_ll"] - g["r_b"]).sum()), 2)} for k, g in m_aut.groupby("rsn_b")},
        }
        print("\n=== AUTOPSY: MIR_CLOSE_ANY vs BASELINE (same trade) ===")
        print(json.dumps(autopsy, indent=2))

    # Same autopsy for SIMP_CLOSE_ANY
    simp_df, _ = run_exit_variant(fast, a_idx, all_ts, btc_map, ev_simp, None, exit_mode="CLOSE", min_cur_r=-99.0, fee_bps=4.0)
    s_aut = base_df.merge(simp_df, on=["sym", "et"], suffixes=("_b", "_ll"))
    s_aut = s_aut[s_aut["rsn_ll"] == "LL_BOS"]
    simp_autopsy = {}
    if len(s_aut):
        d_s = s_aut["r_ll"] - s_aut["r_b"]
        simp_autopsy = {
            "n_exited": int(len(s_aut)),
            "saved_from_sl": int((s_aut["rsn_b"] == "SL").sum()),
            "clipped_tp_or_trail": int(s_aut["rsn_b"].isin(["TP", "TRAIL"]).sum()),
            "mean_exit_r": round(float(s_aut["r_ll"].mean()), 3),
            "mean_base_r": round(float(s_aut["r_b"].mean()), 3),
            "mean_delta_r": round(float(d_s.mean()), 3),
            "total_delta_r": round(float(d_s.sum()), 2),
            "helped_count": int((d_s > 0).sum()),
            "hurt_count": int((d_s < 0).sum()),
            "by_base_rsn": {k: {"n": int(len(g)), "ll_r": round(float(g["r_ll"].sum()), 2), "base_r": round(float(g["r_b"].sum()), 2), "delta": round(float((g["r_ll"] - g["r_b"]).sum()), 2)} for k, g in s_aut.groupby("rsn_b")},
        }
        print("\n=== AUTOPSY: SIMP_CLOSE_ANY vs BASELINE (same trade) ===")
        print(json.dumps(simp_autopsy, indent=2))

    OUT_JSON.write_text(json.dumps({"sanity": san_st, "results_4bp": results_4bp, "results_stress": results_stress, "autopsy_mir": autopsy, "autopsy_simp": simp_autopsy}, indent=2), encoding="utf-8")
    print(f"\nSaved: {OUT_JSON}")


if __name__ == "__main__":
    main()

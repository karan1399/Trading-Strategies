#!/usr/bin/env python3
"""Test exact SOLUSDT-style Trendline Wick-Sweep Rejections across 252 crypto (TIER_REAL, IS->OOS, ex-Oct-10)."""
from __future__ import annotations

import json
import math
import pickle
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from research.hf_02_micro_opt_l1_l6 import add_tier_costs, eval_c8, sim_exit_micro
from research.hf_05_redteam_and_superportfolio import OCT10_START, OCT10_END
from research.test_l5_all404_mtf import _prep_tl

CACHE_PKL = REPO / "research" / "_hf_cache_407.pkl"
OUT_JSON = REPO / "research" / "hf_07_tl_rejection_report.json"


def run_tl_rejection(
    c_all: dict[str, Any], tls_map: dict[str, Any], tl_key: str, tl_sec: int,
    c4_all: dict[str, Any], ent_sec: int, syms: list[str], *,
    tol_pct: float = 0.004, req_liq: bool = False, z_min: float = 1.25,
    oi_neg: bool = False, req_e4_slp: bool = False, tp_r: float = 2.5,
    sl_atr_buf: float = 0.5, max_bars: int = 120,
    ch_kw: dict[str, Any] | None = None,
) -> pd.DataFrame:
    """Causal trendline rejection:
    - Upper resistance rejection (SHORT): high touches/sweeps above upper TL * (1 - tol_pct), closes BELOW upper TL, bearish candle (close < open), upper wick >= 25%.
    - Lower support rejection (LONG): low touches/sweeps below lower TL * (1 + tol_pct), closes ABOVE lower TL, bullish candle (close > open), lower wick >= 25%.
    """
    rows = []
    for sym in syms:
        c = c_all.get(sym)
        if not c or sym not in tls_map: continue
        tl = tls_map[sym] if tl_key == "direct" else tls_map[sym][tl_key]
        ts, op, hi, lo, cl = c["ts"], c["op"].astype(float), c["hi"].astype(float), c["lo"].astype(float), c["cl"].astype(float)
        n = len(ts)
        if n < 65: continue
        atr = c["atr"]; fbp = c["fbp"].astype(float); sz = c["sz"]; lz = c["lz"]
        upw = c["upw"]; dnw = c["dnw"]; oi1d = c["oi1d"]; qv24 = c["qvol24"]
        tl_cl = tl["ts"] + tl_sec
        k_a = np.searchsorted(tl_cl, ts + ent_sec, side="right") - 1
        ok = (np.arange(n) >= 40) & (np.arange(n) < n - 4) & (k_a >= 1) & np.isfinite(atr) & (atr > 0)
        ks = np.maximum(0, k_a)
        ui = tl["u"][ks].astype(float); li = tl["l"][ks].astype(float)
        if tl_sec > ent_sec:
            dt = ((ts + ent_sec) - tl_cl[ks]) / float(tl_sec)
            ui = ui + (tl["s_hi"][ks] / 100.0) * cl * dt
            li = li + (tl["s_lo"][ks] / 100.0) * cl * dt
        ok &= np.isfinite(ui) & np.isfinite(li) & (ui > li)

        # Short: wick sweep / touch resistance and reject close back below
        sm = ok & (hi >= ui * (1.0 - tol_pct)) & (cl < ui) & (cl < op) & (upw >= 0.25)
        # Long: wick sweep / touch support and reject close back above
        lm = ok & (lo <= li * (1.0 + tol_pct)) & (cl > li) & (cl > op) & (dnw >= 0.25)
        if req_liq:
            sm &= (np.isfinite(sz) & (sz > z_min))
            lm &= (np.isfinite(lz) & (lz > z_min))
        if oi_neg:
            om = np.isfinite(oi1d) & (oi1d < 0.0)
            sm &= om; lm &= om
        idxs = np.where(sm | lm)[0]
        if len(idxs) == 0: continue
        e4 = c4_all.get(sym); e4_cl = (e4["ts"] + 14400) if e4 is not None else None; e4_slp = e4["e233_slp"] if e4 is not None else None
        cool = -1
        exit_kw = ch_kw if ch_kw else dict(tp_r=tp_r)
        for i in idxs:
            if i < cool: continue
            sd_ = "short" if sm[i] else "long"
            sgn = 1.0 if sd_ == "long" else -1.0
            if req_e4_slp and e4_cl is not None:
                k4 = int(np.searchsorted(e4_cl, int(ts[i]) + ent_sec, side="right")) - 1
                if not (k4 >= 0 and np.isfinite(e4_slp[k4]) and sgn * float(e4_slp[k4]) > 0.0):
                    continue
            ep = float(op[i + 1]); at = float(atr[i])
            slp = (float(hi[i]) + sl_atr_buf * at) if sgn < 0 else (float(lo[i]) - sl_atr_buf * at)
            if abs(ep - slp) < 0.75 * at:
                slp = ep - sgn * 1.2 * at
            if abs(ep - slp) > 4.0 * at:
                continue
            rn, xt, _, _ = sim_exit_micro(op, hi, lo, cl, ts, fbp, int(i + 1), sd_, slp, at, bar_sec=ent_sec, max_bars=max_bars, **exit_kw)
            if math.isfinite(rn):
                cool = int(i) + 6
                rows.append({
                    "sym": sym, "side": sd_, "ts_entry": int(ts[i]) + ent_sec, "xt": int(xt), "r10": rn,
                    "qvol24": float(qv24[i]) if np.isfinite(qv24[i]) else 0.0,
                    "entry_px": ep, "sl_px": slp, "atr": at,
                })
    return add_tier_costs(pd.DataFrame(rows))


def main() -> None:
    t0 = time.time()
    P = pickle.load(CACHE_PKL.open("rb"))
    c30, c1, c4, tls, ac_map = P["c30"], P["c1"], P["c4"], P["tls"], P["ac_map"]
    cry = sorted([s for s, a in ac_map.items() if a == "CRYPTO"])
    all_days = np.arange(int(c4["BTC"]["ts"][0] // 86400), int(c4["BTC"]["ts"][-1] // 86400) + 1, dtype=np.int64)

    # Also build 30M trendlines for liquid crypto (qvol24 median >= $15M) so runtime < 10s
    liq_cry = [s for s in cry if float(np.nanmedian(c4[s]["qvol24"])) >= 15e6]
    print(f"Testing TL_REJ across {len(cry)} crypto ({len(liq_cry)} liquid for 30M)...", flush=True)
    specs = [
        ("REJ_4H_plain_F25R",      c4, tls, "tl_4h", 14400, 14400, cry,     dict(req_liq=False, oi_neg=False, req_e4_slp=False, tp_r=2.5, max_bars=120)),
        ("REJ_4H_liq_F25R",        c4, tls, "tl_4h", 14400, 14400, cry,     dict(req_liq=True,  z_min=1.25, oi_neg=False, req_e4_slp=False, tp_r=2.5, max_bars=120)),
        ("REJ_4H_liq_oiN_e4",      c4, tls, "tl_4h", 14400, 14400, cry,     dict(req_liq=True,  z_min=1.25, oi_neg=True,  req_e4_slp=True,  tp_r=2.5, max_bars=120)),
        ("REJ_4H_liq_oiN_e4_CH",   c4, tls, "tl_4h", 14400, 14400, cry,     dict(req_liq=True,  z_min=1.25, oi_neg=True,  req_e4_slp=True,  max_bars=120, ch_kw=dict(tp_r=6.0, tr_atr=2.0, tr_at=2.5, floor_r=0.0))),
        ("REJ_1H_liq_F25R",        c1, tls, "tl_1h",  3600,  3600, cry,     dict(req_liq=True,  z_min=1.50, oi_neg=False, req_e4_slp=False, tp_r=2.5, max_bars=180)),
        ("REJ_1H_liq_oiN_e4",      c1, tls, "tl_1h",  3600,  3600, cry,     dict(req_liq=True,  z_min=1.50, oi_neg=True,  req_e4_slp=True,  tp_r=2.5, max_bars=180)),
        ("REJ_4H30M_liq_e4",       c30, tls, "tl_4h", 14400, 1800, liq_cry, dict(req_liq=True,  z_min=1.75, oi_neg=True,  req_e4_slp=True,  tp_r=2.5, max_bars=192)),
        ("REJ_1H30M_liq_e4",       c30, tls, "tl_1h",  3600, 1800, liq_cry, dict(req_liq=True,  z_min=1.75, oi_neg=True,  req_e4_slp=True,  tp_r=2.5, max_bars=192)),
        ("REJ_1D4H_liq_oiN_e4",    c4, tls, "tl_1d", 86400, 14400, cry,     dict(req_liq=True,  z_min=1.25, oi_neg=True,  req_e4_slp=True,  tp_r=3.0, max_bars=120)),
    ]
    out = {}
    for nm, cc, tlm, tk, ts_, es_, sy, kw in specs:
        df_ = run_tl_rejection(cc, tlm, tk, ts_, c4, es_, sy, **kw)
        st = eval_c8(df_, all_days, cap=8, min_qvol24=15e6, r_col="r_real", m_trials=450)
        ss = eval_c8(df_, all_days, cap=8, min_qvol24=15e6, r_col="r_stress", m_trials=450)
        tk_df = st.pop("taken_df", pd.DataFrame()); ss.pop("taken_df", None)
        ex_r = float(tk_df[~((tk_df["xt"] >= OCT10_START) & (tk_df["xt"] < OCT10_END))]["r_real"].sum()) if not tk_df.empty else 0.0
        st["ex_oct10_r"] = round(ex_r, 1); st["st_pf"] = ss["pf"]; st["st_r"] = ss["tot_r"]
        out[nm] = st
        print(f"  {nm:23s} | N={st['n']:4d} WR={st.get('wr',0):4.1f}% PF={st['pf']:.2f} R={st['tot_r']:+6.1f} exO10={ex_r:+6.1f} (IS {st['is_r']:+5.1f} / OOS {st['oos_r']:+5.1f}) Sh={st['sh']:+.2f} stPF={st['st_pf']:.2f} Q+={st['q_pos']}/{st.get('q_tot',0)}", flush=True)

    OUT_JSON.write_text(json.dumps({"elapsed_sec": round(time.time() - t0, 1), "results": out}, indent=2), encoding="utf-8")
    print(f"DONE in {time.time()-t0:.1f}s -> {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()

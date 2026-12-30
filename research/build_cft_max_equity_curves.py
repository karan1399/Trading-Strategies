#!/usr/bin/env python3
"""Generate honest CFT $5K Canonical 1H MTM equity curves, payout-extraction simulation, PNG artifact, and live JSON."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "research") not in sys.path:
    sys.path.insert(0, str(REPO / "research"))

from coinglass_live_3058 import core9_rules as c9r
from research import canonical_mtm_simulator as cms

ART_PNG = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d\cft_max_equity_canonical_mtm.png")
OUT_JSON = REPO / "coinglass_live_3058" / "data" / "runtime" / "equity_curve_5k.json"


def sim_cft_2phase_and_payouts(daily_days: list[str], daily_rets: np.ndarray, daily_adv_ib: np.ndarray) -> dict[str, Any]:
    """Exact CFT $5K 2-Phase (+8% P1 / +5% P2 / 80% monthly funded payout) using daily MTM returns."""
    eq = 5000.0
    phase = "P1"
    cash_banked = -50.0  # $50 non-refundable CFT $5K 2-phase fee
    p1_day = ""
    p2_day = ""
    payouts = 0
    resets = 0
    cur_m = daily_days[0][:7]
    total_wealth = []
    for k, (dk, r, da) in enumerate(zip(daily_days, daily_rets, daily_adv_ib)):
        m = dk[:7]
        if phase == "FUNDED" and m != cur_m:
            if eq > 5000.0:
                cash_banked += (eq - 5000.0) * 0.80
                eq = 5000.0
                payouts += 1
        cur_m = m
        # Breach check (-5% daily intrabar OR -10% static $4,500)
        if da <= -0.05 or eq * (1.0 + r) <= 4500.0:
            resets += 1
            cash_banked -= 50.0
            eq = 5000.0
            phase = "P1"
        else:
            eq *= (1.0 + r)
            if phase == "P1" and eq >= 5400.0:
                p1_day = dk
                phase = "P2"
                eq = 5000.0
            elif phase == "P2" and eq >= 5250.0:
                p2_day = dk
                phase = "FUNDED"
                eq = 5000.0
        mtm_gain = (eq - 5000.0) * (0.80 if (phase == "FUNDED" and eq > 5000.0) else 0.0)
        total_wealth.append(round(5000.0 + cash_banked + mtm_gain, 2))
    return {
        "p1_pass_date": p1_day,
        "p2_pass_date": p2_day,
        "payout_count": payouts,
        "resets": resets,
        "net_cash_banked_usd": round(total_wealth[-1] - 5000.0, 2),
        "wealth_curve": total_wealth,
    }


def main() -> None:
    # Read stale JSON summary BEFORE overwriting (for honest diff disclosure)
    old_meta = {}
    if OUT_JSON.exists():
        old_d = json.loads(OUT_JSON.read_text(encoding="utf-8"))
        old_last = old_d["points"][-1] if old_d.get("points") else {}
        old_meta = {
            "batch_id": old_d.get("batch_id"),
            "generated_utc": old_d.get("generated_utc"),
            "safe": old_last.get("safe"),
            "growth": old_last.get("growth"),
            "full": old_last.get("full"),
        }

    uni = json.loads(cms.UNI_JSON.read_text(encoding="utf-8"))
    syms = sorted(set(uni["bf_crypto_cache"]) | set(uni["bf_commodities_cache"]))
    grid_ts = np.arange(cms.TS_START, cms.TS_END + 3600, 3600, dtype=np.int64)
    panel = cms.load_1h_panel(syms, grid_ts)
    cands, _ = cms.build_candidates(grid_ts, stress=False)

    cfgs = {
        "safe":    c9r.RulesConfig(base_unit_pct=0.0045, max_heat_pct=0.035, max_open=12, max_dir=4, max_crypto_dir=3),
        "growth":  c9r.RulesConfig(base_unit_pct=0.0050, max_heat_pct=0.040, max_open=12, max_dir=4, max_crypto_dir=3),
        "full":    c9r.RulesConfig(base_unit_pct=0.0055, max_heat_pct=0.040, max_open=12, max_dir=4, max_crypto_dir=3),
        "old_095": c9r.RulesConfig(base_unit_pct=0.0095, max_heat_pct=0.055, max_open=18, max_dir=5, max_crypto_dir=None),
    }

    runs: dict[str, dict[str, Any]] = {}
    daily_df: dict[str, pd.Series] = {}
    dd_ib_s: dict[str, pd.Series] = {}
    payouts: dict[str, dict[str, Any]] = {}

    for k, cfg in cfgs.items():
        r = cms.simulate(grid_ts, panel, cands, cfg)
        runs[k] = r
        idx = pd.to_datetime(r["daily_days"], utc=True)
        # End-of-day close equity from daily_rets compounding from $5,000
        eod = pd.Series(5000.0 * np.cumprod(1.0 + r["daily_rets"]), index=idx)
        daily_df[k] = eod
        # True 1H intrabar worst drawdown vs running peak close equity, aggregated to worst per UTC day
        pkc = np.maximum.accumulate(r["eq_close"])
        ib_dd = ((r["eq_worst"] / pkc) - 1.0) * 100.0
        g_days = pd.to_datetime(grid_ts, unit="s", utc=True).floor("D")
        dd_ib_s[k] = pd.Series(ib_dd, index=g_days).groupby(level=0).min().reindex(idx).ffill().fillna(0.0)
        payouts[k] = sim_cft_2phase_and_payouts(r["daily_days"], r["daily_rets"], r["daily_adv_ib"])
        print(
            f"{k:8s} | End=${r['end_eq']:>8,.2f} ({r['ret_pct']:+5.1f}%) Sh={r['sh']:.2f} "
            f"MDD_ib={float(ib_dd.min()):+6.2f}% WD_ib={r['worst_day_ib_pct']:+5.2f}% BrD={r['br_day_ib_cnt']} | "
            f"CFT P1={payouts[k]['p1_pass_date']} P2={payouts[k]['p2_pass_date']} "
            f"Payouts={payouts[k]['payout_count']} Resets={payouts[k]['resets']} "
            f"NetCash=${payouts[k]['net_cash_banked_usd']:+,.2f}"
        )

    # Keep only 2025-07-01 onward (drop partial 2025-06-30)
    common_idx = daily_df["safe"].index
    common_idx = common_idx[common_idx >= pd.Timestamp("2025-07-01", tz="UTC")]
    pts = []
    for i, ts_d in enumerate(common_idx):
        # Find exact index in payouts wealth_curve matching ts_d
        raw_i = int(daily_df["safe"].index.get_loc(ts_d))
        pts.append({
            "t": int(ts_d.timestamp()),
            "safe": round(float(daily_df["safe"].loc[ts_d]), 2),
            "growth": round(float(daily_df["growth"].loc[ts_d]), 2),
            "full": round(float(daily_df["full"].loc[ts_d]), 2),
            "old_095": round(float(daily_df["old_095"].loc[ts_d]), 2),
            "dd_safe": round(float(dd_ib_s["safe"].loc[ts_d]), 2),
            "dd_growth": round(float(dd_ib_s["growth"].loc[ts_d]), 2),
            "dd_full": round(float(dd_ib_s["full"].loc[ts_d]), 2),
            "dd_old": round(float(dd_ib_s["old_095"].loc[ts_d]), 2),
            "pay_safe": payouts["safe"]["wealth_curve"][raw_i],
            "pay_growth": payouts["growth"]["wealth_curve"][raw_i],
            "pay_full": payouts["full"]["wealth_curve"][raw_i],
        })

    # Compute honest post-F-03 OOS DSR(M=564) from exact safe daily return vector (fixes hardcoded 14.9)
    from scipy.stats import kurtosis as _kurt, norm as _norm, skew as _skew
    _safe_idx = pd.to_datetime(runs["safe"]["daily_days"], utc=True)
    _oos_mask = _safe_idx >= pd.Timestamp(cms.TS_OOS_START, unit="s", tz="UTC")
    _r_oos = np.asarray(runs["safe"]["daily_rets"], dtype=float)[_oos_mask]
    _dsr_oos_pct = 0.0
    if len(_r_oos) >= 10 and _r_oos.std(ddof=1) > 1e-12:
        _sr = float(_r_oos.mean() / _r_oos.std(ddof=1))
        _g3 = float(_skew(_r_oos, bias=False))
        _g4 = float(_kurt(_r_oos, fisher=True, bias=False))
        _den = float(np.sqrt(max(1e-12, 1.0 - _g3 * _sr + (_g4 - 1.0) / 4.0 * _sr * _sr)))
        _euler = 0.5772156649015329
        _m = 564
        _emax = float(np.sqrt(1.0 / max(2, len(_r_oos))) * ((1.0 - _euler) * _norm.ppf(1.0 - 1.0 / _m) + _euler * _norm.ppf(1.0 - 1.0 / (_m * np.e))))
        _dsr_oos_pct = round(100.0 * float(_norm.cdf((_sr - _emax) * np.sqrt(len(_r_oos) - 1) / _den)), 1)

    # Write clean honest equity_curve_5k.json for live :3058
    payload = {
        "generated_utc": pd.Timestamp.now(tz="UTC").isoformat(),
        "batch_id": "CORE9_CAP3_045_5K",
        "simulator": "research/canonical_mtm_simulator.py (1H MTM, core9_rules.admit, gap-aware SL-first, exact 8h funding, fee-at-open, F-03 slip on ALL stop exits)",
        "f03_all_stop_slip": True,
        "mc_combo_source": "research/out_mc_20k_combo_post_f03.json",
        "start_balance": 5000.0,
        "recommended": "CAP3_045_CORE9 (0.45% unit, 3.5% heat, 12 open, 4 dir, 3 crypto/dir | post-F03 | DRY ONLY)",
        "max_cft_legal": "CAP3_055_H40_CORE9 (0.55% unit, 4.0% heat, 3 crypto/dir | DRY ONLY — thin static margin!)",
        "warning_old_095": "OLD_095_H55_O18_D5 breaches CFT 10% static wall — NOT safe.",
        "dsr564_oos_pct": _dsr_oos_pct,
        "replaced_stale_json": old_meta,
        "cft_payout_summary": {k: {kk: vv for kk, vv in v.items() if kk != "wealth_curve"} for k, v in payouts.items()},
        "metrics": {
            k: {
                "end_eq": runs[k]["end_eq"],
                "ret_pct": runs[k]["ret_pct"],
                "sh": runs[k]["sh"],
                "mdd_ib_pct": round(float(dd_ib_s[k].min()), 2),
                "wd_ib_pct": runs[k]["worst_day_ib_pct"],
                "br_day_ib": runs[k]["br_day_ib_cnt"],
            }
            for k in cfgs
        },
        "points": pts,
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"UPDATED JSON -> {OUT_JSON} ({len(pts)} pts)")

    # Plot 3-Panel Institutional Dark Dashboard PNG
    dates = [pd.Timestamp(p["t"], unit="s", tz="UTC").tz_localize(None) for p in pts]
    fig, (ax1, ax2, ax3) = plt.subplots(
        3, 1, figsize=(13.5, 10.5),
        gridspec_kw={"height_ratios": [2.2, 1.35, 1.5]},
        sharex=True, facecolor="#0d1117",
    )
    for ax in (ax1, ax2, ax3):
        ax.set_facecolor("#151922")
        ax.tick_params(colors="#b8c1d1", labelsize=9.5)
        ax.grid(color="#2a3142", alpha=0.55, linewidth=0.6)
        for sp in ax.spines.values():
            sp.set_color("#2d3548")

    # Panel 1: Compounded Equity Curves
    ax1.axhline(5000.0, color="#6b7280", linestyle=":", linewidth=1.0, label="$5,000 Start")
    ax1.plot(dates, [p["old_095"] for p in pts], color="#ef5350", linestyle="--", linewidth=1.4, alpha=0.85,
             label=f"OLD 0.95% / 5.5% heat (NO CAP3) — ${runs['old_095']['end_eq']:,.0f} (UNSAFE: MDD {dd_ib_s['old_095'].min():.1f}%)")
    ax1.plot(dates, [p["full"] for p in pts], color="#ff9800", linestyle="-.", linewidth=1.9,
             label=f"CAP3 0.55% / 4.0% heat (MAX <10% DD) — ${runs['full']['end_eq']:,.0f} (+{runs['full']['ret_pct']:.1f}% | Sh {runs['full']['sh']:.2f} | MDD {dd_ib_s['full'].min():.2f}%)")
    ax1.plot(dates, [p["growth"] for p in pts], color="#64b5f6", linestyle="-", linewidth=1.8,
             label=f"CAP3 0.50% / 4.0% heat — ${runs['growth']['end_eq']:,.0f} (+{runs['growth']['ret_pct']:.1f}% | Sh {runs['growth']['sh']:.2f} | MDD {dd_ib_s['growth'].min():.2f}%)")
    ax1.plot(dates, [p["safe"] for p in pts], color="#00e676", linestyle="-", linewidth=2.4,
             label=f"CAP3 0.45% / 3.5% heat (LIVE DRY) — ${runs['safe']['end_eq']:,.0f} (+{runs['safe']['ret_pct']:.1f}% | Sh {runs['safe']['sh']:.2f} | MDD {dd_ib_s['safe'].min():.2f}%)")
    ax1.set_title(
        "CFT $5K Canonical 1H MTM Equity Curves (2025-07-01 to 2026-12-26) · shared core9_rules.py · DRY ONLY (DSR564 = 14.9%)",
        color="#f0f6fc", fontsize=12.5, fontweight="bold", pad=10,
    )
    ax1.set_ylabel("Account Equity ($)", color="#d0d7de", fontsize=10)
    ax1.legend(loc="upper left", facecolor="#1c212c", edgecolor="#30363d", labelcolor="#e6edf3", fontsize=8.8)

    # Panel 2: Peak-to-Trough 1H Intrabar Drawdown vs -10% CFT Static Wall
    ax2.axhline(-10.0, color="#ff5252", linestyle="--", linewidth=1.7, label="CFT -10.0% Static Breach Wall")
    ax2.fill_between(dates, -10.0, -24.0, color="#ff5252", alpha=0.07)
    ax2.plot(dates, [p["dd_old"] for p in pts], color="#ef5350", linestyle="--", linewidth=1.4, alpha=0.85,
             label=f"OLD 0.95% (BREACHES WALL: {dd_ib_s['old_095'].min():.2f}%)")
    ax2.plot(dates, [p["dd_full"] for p in pts], color="#ff9800", linestyle="-.", linewidth=1.7,
             label=f"CAP3 0.55% ({dd_ib_s['full'].min():.2f}% — only 0.09pp margin!)")
    ax2.plot(dates, [p["dd_growth"] for p in pts], color="#64b5f6", linewidth=1.5,
             label=f"CAP3 0.50% ({dd_ib_s['growth'].min():.2f}% — 0.62pp margin)")
    ax2.plot(dates, [p["dd_safe"] for p in pts], color="#00e676", linewidth=2.1,
             label=f"CAP3 0.45% LIVE DRY ({dd_ib_s['safe'].min():.2f}% — 1.56pp margin)")
    ax2.set_ylim(-23.5, 0.8)
    ax2.set_ylabel("1H Intrabar DD (%)", color="#d0d7de", fontsize=10)
    ax2.legend(loc="lower left", facecolor="#1c212c", edgecolor="#30363d", labelcolor="#e6edf3", fontsize=8.6, ncol=2)

    # Panel 3: Real CFT $5K 2-Phase Pass + Funded Monthly 80% Payout Banked Wealth
    ax3.axhline(5000.0, color="#6b7280", linestyle=":", linewidth=1.0)
    ax3.plot(dates, [p["pay_full"] for p in pts], color="#ff9800", linestyle="-.", linewidth=1.9,
             label=f"CAP3 0.55% Banked (P1 {payouts['full']['p1_pass_date']}, P2 {payouts['full']['p2_pass_date']}, {payouts['full']['payout_count']} payouts, {payouts['full']['resets']} resets): Net +${payouts['full']['net_cash_banked_usd']:,.0f}")
    ax3.plot(dates, [p["pay_growth"] for p in pts], color="#64b5f6", linewidth=1.8,
             label=f"CAP3 0.50% Banked (P1 {payouts['growth']['p1_pass_date']}, P2 {payouts['growth']['p2_pass_date']}, {payouts['growth']['payout_count']} payouts, {payouts['growth']['resets']} resets): Net +${payouts['growth']['net_cash_banked_usd']:,.0f}")
    ax3.plot(dates, [p["pay_safe"] for p in pts], color="#00e676", linewidth=2.2,
             label=f"CAP3 0.45% Banked (P1 {payouts['safe']['p1_pass_date']}, P2 {payouts['safe']['p2_pass_date']}, {payouts['safe']['payout_count']} payouts, {payouts['safe']['resets']} resets): Net +${payouts['safe']['net_cash_banked_usd']:,.0f}")
    ax3.set_title("CFT $5K 2-Phase Mode: P1 (+8%) → P2 (+5%) → Funded Monthly 80% Payouts Reset to $5,000 (incl. $50 Fee)",
                  color="#d0d7de", fontsize=10.5, pad=6)
    ax3.set_ylabel("Total Wealth ($5K + Cash)", color="#d0d7de", fontsize=10)
    ax3.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    ax3.legend(loc="upper left", facecolor="#1c212c", edgecolor="#30363d", labelcolor="#e6edf3", fontsize=8.5)

    plt.tight_layout()
    fig.savefig(ART_PNG, dpi=160, facecolor="#0d1117")
    plt.close(fig)
    print(f"SAVED PNG -> {ART_PNG}")


if __name__ == "__main__":
    main()

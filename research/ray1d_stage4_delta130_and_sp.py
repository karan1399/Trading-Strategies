"""Stage 4: Evaluate F5_15M_REC_C12_CH25 on Exact Operational Delta-130 Universe & Caps."""
from __future__ import annotations

import json
import pathlib
import sys

import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import backtest_30m_retest_and_bos as bt
sys.path.insert(0, str(bt.REPO_ROOT))
import ray1d_stage3_portfolio as s3
from liquidation_terminal.engine import delta_z2_executor as dz2

IN_PARQUET = pathlib.Path(__file__).resolve().parent / "out_stage1_trades.parquet"
OUT_JSON = pathlib.Path(__file__).resolve().parent / "out_stage4_delta130.json"
M_STAGE4 = 56


def main():
    df = pd.read_parquet(IN_PARQUET)
    h = dz2.load_delta_pa_helpers(); cfg = h.load_env_config()
    c = h.DeltaClient(cfg["DELTA_API_KEY"], cfg["DELTA_API_SECRET"])
    pr = c.get_public("/v2/products").get("result") or []
    d130_map = {
        str((p.get("underlying_asset") or {}).get("symbol", "")).upper(): p.get("symbol")
        for p in pr
        if p.get("contract_type") == "perpetual_futures"
        and p.get("trading_status") == "operational"
        and (p.get("settling_asset") or {}).get("symbol") == "USD"
    }
    d130_syms = sorted(set(d130_map) & set(df["sym"].unique()))

    # Filter liquid Delta pairs (median 24h qvol >= $10M or trade qvol >= $10M)
    sub_d27 = df[df["is_d27"] == 1]
    sub_d130 = df[df["sym"].isin(d130_syms)]
    sub_d130_10m = sub_d130[sub_d130["qvol24_m"] >= 10.0]

    # Top-60 highest median qvol24 Delta operational perps (for lightweight `:3058` poll budget!)
    med_q = sub_d130.groupby("sym")["qvol24_m"].median().sort_values(ascending=False)
    top60_syms = sorted(med_q.head(60).index.tolist())
    top80_syms = sorted(med_q.head(80).index.tolist())

    print(f"Delta operational in 407: {len(d130_syms)} | Top-60 min med qvol24=${med_q.iloc[59]:.1f}M | Top-80 min=${med_q.iloc[79]:.1f}M")

    f5_legs = ["SHORT_15M_BOS", "SHORT_REC_BRK"]
    def _pred(d):
        return (d["is_bear"] == 1) & (d["btc_de4"] < 0) & (d["eth_de4"] < 0) & (d["cost_r"] <= 0.12)

    tests = [
        ("D27_F5_C4", sub_d27, 4),
        ("D60_F5_C4", sub_d130[sub_d130["sym"].isin(top60_syms)], 4),
        ("D60_F5_C6", sub_d130[sub_d130["sym"].isin(top60_syms)], 6),
        ("D80_F5_C4", sub_d130[sub_d130["sym"].isin(top80_syms)], 4),
        ("D80_F5_C6", sub_d130[sub_d130["sym"].isin(top80_syms)], 6),
        ("D130_LIQ10M_F5_C4", sub_d130_10m, 4),
        ("D130_LIQ10M_F5_C6", sub_d130_10m, 6),
        ("D130_ALL_F5_C6", sub_d130, 6),
    ]
    out = {"top60": top60_syms, "top80": top80_syms, "results": {}}
    print(f"\n{'CONFIG':<20} {'N':>4} {'WR%':>5} {'PF':>5} {'AVG':>7} {'TOT':>6} {'IS':>6} {'OOS':>6} {'OPF':>4} {'MDD':>5} {'dT':>5} {'SH':>4} {'DSR':>5} {'S24_PF':>6} {'D34$':>6}")
    for name, pdf, cap in tests:
        s = pdf[pdf["leg"].isin(f5_legs)]
        s = s[_pred(s)]
        b = s3.sim_portfolio(s, "chan25", "exit_chan25", cap, stress_24bp=False, m_trials=M_STAGE4)
        s24 = s3.sim_portfolio(s, "chan25", "exit_chan25", cap, stress_24bp=True, m_trials=M_STAGE4)
        out["results"][name] = {"base": b, "stress24": s24}
        print(f"{name:<20} {b['n']:>4} {b['wr']:>5.1f} {b['pf']:>5.2f} {b['avg']:>+7.4f} {b['tot']:>+6.1f} {b['is_tot']:>+6.1f} {b['oos_tot']:>+6.1f} {b['oos_pf']:>4.2f} {b['mdd_r']:>+5.1f} {b['day_t']:>+5.2f} {b['sh']:>4.2f} {b['dsr']:>4.1f}% {s24['pf']:>6.2f} {b['d34_end']:>6.2f}")

    OUT_JSON.write_text(json.dumps(out, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()

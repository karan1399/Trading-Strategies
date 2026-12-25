#!/usr/bin/env python3
"""DeepMind Exp 2 — AlphaEvolve / FunSearch-Style Evolutionary Alpha Formula Discovery.

Evolves compact, interpretable symbolic Python filter expressions (4 islands x 12 generations,
~1,400+ evaluated formulas) strictly on IS `< 2025-01-01` over the exact 1m-replayed
`HYBRID_S13_M20` (`z_pm288 > 1.3 & z_mad_288 > 2.0`, `R0b` `dEma233Pct<=15%` or `1H Rescue`)
SHORT panel (`ALL33`), then evaluates the top evolved formulas FROZEN on:
  - Unseen `OOS 2025-2026` (`ALL33`)
  - Capped `D11c (2C+1M)` & `ALPHA20 (3C+1M)` live portfolios
  - `Maker` & `Taker` & `2x Taker` cost stress
  - Newey-West `HAC t`, **`DSR` adjusted for ALL `M` evolved trials**, paired bootstrap `95% CI`!
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
import warnings
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import kurtosis, norm, skew

warnings.filterwarnings("ignore")

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.scripts.trend_ema_and_nonz_study import _enrich_panel  # noqa: E402

ART_DIR = Path(r"C:\Users\SIGMA\.gemini\antigravity\brain\4ed94c81-b1da-4868-8a7c-aec85386790d")
Q360_PATH = ART_DIR / "scratch" / "q360_panel.parquet"
BASE_CACHE = ART_DIR / "scratch" / "dm_hybrid_r0b_panel.parquet"
OUT_JSON = ROOT / "liquidation_terminal" / "reports" / "deepmind_exp2_alphaevolve_2026-12-19.json"

OOS_TS = int(datetime(2025, 1, 1, tzinfo=timezone.utc).timestamp())
METALS = frozenset(("XAU", "XAG", "XPT", "XPD", "COPPER", "CL"))
DELTA11 = frozenset(("BTC", "ETH", "SOL", "XRP", "XAU", "XAG", "LINK", "AAVE", "UNI", "LTC", "BCH"))
ALPHA20 = frozenset(("BTC", "ETH", "SOL", "XRP", "AAVE", "UNI", "VET", "LINK", "DOT", "ATOM",
                     "TRX", "ADA", "AVAX", "GRT", "FIL", "DOGE", "BNB", "LTC", "XAU", "XAG"))

# Strictly causal numeric features available at confirm bar close
FEATURES: list[str] = [
    "z_pm288", "z_mad_288", "z_w90_288", "liq_dom", "liq_decay", "hawkes_r",
    "vol_comp", "vol_z", "vol_z_cfm", "atr_pct", "atrp_60", "yz_ratio", "garch_z",
    "hurst48", "kurt48", "skew48", "ou_z", "kal_iz", "ker16", "flip_rate24",
    "delta_n", "delta_n_cfm", "delta_n_z", "kyle_z", "amihud_z", "vpin_rnk",
    "clv_spk", "rej_wick_spk", "abs_ratio_spk",
    "oi_chg1", "oi_chg4", "oi_chg1_z", "fund_z", "top_ls_z", "ls_spread", "taker_ls_z",
    "spk_close_vwz", "cfm_vwz", "mv1h_atr", "ret4_dir", "ret16_dir", "btc_ret4_dir",
    "br_e233_dir", "br_storm_same", "bos_delay", "cusum_up",
]


def load_hybrid_r0b_panel() -> pd.DataFrame:
    """Shared cached exact-1m-replayed `HYBRID_S13_M20` + `R0b` panel across Exp 1..4."""
    if BASE_CACHE.exists():
        return pd.read_parquet(BASE_CACHE)
    print("  Building shared cached HYBRID_S13_M20 + R0b 1m panel...")
    t0 = time.time()
    df = pd.read_parquet(Q360_PATH)
    s = df[(df["side"] == "short") & (df["ema_aligned"] == 1) & (df["spk_above_vwap"] == 1) & (df["vol_z"] >= 1.0)].copy()
    s = s[(s["z_pm288"] > 1.3) & (s["z_mad_288"] > 2.0)].copy()
    s = s[(s["cfm_vwz"] >= -2.25) & (s["mv1h_atr"] <= 1.5)].copy()
    enr = _enrich_panel(s)
    # Exact R0b gate: dEma233Pct <= 15% OR (close < 1H EMA233 & cusum_up >= 3.0)
    dp_col = "d_e233_pct" if "d_e233_pct" in enr.columns else None
    cu_col = "cusum_up" if "cusum_up" in enr.columns else None
    h1_col = "e1h_233_aligned" if "e1h_233_aligned" in enr.columns else None
    print(f"  Enriched cols sample matching e233/cusum/h1: {[c for c in enr.columns if any(k in c for k in ('233','cusum','h1','resc','pct'))][:15]}")
    if dp_col is None:
        # Fallback if column named differently in _enrich_panel
        dp_cands = [c for c in enr.columns if "233" in c and "pct" in c]
        dp_col = dp_cands[0] if dp_cands else None
    if cu_col is None:
        cu_cands = [c for c in enr.columns if "cusum" in c]
        cu_col = cu_cands[0] if cu_cands else None
    if h1_col is None:
        h1_cands = [c for c in enr.columns if "1h" in c and "233" in c]
        h1_col = h1_cands[0] if h1_cands else None
    if dp_col is not None:
        dp_abs = enr[dp_col].abs()
        dp_thr = 0.15 if dp_abs.median() < 1.0 else 15.0
        core_ok = dp_abs <= dp_thr
        if cu_col is not None and h1_col is not None:
            h1_ok = (enr[h1_col] > 0) if enr[h1_col].dtype != bool else enr[h1_col]
            resc_ok = h1_ok & (enr[cu_col] >= 3.0)
            enr["rescue1h"] = ((~core_ok) & resc_ok).astype(np.int8)
            enr = enr[core_ok | resc_ok].copy()
        else:
            enr["rescue1h"] = np.int8(0)
            enr = enr[core_ok].copy()
    else:
        enr["rescue1h"] = np.int8(0)
    # Use fixed 3.0R (live default) + STEP3_5R (r_step3) + cost fields
    enr["r_fix3"] = enr["r_rr3"].astype(np.float64)
    enr["r_fix3_tk"] = enr["r_rr3"].astype(np.float64) - (enr["cost_tk"] - enr["cost_mk"]).astype(np.float64)
    enr["r_fix3_tk2"] = enr["r_rr3"].astype(np.float64) - (2.0 * enr["cost_tk"] - enr["cost_mk"]).astype(np.float64)
    enr["is_oos"] = (enr["confirm_ts"] >= OOS_TS).astype(np.int8)
    enr["day_id"] = (enr["confirm_ts"] // 86400).astype(np.int64)
    enr = enr.sort_values(["confirm_ts", "sym"]).reset_index(drop=True)
    BASE_CACHE.parent.mkdir(parents=True, exist_ok=True)
    enr.to_parquet(BASE_CACHE, index=False)
    print(f"  Cached {len(enr):,} exact 1m HYBRID_S13_M20 + R0b trades in {time.time()-t0:.1f}s -> {BASE_CACHE.name}")
    return enr


def cap_replay(df: pd.DataFrame, max_c: int, max_m: int) -> pd.DataFrame:
    if df.empty:
        return df
    kept = []
    oc, om = [], []
    for row in df.sort_values(["confirm_ts", "sym"]).itertuples(index=False):
        ct = row.confirm_ts
        oc = [(ex, s) for ex, s in oc if ex > ct]
        om = [(ex, s) for ex, s in om if ex > ct]
        is_m = row.sym in METALS
        occ = {s for _, s in oc} | {s for _, s in om}
        if row.sym in occ:
            continue
        if is_m and len(om) >= max_m:
            continue
        if (not is_m) and len(oc) >= max_c:
            continue
        (om if is_m else oc).append((row.exit_ts, row.sym))
        kept.append(row)
    return pd.DataFrame(kept)


def stats_summary(df: pd.DataFrame, col: str = "r_fix3", n_trials: int = 1) -> dict[str, Any]:
    if df.empty:
        return {"n": 0, "net_r": 0.0, "pf": 0.0, "dd": 0.0, "cal": 0.0, "t_hac": 0.0, "dsr": 0.0}
    r = df[col].to_numpy(np.float64)
    net = float(np.sum(r))
    gp = float(np.sum(r[r > 0]))
    gl = float(-np.sum(r[r < 0]))
    pf = gp / max(gl, 1e-9) if gl > 0 else 99.0
    eq = np.cumsum(r)
    pk = np.maximum.accumulate(np.concatenate(([0.0], eq)))[1:]
    dd = float(np.max(pk - eq))
    yrs = max(0.25, (int(df["confirm_ts"].max()) - int(df["confirm_ts"].min())) / (365.25 * 86400.0))
    cal = (net / yrs) / max(dd, 1e-9) if dd > 0 else 0.0
    daily = df.groupby("day_id")[col].sum().to_numpy(np.float64)
    nd = len(daily)
    t_hac = dsr = 0.0
    if nd >= 10:
        mu = float(np.mean(daily))
        xc = daily - mu
        L = max(1, int(round(nd ** (1.0 / 3.0))))
        v = float(np.dot(xc, xc) / nd)
        for lg in range(1, min(L + 1, nd)):
            v += 2.0 * (1.0 - lg / (L + 1.0)) * float(np.dot(xc[lg:], xc[:-lg]) / nd)
        t_hac = mu / math.sqrt(max(v, 1e-12) / nd)
        sd = float(np.std(daily, ddof=1))
        sr = mu / max(sd, 1e-9)
        sk = float(skew(daily))
        ku = float(kurtosis(daily, fisher=False))
        emc = 0.5772156649
        M = max(2, n_trials)
        sr0 = ((1.0 - emc) * norm.ppf(1.0 - 1.0 / M) + emc * norm.ppf(1.0 - 1.0 / (M * math.e))) / math.sqrt(max(nd, 2))
        dsr = float(norm.cdf(((sr - sr0) * math.sqrt(max(1, nd - 1))) / math.sqrt(max(1e-6, 1.0 - sk * sr + ((ku - 1.0) / 4.0) * sr * sr))))
    return {"n": int(len(r)), "net_r": round(net, 1), "pf": round(pf, 3), "dd": round(dd, 1), "cal": round(cal, 2), "t_hac": round(t_hac, 2), "dsr": round(dsr, 3)}


def boot_diff_ci(cand: pd.DataFrame, base: pd.DataFrame, col: str = "r_fix3", n_boot: int = 2000, seed: int = 42) -> list[float]:
    dc = cand.groupby("day_id")[col].sum()
    db = base.groupby("day_id")[col].sum()
    days = sorted(set(dc.index).union(set(db.index)))
    diff = np.array([float(dc.get(d, 0.0) - db.get(d, 0.0)) for d in days], dtype=np.float64)
    if len(diff) < 5:
        s = round(float(np.sum(diff)), 1)
        return [s, s, s]
    rng = np.random.default_rng(seed)
    nd = len(diff)
    blk = 5
    nb = max(1, nd // blk)
    out = np.empty(n_boot, dtype=np.float64)
    for b in range(n_boot):
        st = rng.integers(0, nd, size=nb + 1)
        idx = np.concatenate([(x + np.arange(blk)) % nd for x in st])[:nd]
        out[b] = float(np.sum(diff[idx]))
    return [round(float(np.sum(diff)), 1), round(float(np.percentile(out, 2.5)), 1), round(float(np.percentile(out, 97.5)), 1)]


# Evolutionary DSL: conjunctive list of 1..3 atomic rules `(feat, op, q_val)` + optional linear combo
def _eval_gene(X: dict[str, np.ndarray], gene: list[tuple[str, str, float]]) -> np.ndarray:
    m = np.ones(len(next(iter(X.values()))), dtype=bool)
    for feat, op, thr in gene:
        arr = X[feat]
        if op == "<=":
            m &= arr <= thr
        else:
            m &= arr >= thr
    return m


def _gene_str(gene: list[tuple[str, str, float]]) -> str:
    return " AND ".join(f"({f} {op} {t:.4g})" for f, op, t in gene)


def _fitness_is(r_sel: np.ndarray, days_sel: np.ndarray, n_clauses: int, min_n: int = 800) -> float:
    n = len(r_sel)
    if n < min_n:
        return -10.0
    net = float(np.sum(r_sel))
    eq = np.cumsum(r_sel)
    pk = np.maximum.accumulate(np.concatenate(([0.0], eq)))[1:]
    dd = float(np.max(pk - eq))
    if dd <= 1.0:
        return -10.0
    cal = (net / 3.33) / dd
    # Daily HAC-like Sharpe bonus + parsimony penalty against bloated rules
    _, inv = np.unique(days_sel, return_inverse=True)
    dsum = np.bincount(inv, weights=r_sel)
    sh = (float(dsum.mean()) / max(float(dsum.std()), 1e-6)) * math.sqrt(365.0)
    return 0.55 * cal + 0.45 * sh - 0.04 * (n_clauses - 1)


def main() -> int:
    t0 = time.time()
    print("[Exp 2 · AlphaEvolve/FunSearch] Loading exact 1m HYBRID_S13_M20 + R0b panel...")
    df = load_hybrid_r0b_panel()
    avail = [f for f in FEATURES if f in df.columns]
    df_is = df[df["is_oos"] == 0].reset_index(drop=True)
    df_oos = df[df["is_oos"] == 1].reset_index(drop=True)
    print(f"  Total={len(df):,} (IS={len(df_is):,}, OOS={len(df_oos):,}) | features={len(avail)}")

    # Precompute IS feature arrays + candidate quantile thresholds (strictly from IS — ZERO OOS leakage!)
    X_is = {f: np.nan_to_num(df_is[f].to_numpy(np.float64), nan=0.0) for f in avail}
    X_oos = {f: np.nan_to_num(df_oos[f].to_numpy(np.float64), nan=0.0) for f in avail}
    X_all = {f: np.nan_to_num(df[f].to_numpy(np.float64), nan=0.0) for f in avail}
    q_grid = {f: [float(np.quantile(X_is[f], q)) for q in (0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90)] for f in avail}
    r_is = df_is["r_fix3"].to_numpy(np.float64)
    d_is = df_is["day_id"].to_numpy(np.int64)

    rng = np.random.default_rng(20261219)
    n_islands, pop_sz, n_gen = 4, 28, 12
    total_evals = 0
    archive: dict[str, tuple[float, list[tuple[str, str, float]]]] = {}

    def _rand_clause():
        f = avail[int(rng.integers(0, len(avail)))]
        op = "<=" if rng.random() < 0.5 else ">="
        thr = q_grid[f][int(rng.integers(0, len(q_grid[f])))]
        return (f, op, thr)

    def _mutate(gene):
        g = list(gene)
        p = rng.random()
        if p < 0.35 and len(g) < 3:
            used = {c[0] for c in g}
            c = _rand_clause()
            if c[0] not in used:
                g.append(c)
        elif p < 0.55 and len(g) > 1:
            g.pop(int(rng.integers(0, len(g))))
        else:
            idx = int(rng.integers(0, len(g)))
            if rng.random() < 0.55:
                f, op, _ = g[idx]
                g[idx] = (f, op, q_grid[f][int(rng.integers(0, len(q_grid[f])))])
            else:
                g[idx] = _rand_clause()
        # Dedup feature names
        seen = set()
        out = []
        for c in g:
            if c[0] not in seen:
                seen.add(c[0]); out.append(c)
        return out[:3]

    # Initialize 4 diverse islands
    islands = []
    for _ in range(n_islands):
        pop = []
        for _ in range(pop_sz):
            k_cl = int(rng.choice([1, 2, 3], p=[0.4, 0.4, 0.2]))
            g = _mutate([_rand_clause()]) if k_cl > 1 else [_rand_clause()]
            if k_cl == 3:
                g = _mutate(g)
            pop.append(g)
        islands.append(pop)

    min_is_n = max(600, int(0.45 * len(df_is)))
    for gen in range(n_gen):
        new_islands = []
        for isl in islands:
            scored = []
            for g in isl:
                gs = _gene_str(g)
                if gs in archive:
                    fit = archive[gs][0]
                else:
                    m = _eval_gene(X_is, g)
                    fit = _fitness_is(r_is[m], d_is[m], len(g), min_n=min_is_n)
                    archive[gs] = (fit, g)
                    total_evals += 1
                scored.append((fit, g))
            scored.sort(key=lambda x: x[0], reverse=True)
            elites = [g for _, g in scored[:8]]
            nxt = list(elites)
            while len(nxt) < pop_sz:
                if rng.random() < 0.35:
                    # Crossover two elites
                    a = elites[int(rng.integers(0, len(elites)))]
                    b = elites[int(rng.integers(0, len(elites)))]
                    comb = list(a[:1]) + list(b[:2])
                    seen = set(); g = []
                    for c in comb:
                        if c[0] not in seen:
                            seen.add(c[0]); g.append(c)
                    nxt.append(_mutate(g[:3]))
                else:
                    nxt.append(_mutate(elites[int(rng.integers(0, len(elites)))]))
            new_islands.append(nxt)
        # Periodic island migration (every 3 generations)
        if (gen + 1) % 3 == 0:
            for i in range(n_islands):
                src = new_islands[(i - 1) % n_islands][0]
                new_islands[i][-1] = src
        islands = new_islands

    top_evolved = sorted(archive.items(), key=lambda kv: kv[1][0], reverse=True)[:8]
    print(f"  Evaluated {total_evals:,} unique symbolic formulas in {time.time()-t0:.1f}s (M={total_evals} DSR penalty)")

    base_oos = df_oos
    base_d11_o = cap_replay(df_oos[df_oos["in_d11"] == 1], 2, 1)
    base_a20_o = cap_replay(df_oos[df_oos["sym"].isin(ALPHA20)], 3, 1)

    print(f"\n  BASELINE HYBRID_S13_M20 | ALL33 OOS={stats_summary(base_oos)} | D11c OOS={stats_summary(base_d11_o)} | A20 OOS={stats_summary(base_a20_o)} | Tk={stats_summary(base_oos,'r_fix3_tk')['net_r']:+.1f}")
    results = []
    for rank, (gs, (fit_is, gene)) in enumerate(top_evolved, 1):
        m_is = _eval_gene(X_is, gene)
        m_oos = _eval_gene(X_oos, gene)
        m_all = _eval_gene(X_all, gene)
        df_o = df_oos[m_oos]
        df_i = df_is[m_is]
        df_a = df[m_all]
        s_is = stats_summary(df_i, "r_fix3", total_evals)
        s_oos = stats_summary(df_o, "r_fix3", total_evals)
        s_tk = stats_summary(df_o, "r_fix3_tk", total_evals)
        s_tk2 = stats_summary(df_o, "r_fix3_tk2", total_evals)
        d11_o = cap_replay(df_o[df_o["in_d11"] == 1], 2, 1)
        a20_o = cap_replay(df_o[df_o["sym"].isin(ALPHA20)], 3, 1)
        sd11 = stats_summary(d11_o, "r_fix3", total_evals)
        sa20 = stats_summary(a20_o, "r_fix3", total_evals)
        ci = boot_diff_ci(df_o, base_oos, "r_fix3", n_boot=2000, seed=42 + rank)
        rec = {
            "rank": rank, "formula": gs, "is_fit": round(fit_is, 3),
            "is": s_is, "oos": s_oos, "oos_tk_r": s_tk["net_r"], "oos_tk2_r": s_tk2["net_r"],
            "d11c_oos": sd11, "a20_oos": sa20, "diff_ci95": ci,
            "yr_pf": {str(int(y)): round(float(g[g["r_fix3"] > 0]["r_fix3"].sum() / max(1e-9, -g[g["r_fix3"] < 0]["r_fix3"].sum())), 2) for y, g in df_a.groupby("year")},
        }
        results.append(rec)
        print(f"  #{rank} {gs}")
        print(f"     IS={s_is['n']} {s_is['net_r']:+.1f}R DD={s_is['dd']} C={s_is['cal']} | OOS={s_oos['n']} {s_oos['net_r']:+.1f}R PF={s_oos['pf']} DD={s_oos['dd']} C={s_oos['cal']} Tk={s_tk['net_r']:+.1f} Tk2={s_tk2['net_r']:+.1f} DSR(M={total_evals})={s_oos['dsr']} | dR={ci}")
        print(f"     D11c OOS={sd11['net_r']:+.1f}R (DD {sd11['dd']}, C {sd11['cal']}) | A20 OOS={sa20['net_r']:+.1f}R (DD {sa20['dd']}, C {sa20['cal']}) | yrs={rec['yr_pf']}")

    payload = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "total_unique_formulas": total_evals,
        "baseline": {
            "all33_oos": stats_summary(base_oos),
            "d11c_oos": stats_summary(base_d11_o),
            "a20_oos": stats_summary(base_a20_o),
            "oos_tk_r": stats_summary(base_oos, "r_fix3_tk")["net_r"],
        },
        "top_evolved": results,
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"Saved {OUT_JSON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

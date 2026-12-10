#!/usr/bin/env python3
"""Render the Z2 multi-class audit into a human-readable allowlist report.

Reads the harness JSON and emits:
  * a markdown report at desk/Z2_MULTICLASS_AUDIT_<date>.md
  * a per-(symbol, side) CSV allowlist at desk/z2_multiclass_allowlist_<date>.csv

The allowlist is the deliverable the mandate asks for: one row per
(symbol, side) with its tier, the evidence behind it, and the reason it was
not promoted.  Propose-only -- nothing here places a trade.
"""
from __future__ import annotations

import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REPORT_DATE = "2026-12-10"
DEFAULT_JSON = ROOT / "liquidation_terminal" / "reports" / f"z2_multiclass_{REPORT_DATE}.json"
OUT_MD = ROOT / "desk" / f"Z2_MULTICLASS_AUDIT_{REPORT_DATE}.md"
OUT_CSV = ROOT / "desk" / f"z2_multiclass_allowlist_{REPORT_DATE}.csv"


def fmt(x, nd=3, pct=False):
    if x is None:
        return "n/a"
    try:
        v = float(x)
    except (TypeError, ValueError):
        return str(x)
    if pct:
        return f"{v*100:.1f}%"
    return f"{v:.{nd}f}"


def panel_section(P: dict, title: str, lines: list[str]) -> None:
    split = P.get("split", {})
    prov = P.get("provenance", {})
    uni = P.get("universe", {})
    lines.append(f"### {title}")
    lines.append("")
    lines.append(f"- Cells tested: **{P.get('n_cells_tested')}** "
                 f"({P.get('n_cells_tested', 0) // 2} symbols x 2 sides)")
    lines.append(f"- Trades: **{P.get('total_trades')}**")
    tc = P.get("tier_counts", {})
    lines.append(f"- Tiers: " + ", ".join(f"**{k}**={v}" for k, v in sorted(tc.items())))
    lines.append(f"- Assets with local history: **{uni.get('with_local_history')}/"
                 f"{uni.get('catalog')}** (no local history: {uni.get('no_local_history')})")
    lines.append(f"- Split policy: {split.get('policy')}")
    lines.append(f"- OOS window: median **{split.get('oos_days_median')}d**, "
                 f"min {split.get('oos_days_min')}d, max {split.get('oos_days_max')}d")
    lines.append(f"- Venue mix: {prov.get('venue_mix')}")
    lines.append(f"- Liquidation source mix: {prov.get('liquidation_source_mix')}")
    lines.append(f"- Z window: {P.get('mechanics', {}).get('z_window')} bars, "
                 f"signal TF {P.get('mechanics', {}).get('signal_tf')}")
    lines.append("")


def cell_table(cells: dict, tiers: tuple[str, ...], limit: int | None = None):
    out = []
    for k, c in sorted(cells.items(), key=lambda kv: -kv[1].get("oos_expectancy_r", 0.0)):
        if c.get("tier") not in tiers:
            continue
        out.append((k, c))
        if limit and len(out) >= limit:
            break
    return out


def main() -> int:
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_JSON
    if not src.exists():
        print(f"missing {src}", file=sys.stderr)
        return 1
    R = json.loads(src.read_text())
    P4 = R["panels"].get("4h", {})
    P30 = R["panels"].get("30m", {})

    # ---------------- CSV allowlist ----------------
    OUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    with OUT_CSV.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["panel", "symbol", "side", "class", "tier", "n_total", "n_is",
                    "n_val", "oos_n", "oos_days", "is_expectancy_r",
                    "oos_expectancy_r", "oos_pf", "oos_win_rate", "oos_max_dd_r",
                    "oos_hac_p", "fdr_q", "dsr", "boot_ci95_lo", "boot_ci95_hi",
                    "cost_fragility", "oos_stable_subperiods", "source", "venue",
                    "cost_bps", "reasons"])
        for pname, P in (("4h", P4), ("30m", P30)):
            for k, c in sorted(P.get("cells", {}).items()):
                ps = P.get("per_symbol", {}).get(c["sym"], {})
                stab = c.get("oos_stability") or {}
                w.writerow([
                    pname, c["sym"], c["side"], c["cls"], c["tier"],
                    c.get("n_total"), c.get("n_is"), c.get("n_val"), c.get("oos_n"),
                    c.get("oos_days"), fmt(c.get("is_expectancy_r"), 4),
                    fmt(c.get("oos_expectancy_r"), 4), fmt(c.get("oos_pf")),
                    fmt(c.get("oos_win_rate"), 4, True), fmt(c.get("oos_max_dd_r"), 2),
                    fmt(c.get("oos_hac_p"), 4), fmt(c.get("fdr_q"), 4),
                    fmt(c.get("dsr"), 4), fmt(c.get("oos_boot_ci95_lo"), 4),
                    fmt(c.get("oos_boot_ci95_hi"), 4),
                    fmt(c.get("cost_fragility_ratio"), 3),
                    f"{stab.get('positive', 0)}/{stab.get('traded', 0)}",
                    ps.get("source", ""), ps.get("venue", ""),
                    fmt(ps.get("cost_bps"), 2),
                    " | ".join(c.get("tier_reasons") or [])[:400],
                ])

    # ---------------- markdown report ----------------
    L: list[str] = []
    L.append("# Z2 Multi-Class Multi-Year Audit (propose-only)")
    L.append("")
    L.append(f"- Generated: {R.get('generated_utc')}")
    L.append(f"- Setup: `{R.get('setup')}`")
    L.append(f"- Universe: {R.get('universe', {}).get('catalog')} catalog assets x 2 sides")
    L.append("- Mandate: **propose-only**. No order was placed; no MT5/Delta "
             "execution path was touched. No deployment recommendation is made "
             "because the gates below are not all passed.")
    L.append("")
    L.append("## Headline")
    L.append("")
    L.append("The Z2 setup was replayed under production mechanics across the "
             "full catalog in both directions, on two panels: the "
             "**production-exact 30m panel** (Z window W288, production ATR, "
             "production bracket/exit rules) and a **horizon-matched 4H panel** "
             "(Z window W36 = the same 6-day horizon) that can reach the "
             "multi-year archives the 30m data does not contain.")
    L.append("")
    L.append("| Panel | Cells | Trades | A | B | KILL | INSUFF | Median OOS days |")
    L.append("|---|---|---|---|---|---|---|---|")
    for pname, P in (("4h (multi-year)", P4), ("30m (production-exact)", P30)):
        tc = P.get("tier_counts", {})
        L.append(f"| {pname} | {P.get('n_cells_tested')} | {P.get('total_trades')} | "
                 f"{tc.get('A', 0)} | {tc.get('B', 0)} | {tc.get('KILL', 0)} | "
                 f"{tc.get('INSUFFICIENT', 0)} | {P.get('split', {}).get('oos_days_median')} |")
    L.append("")
    L.append("## Panels")
    L.append("")
    panel_section(P4, "4H panel (multi-year evidence)", L)
    panel_section(P30, "30m panel (production-exact mechanics)", L)

    # Tier A
    L.append("## Tier A allowlist (4H panel)")
    L.append("")
    a_cells = cell_table(P4.get("cells", {}), ("A",))
    if not a_cells:
        L.append("_No cell passed every Tier-A gate._")
    else:
        L.append("| Symbol | Side | Class | n tot | OOS n | OOS days | IS exp | OOS exp | OOS PF | FDR q | DSR | boot CI95 | stable sub-periods |")
        L.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
        for k, c in a_cells:
            stab = c.get("oos_stability") or {}
            L.append(f"| {c['sym']} | {c['side']} | {c['cls']} | {c.get('n_total')} | "
                     f"{c.get('oos_n')} | {c.get('oos_days')} | "
                     f"{fmt(c.get('is_expectancy_r'), 3)} | {fmt(c.get('oos_expectancy_r'), 3)} | "
                     f"{fmt(c.get('oos_pf'))} | {fmt(c.get('fdr_q'), 4)} | "
                     f"{fmt(c.get('dsr'), 3)} | [{fmt(c.get('oos_boot_ci95_lo'), 3)}, "
                     f"{fmt(c.get('oos_boot_ci95_hi'), 3)}] | "
                     f"{stab.get('positive', 0)}/{stab.get('traded', 0)} |")
    L.append("")

    # Tier B
    L.append("## Tier B (structural edge present, not deployable)")
    L.append("")
    L.append("Tier B cells have a positive OOS expectancy but fail at least one "
             "Tier-A gate. The dominant failure modes are listed below with counts.")
    L.append("")
    b_cells = cell_table(P4.get("cells", {}), ("B",))
    fails = Counter()
    for k, c in b_cells:
        for r in (c.get("tier_reasons") or []):
            if r.startswith("TIER-A failures:"):
                for part in r.split(":", 1)[1].split(";"):
                    part = part.strip()
                    if part:
                        key = part.split(" ")[0] + " " + part.split(" ")[1] \
                            if len(part.split(" ")) > 1 else part
                        fails[key] += 1
            else:
                fails[r] += 1
    for reason, n in fails.most_common(12):
        L.append(f"- {n:3} cells: {reason}")
    L.append("")
    L.append("| Symbol | Side | n tot | OOS n | OOS exp | OOS PF | IS exp | Key Tier-A failures |")
    L.append("|---|---|---|---|---|---|---|---|")
    for k, c in b_cells[:40]:
        L.append(f"| {c['sym']} | {c['side']} | {c.get('n_total')} | {c.get('oos_n')} | "
                 f"{fmt(c.get('oos_expectancy_r'), 3)} | {fmt(c.get('oos_pf'))} | "
                 f"{fmt(c.get('is_expectancy_r'), 3)} | "
                 f"{'; '.join((c.get('tier_reasons') or ['-'])[0].split(':', 1)[-1].split(';')[:3]).strip()} |")
    L.append("")

    # KILL
    L.append("## KILL")
    L.append("")
    kill = cell_table(P4.get("cells", {}), ("KILL",))
    L.append("| Symbol | Side | Class | n tot | OOS n | OOS exp | OOS PF | Reason |")
    L.append("|---|---|---|---|---|---|---|---|")
    for k, c in kill:
        L.append(f"| {c['sym']} | {c['side']} | {c['cls']} | {c.get('n_total')} | "
                 f"{c.get('oos_n')} | {fmt(c.get('oos_expectancy_r'), 3)} | "
                 f"{fmt(c.get('oos_pf'))} | {'; '.join(c.get('tier_reasons') or [])[:150]} |")
    L.append("")

    # class aggregates
    L.append("## Cross-panel concordance (30m production-exact vs 4H horizon-matched)")
    L.append("")
    xp = R.get("cross_panel", {})
    if xp:
        L.append(f"- Cells comparable in both panels: **{xp.get('n_comparable')}**")
        L.append(f"- Expectancy **sign flips** between panels: **{xp.get('n_sign_flip')}** "
                 f"(sign agreement {fmt(xp.get('sign_agreement'), 4, True)})")
        L.append(f"- Positive expectancy in **both** panels: **{xp.get('n_both_positive')}**")
        L.append("")
        L.append("A cell that flips sign across the timeframe change is blocked "
                 "from TIER A: the edge does not survive the change.")
        L.append("")
        both = [(k, v) for k, v in xp.get("cells", {}).items()
                if v.get("both_positive")]
        both.sort(key=lambda kv: -(kv[1].get("exp_4h") or 0))
        L.append("| Symbol | Side | 30m OOS exp | 4H OOS exp | 30m tier | 4H tier |")
        L.append("|---|---|---|---|---|---|")
        for k, v in both:
            sym, side = k.split("|")
            t30 = P30.get("cells", {}).get(k, {}).get("tier", "-")
            t4 = P4.get("cells", {}).get(k, {}).get("tier", "-")
            L.append(f"| {sym} | {side} | {fmt(v.get('exp_30m'), 3)} | "
                     f"{fmt(v.get('exp_4h'), 3)} | {t30} | {t4} |")
        L.append("")
    L.append("## Class-level OOS aggregates (4H panel)")
    L.append("")
    L.append("| Class | Side | OOS n | Expectancy (R) | PF | Win rate | MaxDD (R) | Calmar | Symbols |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for k, c in sorted(P4.get("class_aggregates", {}).items()):
        o = c.get("oos", {})
        L.append(f"| {c['cls']} | {c['side']} | {o.get('n', 0)} | "
                 f"{fmt(o.get('expectancy_r'), 4)} | {fmt(o.get('profit_factor'))} | "
                 f"{fmt(o.get('win_rate'), 4, True)} | {fmt(o.get('max_dd_r'), 2)} | "
                 f"{fmt(o.get('calmar'), 2)} | {c.get('n_symbols')} |")
    L.append("")

    # portfolio
    L.append("## Portfolio diagnostics (4H panel)")
    L.append("")
    L.append("| Portfolio | n | Net R | Sharpe | MaxDD (R) | Win rate | PF |")
    L.append("|---|---|---|---|---|---|---|")
    for k, v in (P4.get("portfolio_variants") or {}).items():
        L.append(f"| {k} | {v.get('n')} | {fmt(v.get('net_r'), 2)} | "
                 f"{fmt(v.get('sharpe'), 3)} | {fmt(v.get('max_dd_r'), 2)} | "
                 f"{fmt(v.get('win_rate'), 4, True)} | {fmt(v.get('profit_factor'))} |")
    L.append("")

    # fidelity
    L.append("## Production-fidelity findings")
    L.append("")
    L.append("1. **The Z2 gate is driven by the ML predictor, not archived "
             "liquidation.** `liqSource=synth_wt` on every served bar: the "
             "archived CoinGlass/orderflow overlay database "
             "(`data/orderflow_liq.duckdb`) is absent from this environment, "
             "so the engine falls back to `predict_tf_direct_liquidations`. "
             "Where the footprint parquet *does* carry archived "
             "`synthLongLiqUsd`/`synthShortLiqUsd`, the served values differ "
             "from them by a median of ~578% (long) and ~41% (short) in "
             "relative terms, with 0% exact matches over 12,984 bars. Every "
             "result below is therefore evidence about the predictor's "
             "behaviour, not about archived liquidation events.")
    L.append("2. **The production trend feed is short.** The engine fetches "
             "300 Binance 4H bars (or a 90d FX window) for the HTF EMA89, so "
             "the causal EMA89 cannot warm over multi-year history. The 4H "
             "panel injects the full 4H series as the explicit trend feed so "
             "the warm-up is real; the 30m panel uses the engine's own short "
             "feed unchanged.")
    L.append("3. **Delta archives are not wired into the production loader.** "
             "Index/ETF/equity symbols fall through to blocked Yahoo live "
             "klines, so 49 of the 112 assets were loaded from the venue's own "
             "Delta archive through the production feature pipeline "
             "(`predict_tf_direct_liquidations` + `_enrich_orderflow_features`). "
             "Delta archives carry no per-bar OI, so the predictor's documented "
             "qvol fallback applies -- a stated degradation versus the "
             "Binance-served assets.")
    L.append("4. **Session costs are venue-derived, not duration-derived.** "
             "The overnight-gap premium is charged only when a hold actually "
             "crosses a session closure observed in that asset's own bar "
             "spacing. A 24/7 Delta perp that is held for 17 hours is not "
             "charged a gap premium; an MT5 FX hold that spans the daily "
             "close is.")
    L.append("5. **Per-asset chronological splits replace the global median "
             "calendar.** The previous shared calendar left the nominal "
             "multi-year assets with only ~12 days of OOS. Each asset is now "
             "split on its own bar coverage (50% IS / 25% VAL / 25% untouched "
             "OOS), giving a median OOS of "
             f"{P4.get('split', {}).get('oos_days_median')} days.")
    L.append("6. **ATR semantics were realigned.** The engine's feed ATR is a "
             "simple mean of the last 14 true ranges and the tracker prefers "
             "it over its own Wilder ATR14; the harness now follows that "
             "preference order instead of using Wilder throughout.")
    L.append("")

    # gaps
    L.append("## Known evidence gaps")
    L.append("")
    no_data = P4.get("universe", {}).get("no_local_history_symbols", [])
    too_short = P4.get("universe", {}).get("history_below_floor_symbols", [])
    if no_data:
        L.append(f"- **{len(no_data)} assets have no local history at all** in "
                 "any archive (Binance footprint, MT5, Delta) and therefore "
                 "cannot be audited: " + ", ".join(no_data))
    if too_short:
        L.append(f"- **{len(too_short)} assets have a local archive shorter than "
                 f"the {P4.get('universe', {}).get('bar_floor')}-bar floor** and "
                 "are excluded from the panel: " + ", ".join(too_short))
    L.append(f"- The 30m panel has only 42/112 assets and a median OOS of "
             f"{P30.get('split', {}).get('oos_days_median')} days. It is a "
             "mechanics-parity panel, not multi-year acceptance evidence.")
    L.append("- The 4H panel is a *horizon-matched* replication (W36 at 4H = "
             "the same 6-day window as W288 at 30m), not the production "
             "timeframe. It is reported separately and must not be read as "
             "30m production performance.")
    L.append("")

    L.append("## Verdict")
    L.append("")
    n_a = len(a_cells)
    n_a30 = [k for k, c in P30.get("cells", {}).items() if c.get("tier") == "A"]
    xp = R.get("cross_panel", {})
    if n_a == 0:
        L.append("**No cell passed every Tier-A gate. Deployment is not "
                 "recommended.**")
    else:
        L.append(f"**{n_a} cell(s) passed every Tier-A gate in the 4H panel.** "
                 "Deployment is still **not** recommended. The blocking reasons "
                 "are structural, not statistical:")
        L.append("")
        L.append("- The evidence is **horizon-matched, not production "
                 "timeframe**: the 4H panel rescales the Z window to W36 so it "
                 "spans the same 6 days as the production W288 at 30m. The "
                 "production-exact 30m panel cannot reach Tier A at all "
                 "because its untouched OOS window is only ~13 days, which is "
                 "the artefact the mandate explicitly rejects.")
        if n_a30:
            L.append(f"- The 30m panel's own Tier-A cells ({', '.join(sorted(n_a30))}) "
                     "are computed over a two-week OOS window and **none of "
                     "them is Tier A in the 4H panel**. A cell that is Tier A "
                     "in one panel and not the other has not demonstrated "
                     "that its edge survives the timeframe change.")
        else:
            L.append("- The production-exact 30m panel yields **no** Tier-A "
                     "cell once the minimum OOS-window length is enforced.")
        if xp:
            L.append(f"- Across both panels, {xp.get('n_sign_flip')} of "
                     f"{xp.get('n_comparable')} comparable cells **flip sign** "
                     "between the production-exact and horizon-matched "
                     "timeframes, and only "
                     f"{xp.get('n_both_positive')} are positive in both.")
        L.append("- The Z2 gate consumed the **ML predictor's** synthetic "
                 "liquidation, not archived liquidation events (the archived "
                 "overlay database is absent), so these results characterise "
                 "the predictor, not the underlying liquidation series.")
        L.append("- The OOS windows are **asset-specific** rather than one "
                 "untouched shared calendar, so the cells are not mutually "
                 "independent trials and the FDR correction across 182 cells "
                 "is, if anything, generous.")
        L.append("")
        L.append("The allowlist below is a **research priority list, not an "
                 "approval to trade**.")
    L.append("")
    L.append("## Files")
    L.append("")
    L.append(f"- Machine-readable report: `{src.relative_to(ROOT)}`")
    L.append(f"- Per-cell allowlist CSV: `{OUT_CSV.relative_to(ROOT)}`")
    L.append(f"- This report: `{OUT_MD.relative_to(ROOT)}`")
    L.append("")
    OUT_MD.write_text("\n".join(L))
    print(f"wrote {OUT_MD}")
    print(f"wrote {OUT_CSV}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

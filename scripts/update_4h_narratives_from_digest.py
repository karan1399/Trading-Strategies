#!/usr/bin/env python3
"""Deterministic 4H Narrative Synthesizer (Canonical Standard v2).

Combines:
  1. `historical_data/coinglass_macro/checklist_4h.json` (T-1 CoinGlass API + cross-asset Yahoo macro)
  2. `historical_data/coinglass_macro/deep_4h_digest.json` (deep FF articles, calendar, X 6Q + 3 handles, CG ETF subpages)
  3. Live price, `ema233_4h`, and `d_ema233_pct` from `http://127.0.0.1:3058/api/status`

Computes a transparent Composite Macro Score (-100 bearish .. +100 bullish),
assigns decisive `SHORT` / `LONG` / `MIXED` per asset across all 48 tri-layout
coins (TX16 + VJ16 + L3-16), and atomically writes `data/macro_narrative.json` via
`narrative_write_lock` + `invalidate_macro_narrative_cache()` (`evu = now + 8h`,
preserving legacy `enabled=False` on `BCH, XMR, YFI, XLM, DASH`).
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from liquidation_terminal.engine.macro_narrative import (  # noqa: E402
    invalidate_macro_narrative_cache,
    narrative_write_lock,
)

CK_PATH = REPO_ROOT / "historical_data" / "coinglass_macro" / "checklist_4h.json"
DIGEST_PATH = REPO_ROOT / "historical_data" / "coinglass_macro" / "deep_4h_digest.json"
MN_PATH = REPO_ROOT / "data" / "macro_narrative.json"
LEGACY_DISABLED = {"BCH", "XMR", "YFI", "XLM", "DASH"}
ALL36 = [
    "BTC", "AAVE", "APT", "XRP", "ETC", "XLM", "XAU", "AVAX",
    "ADA", "OP", "FIL", "HBAR", "ETH", "XAG", "BNB", "DOGE",
    "SUI", "SOL", "TAO", "BCH", "DOT", "SEI", "UNI", "LINK",
    "TIA", "INJ", "NEAR", "LTC", "LDO", "TRX", "ARB", "ZEC",
    "CL", "BZ", "NVDA", "TQQQ",
    "ONDO", "STRK", "HYPE", "GTC", "GOOGL", "INTC", "SPCX", "MSTR",
    "RIVER", "BEAT", "PAXG", "QQQ",
]


def compute_macro_score(
    ck: dict[str, Any],
    dg: dict[str, Any],
    *,
    breadth_below_pct: float | None = None,
    mkt_liq_regime: dict[str, Any] | None = None,
) -> tuple[int, dict[str, int], str]:
    """Return (score in [-100, +100], component breakdown, regime label)."""
    items = ck.get("items") or {}
    macro = ck.get("cross_asset_macro") or {}
    liqs = ck.get("liquidations_live") or {}
    sent = dg.get("sentiment") or ck.get("deep_sentiment") or {}

    parts: dict[str, int] = {}

    # 1. ETF 5D net flow (±25)
    etf5 = float((items.get("etf_flows") or {}).get("etf_5d_usd") or 0.0)
    if etf5 <= -500e6: parts["etf_5d"] = -25
    elif etf5 < 0: parts["etf_5d"] = -12
    elif etf5 >= 500e6: parts["etf_5d"] = 25
    elif etf5 > 0: parts["etf_5d"] = 12
    else: parts["etf_5d"] = 0

    # 2. Coinbase Premium 1D + 5D (±15)
    cb = items.get("coinbase_premium") or {}
    cb1 = float(cb.get("pct_1d") or 0.0)
    cb5 = float(cb.get("pct_5d_avg") or 0.0)
    cb_s = (-8 if cb1 < 0 else (8 if cb1 > 0 else 0)) + (-7 if cb5 < 0 else (7 if cb5 > 0 else 0))
    parts["cb_prem"] = cb_s

    # 3. BTC Spot 5D netflow (±10)
    sp5 = float((items.get("btc_spot_1d") or {}).get("net_5d_usd") or 0.0)
    parts["btc_spot_5d"] = -10 if sp5 < -50e6 else (-4 if sp5 < 0 else (10 if sp5 > 50e6 else 4 if sp5 > 0 else 0))

    # 4. Cross-Asset Macro (DXY, US10Y, OIL, SPY/QQQ) (±20)
    dxy5 = float((macro.get("DXY") or {}).get("chg_5d_pct") or 0.0)
    tnx = float((macro.get("US10Y") or {}).get("price") or 0.0)
    oil5 = float((macro.get("OIL") or {}).get("chg_5d_pct") or 0.0)
    qqq5 = float((macro.get("QQQ") or {}).get("chg_5d_pct") or 0.0)
    m_s = 0
    if dxy5 > 0.3: m_s -= 7
    elif dxy5 < -0.3: m_s += 7
    if tnx >= 4.75: m_s -= 6
    elif 0 < tnx <= 4.0: m_s += 6
    if oil5 > 2.5: m_s -= 4
    elif oil5 < -2.5: m_s += 4
    if qqq5 > 1.0: m_s += 3
    elif qqq5 < -1.0: m_s -= 3
    parts["cross_asset"] = max(-20, min(20, m_s))

    # 5. Live 24h Total Liquidations Imbalance (±20 — 542d parity proven P=0.996/0.999!)
    # Prefers :3058 48-asset aggregate imb_24h = (S-L)/(S+L), falls back to BTC h24_long_share_pct.
    ml_imb24 = (mkt_liq_regime or {}).get("imb_24h")
    if isinstance(ml_imb24, (int, float)):
        if float(ml_imb24) > 0.30:
            parts["liq_imb"] = 20
        elif float(ml_imb24) < -0.30:
            parts["liq_imb"] = -15
        else:
            parts["liq_imb"] = int(round(-float(ml_imb24) * 20.0))
    else:
        btc_ls_share = float((liqs.get("BTC") or {}).get("h24_long_share_pct") or 50.0)
        parts["liq_imb"] = -15 if btc_ls_share >= 65.0 else (20 if btc_ls_share <= 35.0 else 0)

    # 6. Deep FF Articles + X Home + 6 Live Searches + 3 Handles + CG Pro Sentiment
    # Bound weight honestly (±8 when < 80 items scored, ±20 only when rich) so 35 noisy tweets cannot flip the whole book.
    items_sc = int(sent.get("items_scored") or 0)
    sent_cap = 20 if items_sc >= 80 else (8 if items_sc >= 15 else 0)
    bear_pct = float(sent.get("bear_share_pct") or 50.0)
    parts["deep_sentiment"] = max(-sent_cap, min(sent_cap, int(round((50.0 - bear_pct) * (sent_cap / 50.0)))))

    # 6b. Basket 4H breadth (±10) — objective % of 48 assets trading below 4H EMA233
    if breadth_below_pct is not None:
        if breadth_below_pct >= 75.0: parts["breadth_4h"] = -10
        elif breadth_below_pct >= 60.0: parts["breadth_4h"] = -5
        elif breadth_below_pct <= 25.0: parts["breadth_4h"] = 10
        elif breadth_below_pct <= 40.0: parts["breadth_4h"] = 5
        else: parts["breadth_4h"] = 0

    # 7. Deribit Options P/C context (auth-free API primary, fallback CG Pro page if present)
    pro_s = 0
    der_c = (dg.get("deribit_options") or {}).get("currencies") or {}
    btc_pc = (der_c.get("BTC") or {}).get("total_pc")
    if isinstance(btc_pc, (int, float)):
        if float(btc_pc) >= 0.85:
            pro_s -= 4
        elif 0.1 < float(btc_pc) <= 0.55:
            pro_s += 4
    else:
        cg_pages = dg.get("cg_pages") or {}
        opt_pg = cg_pages.get("CG_options") or {}
        opt_blob = " ".join((opt_pg.get("summary_lines") or []) + (opt_pg.get("table_rows") or []))
        import re as _re
        m_pc = _re.search(r"(?:Put/Call|P/C)\s*(?:Ratio)?[^0-9]{0,12}(\d\.\d{1,3})", opt_blob, _re.I)
        if m_pc:
            pc_val = float(m_pc.group(1))
            if pc_val >= 0.85:
                pro_s -= 4
            elif 0.1 < pc_val <= 0.55:
                pro_s += 4
    parts["cg_pro_ctx"] = max(-8, min(8, pro_s))

    total = max(-100, min(100, sum(parts.values())))
    if total <= -25:
        regime = "RISK_OFF_SHORT"
    elif total >= 25:
        regime = "RISK_ON_LONG"
    else:
        regime = "NEUTRAL_MIXED"
    return total, parts, regime


def main() -> int:
    ck = json.loads(CK_PATH.read_text(encoding="utf-8"))
    dg = json.loads(DIGEST_PATH.read_text(encoding="utf-8")) if DIGEST_PATH.exists() else {}
    op_path = REPO_ROOT / "historical_data" / "coinglass_macro" / "operator_positioning_4h.json"
    op_pos = json.loads(op_path.read_text(encoding="utf-8")) if op_path.exists() else {}

    st = json.loads(urllib.request.urlopen("http://127.0.0.1:3058/api/status", timeout=8).read())
    by_sym = {a["sym"]: a for a in (st.get("assets") or [])}
    missing = [s for s in ALL36 if s not in by_sym]
    if missing:
        raise RuntimeError(f"Missing assets from :3058: {missing}")

    mkt_liq = st.get("market_liq_regime") or {}
    from scripts.continuous_narrative_sync import evaluate_flow_liq_regime, fetch_rest_spot_4h_summary  # single shared truth
    cg_flows = dg.get("cg_flows") or {}
    if not cg_flows:
        fp_cdp = REPO_ROOT / "historical_data" / "coinglass_macro" / "live_flows_cdp.json"
        if fp_cdp.exists():
            try:
                cg_flows = json.loads(fp_cdp.read_text(encoding="utf-8"))
            except Exception:
                cg_flows = {}
    rest_spot = fetch_rest_spot_4h_summary()
    flow_eval = evaluate_flow_liq_regime(cg_flows.get("futures"), cg_flows.get("spot"), mkt_liq, rest_spot=rest_spot)
    below_cnt = sum(1 for s in ALL36 if float(by_sym[s].get("ema233_4h") or 0.0) > 0 and float(by_sym[s].get("d_ema233_pct") or 0.0) < -0.5)
    breadth_below_pct = round(100.0 * below_cnt / len(ALL36), 1)
    score, parts, raw_regime = compute_macro_score(ck, dg, breadth_below_pct=breadth_below_pct, mkt_liq_regime=mkt_liq)
    base_no_flow = score - int(parts.get("liq_imb") or 0)
    if flow_eval["regime"] == "FLOW_SQUEEZE_HOLD":
        parts["liq_imb"] = int(flow_eval["score_adj"])
        score = max(-100, min(100, base_no_flow + parts["liq_imb"]))
        raw_regime = "NEUTRAL_MIXED"

    items = ck.get("items") or {}
    macro = ck.get("cross_asset_macro") or {}
    fr_map = ck.get("funding_rates_32") or {}
    sp_map = ck.get("spot_flows_30_m") or {}
    sent = dg.get("sentiment") or {}
    cats = dg.get("asset_catalysts") or {}
    sc = dg.get("sources_checked") or ck.get("sources_checked") or {}
    cnts = dg.get("counts") or {}
    ok_n = int(cnts.get("sources_content_ok") if cnts.get("sources_content_ok") is not None else sum(1 for v in sc.values() if v == "OK"))
    tot_n = len(sc)

    etf5_m = float((items.get("etf_flows") or {}).get("etf_5d_usd") or 0.0) / 1e6
    etf1_m = float((items.get("etf_flows") or {}).get("etf_1d_usd") or 0.0) / 1e6
    btc_sp1_m = float((items.get("btc_spot_1d") or {}).get("net_1d_usd") or 0.0) / 1e6
    cb1 = float((items.get("coinbase_premium") or {}).get("pct_1d") or 0.0)
    der_opt = dg.get("deribit_options") or {}
    bn_pos = (dg.get("binance_positioning") or {}).get("assets") or {}
    exp_alerts = der_opt.get("expiry_alerts") or []
    div_alerts: list[str] = []
    if cb1 < -0.05 and etf1_m >= 100.0:
        div_alerts.append(f"CB_PREM_VS_ETF1D(CB={cb1:+.3f}%,ETF1d=${etf1_m:+.0f}M)")
    if cb1 < -0.05 and btc_sp1_m >= 200.0:
        div_alerts.append(f"CB_PREM_VS_SPOT1D(CB={cb1:+.3f}%,Spot1d=${btc_sp1_m:+.0f}M)")
    btc_bn = bn_pos.get("BTC") or {}
    if isinstance(btc_bn.get("basis_bp"), (int, float)) and btc_bn["basis_bp"] <= -2.0 and float(btc_bn.get("ret_7d_pct") or 0.0) >= 5.0:
        div_alerts.append(f"NEG_PERP_BASIS_BOUNCE(BTC basis={btc_bn['basis_bp']:+.1f}bp,7d={btc_bn.get('ret_7d_pct'):+.1f}%)")
    exp_tag = ""
    if exp_alerts:
        exp_bits = [f"{a['ccy']}_{a['exp']}=${a['notional_b']}B({a['hours_to_expiry']:.1f}h)" for a in exp_alerts]
        exp_tag = f" EXP=[{','.join(exp_bits)}]"
    div_tag = f" DIV=[{','.join(div_alerts)}]" if div_alerts else ""
    dxy_p = (macro.get("DXY") or {}).get("price")
    tnx_p = (macro.get("US10Y") or {}).get("price")
    oil_p = (macro.get("OIL") or {}).get("price")
    bear_pct = sent.get("bear_share_pct")
    cg_pages = dg.get("cg_pages") or {}
    pro_tags = [
        k.replace("CG_", "") for k in ("CG_calendar", "CG_cftc", "CG_options", "CG_opt_netprem", "CG_opt_maxpain", "CG_onchain")
        if sc.get(k) == "OK" and (len((cg_pages.get(k) or {}).get("table_rows", [])) > 0 or len(str((cg_pages.get(k) or {}).get("body_excerpt") or "")) >= 400)
    ]
    pro_txt = f" Pro=[{','.join(pro_tags)}]" if pro_tags else ""
    ob_btc = op_pos.get("large_orderbook_btc") or {}
    op_tag = f" OB_BTC={ob_btc.get('bid_pct')}%bid" if ob_btc.get("ok") else ""

    now_ts = int(time.time())
    now_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()
    evu = now_ts + 8 * 3600

    counts = {"SHORT": 0, "LONG": 0, "MIXED": 0}
    non_short = []

    with narrative_write_lock(MN_PATH):
        raw = json.loads(MN_PATH.read_text(encoding="utf-8"))
        # Hysteresis + 2-close confirmation (enter SHORT <= -30 for 2 wakes, hold until > -10; LONG gated on validation)
        prev_reg = str(raw.get("composite_macro_regime") or raw_regime)
        prev_hyst = raw.get("regime_hysteresis") or {}
        short_streak = int(prev_hyst.get("short_streak") or (2 if prev_reg == "RISK_OFF_SHORT" else 0))
        long_validated = bool(raw.get("long_regime_validated", False))
        if score <= -30:
            short_streak = min(short_streak + 1, 99)
        else:
            short_streak = 0
        if flow_eval["regime"] == "FLOW_SQUEEZE_HOLD":
            regime = "NEUTRAL_MIXED"
        elif prev_reg == "RISK_OFF_SHORT":
            regime = "RISK_OFF_SHORT" if score <= -10 else "NEUTRAL_MIXED"
        elif short_streak >= 2:
            regime = "RISK_OFF_SHORT"
        elif score >= 30 and long_validated:
            regime = "RISK_ON_LONG"
        else:
            regime = "NEUTRAL_MIXED"
        ml_tag = ""
        if isinstance(mkt_liq.get("imb_24h"), (int, float)):
            ml_tag = f" MktLiq24={mkt_liq['imb_24h']:+.2f}[{mkt_liq.get('regime','?')},12h={mkt_liq.get('imb_12h')},4h={mkt_liq.get('imb_4h')},sdom={mkt_liq.get('sdom_24h')}]"
        base_ctx = (
            f"Score={score:+d} [{regime}] Flow={flow_eval['regime']} brd={breadth_below_pct:.0f}%<E233 ({ok_n}/{tot_n} content OK, {sent.get('items_scored',0)} items {bear_pct}% bear) | "
            f"ETF5=${etf5_m:.1f}M CB1={cb1:+.4f}% DXY={dxy_p} 10Y={tnx_p}% OIL=${oil_p}{ml_tag}{pro_txt}{op_tag}{exp_tag}{div_tag}"
        )
        raw["updated_at_utc"] = now_iso
        raw["last_check_utc"] = now_iso
        raw["base_macro_score_no_flow"] = int(base_no_flow)
        raw["composite_macro_score"] = score
        raw["composite_macro_parts"] = parts
        raw["composite_macro_regime"] = regime
        raw["composite_raw_regime"] = raw_regime
        raw["market_liq_regime"] = mkt_liq
        raw["continuous_flow_regime"] = {**flow_eval, "updated_utc": now_iso}
        raw["basket_breadth_below_e233_pct"] = breadth_below_pct
        raw["regime_hysteresis"] = {"short_streak": short_streak, "prev_regime": prev_reg, "long_regime_validated": long_validated}
        raw["sources_content_ok"] = ok_n
        raw["sources_total"] = tot_n
        raw["deribit_expiry_alerts"] = exp_alerts
        raw["divergence_alerts"] = div_alerts
        raw["deribit_options_summary"] = {
            ccy: {
                "spot": (der_opt.get("currencies") or {}).get(ccy, {}).get("spot"),
                "total_pc": (der_opt.get("currencies") or {}).get(ccy, {}).get("total_pc"),
                "top_expiry": ((der_opt.get("currencies") or {}).get(ccy, {}).get("top_expiries") or [None])[0],
            }
            for ccy in ("BTC", "ETH")
        }
        raw["binance_positioning_summary"] = bn_pos
        raw["operator_positioning_summary"] = {
            "generated_at_utc": op_pos.get("generated_at_utc"),
            "coverage": op_pos.get("coverage"),
            "ob_btc_bid_pct": ob_btc.get("bid_pct"),
            "ob_btc_binance_glitch": ob_btc.get("binance_suspect_glitch"),
        }
        assets = raw.setdefault("assets", {})
        for s in ALL36:
            a = by_sym[s]
            px = float(a.get("price") or 0.0)
            e4 = float(a.get("ema233_4h") or 0.0)
            dp = float(a.get("d_ema233_pct") or 0.0)
            if regime == "RISK_OFF_SHORT":
                narr = "SHORT" if (e4 > 0 and dp < -0.5) else "MIXED"
            elif regime == "RISK_ON_LONG":
                narr = "LONG" if (e4 > 0 and dp > 0.5) else "MIXED"
            else:
                narr = "MIXED"
            # Dedicated asset-class macro buckets across ALL 48 assets (no crypto-flow leakage onto gold/oil/equities!)
            if s in ("XAU", "PAXG", "XAG"):
                m_key = "SILVER" if s == "XAG" else "GOLD"
                g_chg5 = float(((macro.get(m_key)) or {}).get("chg_5d_pct") or 0.0)
                if e4 > 0 and dp < -0.5 and g_chg5 <= 0.5:
                    narr = "SHORT"
                elif e4 > 0 and dp > 0.5 and g_chg5 > 1.0:
                    narr = "LONG"
                else:
                    narr = "MIXED"
            elif s in ("CL", "BZ"):
                o_chg5 = float(((macro.get("OIL")) or {}).get("chg_5d_pct") or 0.0)
                if e4 > 0 and dp < -0.5 and o_chg5 <= 1.0:
                    narr = "SHORT"
                elif e4 > 0 and dp > 0.5 and o_chg5 >= 1.0:
                    narr = "LONG"
                else:
                    narr = "MIXED"
            elif s in ("NVDA", "TQQQ", "QQQ", "GOOGL", "INTC", "SPCX"):
                q_chg5 = float(((macro.get("QQQ")) or {}).get("chg_5d_pct") or 0.0)
                if e4 > 0 and dp < -0.5 and q_chg5 <= 1.0:
                    narr = "SHORT"
                elif e4 > 0 and dp > 0.5 and q_chg5 >= 1.0:
                    narr = "LONG"
                else:
                    narr = "MIXED"

            counts[narr] += 1
            if narr != "SHORT":
                non_short.append((s, narr, px, round(e4, 4), dp))

            fr_info = fr_map.get(s) or {}
            sp_info = sp_map.get(s) or {}
            cat_info = cats.get(s) or {}
            extra = []
            if fr_info.get("avg_pct") is not None:
                extra.append(f"FR={fr_info['avg_pct']:+.4f}%")
            if sp_info.get("net_5d_m") is not None:
                extra.append(f"S5=${sp_info['net_5d_m']:+.1f}M")
            if cat_info.get("mentions"):
                extra.append(f"X/FF={cat_info['mentions']}m({cat_info['bear']}B/{cat_info['bull']}U)")
            extra_txt = (" | " + " ".join(extra)) if extra else ""

            prev = dict(assets.get(s) or {})
            prev["narrative"] = narr
            prev["updated_at_utc"] = now_iso
            prev["evidence_valid_until"] = evu
            prev["macro_score"] = score
            prev["reason"] = f"4H StdV2 {now_iso[:19]}Z: {s} {px:.5g} ({dp:+.2f}% vs 4H E233 {e4:.5g}). {base_ctx}{extra_txt}"
            if s in LEGACY_DISABLED:
                prev["enabled"] = False
            assets[s] = prev
        for ls in LEGACY_DISABLED:
            if ls in assets:
                assets[ls]["enabled"] = False
        raw["regime_summary"] = f"4H StdV2 {now_iso[:19]}Z: {base_ctx} | narr={counts}"
        tmp = MN_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        tmp.replace(MN_PATH)
    invalidate_macro_narrative_cache()

    ck["composite_macro_score"] = score
    ck["composite_macro_parts"] = parts
    ck["composite_macro_regime"] = regime
    ck["market_liq_regime"] = mkt_liq
    ck["narrative_counts"] = counts
    CK_PATH.write_text(json.dumps(ck, indent=2), encoding="utf-8")

    print(f"=== 4H NARRATIVE SYNTHESIS DONE ({now_iso[:19]}Z) ===")
    print(f"COMPOSITE SCORE: {score:+d} [{regime}] parts={parts}")
    print(f"NARRATIVES ({len(ALL36)}): {counts} | non_short={non_short}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

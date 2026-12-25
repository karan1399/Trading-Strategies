#!/usr/bin/env python3
"""Bulletproof Continuous Flow + Liquidation Day-Narrative Synchronizer (v4).

Runs in ~2-4s every 15 minutes (and at the end of every 4H macro wake) with ZERO
fragile X/Pro tab scraping:
  1. Live `:3058` 48-asset Total Liquidations (`1h/4h/12h/24h`, `mkt_imb_24h` proven P=0.996/0.999).
  2. Persistent Debug Chrome tabs (`cg_flows_cdp.py`, read-only):
       - Futures Netflow (`coinglass.com/inflow-outflow`, `4h/12h/24h + 15m/1h`)
       - Spot Netflow    (`coinglass.com/spot-inflow-outflow`, `4h/12h/24h + 15m/1h`)
  3. Auth-free `capi.coinglass.com` `4h` aggregated spot fallback (`BTC/ETH/SOL` `24h` sum)
     so sustained 24h spot-inflow squeeze protection works even if Chrome tabs aren't open.

Fail-safe rule: Bullish/squeeze alignment (`FLOW_SQUEEZE_HOLD`) immediately pauses crypto
shorts (`SHORT -> MIXED`) mid-day; never blindly triggers unvalidated `LONG` entries.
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
from scripts.cg_client import fetch_decrypted  # noqa: E402
from scripts.cg_flows_cdp import read_coinglass_flows_cdp  # noqa: E402

MN_PATH = REPO_ROOT / "data" / "macro_narrative.json"
LIVE_FLOW_OUT = REPO_ROOT / "historical_data" / "coinglass_macro" / "live_flows_cdp.json"
ST_URL = "http://127.0.0.1:3058/api/status"

CRYPTO_EXEMPT_TRADFI: frozenset[str] = frozenset({
    "XAU", "PAXG", "XAG", "CL", "BZ", "NVDA", "TQQQ", "QQQ", "GOOGL", "INTC", "SPCX",
})
LEGACY_DISABLED: frozenset[str] = frozenset({"BCH", "XMR", "YFI", "XLM", "DASH"})


def fetch_rest_spot_4h_summary() -> dict[str, Any]:
    """Zero-browser fallback: BTC/ETH/SOL CoinGlass 4h & 24h aggregated spot netflows."""
    out: dict[str, Any] = {"ok": False, "assets": {}, "all3_24h_pos": False, "btc_4_12_24_pos": False}
    try:
        for sym in ("BTC", "ETH", "SOL"):
            u = (
                "https://capi.coinglass.com/api/v2/kline?diff=false&minLimit=false&limit=12"
                f"&interval=h4&symbol=ALL%23{sym}%23aggregated_spot_buy_sell_usd"
            )
            raw = fetch_decrypted(u)
            if not isinstance(raw, list) or len(raw) < 6:
                continue
            nets = [float(x[1]) - float(x[2]) for x in sorted(raw, key=lambda r: int(r[0])) if len(x) >= 3]
            if len(nets) >= 6:
                out["assets"][sym] = {
                    "4h": round(nets[-1], 0),
                    "12h": round(sum(nets[-3:]), 0),
                    "24h": round(sum(nets[-6:]), 0),
                }
        a = out["assets"]
        out["ok"] = all(s in a for s in ("BTC", "ETH", "SOL"))
        if out["ok"]:
            out["all3_24h_pos"] = all(a[s]["24h"] > 0.0 for s in ("BTC", "ETH", "SOL"))
            out["btc_4_12_24_pos"] = (a["BTC"]["4h"] > 0.0 and a["BTC"]["12h"] > 0.0 and a["BTC"]["24h"] > 0.0)
    except Exception:
        pass
    return out


def evaluate_flow_liq_regime(
    fut_block: dict[str, Any] | None,
    spot_block: dict[str, Any] | None,
    mkt_liq: dict[str, Any] | None,
    *,
    rest_spot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Synthesize Futures Netflow + Spot Netflow + 48-asset Liq Imbalance into deterministic regime."""
    f_ok = (fut_block or {}).get("status") == "OK"
    s_ok = (spot_block or {}).get("status") == "OK"
    f_sm = (fut_block or {}).get("summary") or {}
    s_sm = (spot_block or {}).get("summary") or {}
    ml = mkt_liq or {}
    rs = rest_spot or {}

    imb24 = ml.get("imb_24h")
    imb12 = ml.get("imb_12h")
    imb4 = ml.get("imb_4h")
    imb1 = ml.get("imb_1h")
    act24 = int(ml.get("assets_with_liq_24h") or 0)
    liq_sqz = (act24 >= 12 and isinstance(imb24, (int, float)) and float(imb24) > 0.30)

    # Check synchronized spot 24h buying (BTC+ETH+SOL > 0 from CDP or REST fallback)
    s_maj = s_sm.get("majors") or {}
    cdp_sp3_pos = (
        s_ok
        and all((s_maj.get(sym) or {}).get("24h") is not None for sym in ("BTC", "ETH", "BNB"))
        and all(float(s_maj[sym]["24h"]) > 0.0 for sym in ("BTC", "ETH"))
        and float((s_sm.get("top20_usd") or {}).get("4h") or 0.0) > 0.0
        and (
            float((s_maj.get("SOL") or {}).get("24h") or 0.0) > 0.0
            or bool(rs.get("all3_24h_pos"))
        )
    )
    rest_sp3_pos = bool(rs.get("all3_24h_pos"))
    dual_top20_bull = bool(f_ok and s_ok and f_sm.get("top20_all3_pos") and s_sm.get("top20_all3_pos"))
    dual_btc_bull = bool(f_ok and s_ok and f_sm.get("btc_all3_pos") and s_sm.get("btc_all3_pos"))

    reasons: list[str] = []
    if liq_sqz:
        reasons.append(f"MKT_SQZ_VETO(imb24={imb24:+.3f}>+0.30)")
    if dual_top20_bull or dual_btc_bull:
        reasons.append("DUAL_FLOW_BULL(fut+spot_4_12_24h)")
    if rest_sp3_pos or cdp_sp3_pos:
        reasons.append("SPOT_ALL3_24H_BULL(btc+eth+sol>0)")

    alerts: list[str] = []
    f_15_neg = ((f_sm.get("top20_usd") or {}).get("15m") or 0.0) < 0.0 if f_ok else False
    s_15_neg = ((s_sm.get("top20_usd") or {}).get("15m") or 0.0) < 0.0 if s_ok else False
    if reasons and f_15_neg and s_15_neg:
        alerts.append("15M_REVERSAL_WATCH(fut+spot_15m<0)")
    if f_ok and s_ok and f_sm.get("top20_all3_neg") and s_sm.get("top20_all3_neg"):
        alerts.append("DUAL_FLOW_BEAR_ALIGNED(fut+spot_4_12_24h<0)")

    if reasons:
        flow_regime = "FLOW_SQUEEZE_HOLD"
        score_adj = 20
    elif (
        (isinstance(imb24, (int, float)) and float(imb24) < -0.15)
        or (f_ok and f_sm.get("top20_all3_neg"))
        or (s_ok and s_sm.get("top20_all3_neg"))
    ):
        flow_regime = "FLOW_BEAR_ACTIVE"
        score_adj = -15 if (isinstance(imb24, (int, float)) and float(imb24) < -0.30) else -8
    else:
        flow_regime = "FLOW_NEUTRAL"
        score_adj = 0

    return {
        "regime": flow_regime,
        "reasons": reasons,
        "alerts": alerts,
        "score_adj": score_adj,
        "liq_imb_1h": imb1,
        "liq_imb_4h": imb4,
        "liq_imb_12h": imb12,
        "liq_imb_24h": imb24,
        "fut_ok": f_ok,
        "spot_ok": s_ok,
        "fut_top20": f_sm.get("top20_usd") or {},
        "spot_top20": s_sm.get("top20_usd") or {},
        "rest_spot": rs.get("assets") or {},
    }


def run_sync(*, open_if_missing: bool = False) -> dict[str, Any]:
    now_ts = int(time.time())
    now_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat()

    flows = read_coinglass_flows_cdp(open_if_missing=open_if_missing, save_path=LIVE_FLOW_OUT)
    rest_spot = fetch_rest_spot_4h_summary()
    st = json.loads(urllib.request.urlopen(ST_URL, timeout=8).read().decode("utf-8"))
    mkt_liq = st.get("market_liq_regime") or {}
    by_sym = {a["sym"].upper(): a for a in (st.get("assets") or [])}

    flow_eval = evaluate_flow_liq_regime(
        flows.get("futures"), flows.get("spot"), mkt_liq, rest_spot=rest_spot,
    )

    flips: list[str] = []
    with narrative_write_lock(MN_PATH):
        raw = json.loads(MN_PATH.read_text(encoding="utf-8"))
        prev_fl_reg = str((raw.get("continuous_flow_regime") or {}).get("regime") or "")
        parts = dict(raw.get("composite_macro_parts") or {})
        base_no_flow = raw.get("base_macro_score_no_flow")
        if base_no_flow is None:
            cur_score = int(raw.get("composite_macro_score") or 0)
            base_no_flow = cur_score - int(parts.get("liq_imb") or 0)
            raw["base_macro_score_no_flow"] = int(base_no_flow)

        new_parts = {**parts, "liq_imb": int(flow_eval["score_adj"])}
        new_score = max(-100, min(100, int(base_no_flow) + int(flow_eval["score_adj"])))
        long_val = bool(raw.get("long_regime_validated", False))

        if flow_eval["regime"] == "FLOW_SQUEEZE_HOLD":
            eff_regime = "NEUTRAL_MIXED"
        elif new_score <= -25:
            eff_regime = "RISK_OFF_SHORT"
        elif new_score >= 25 and long_val:
            eff_regime = "RISK_ON_LONG"
        else:
            eff_regime = "NEUTRAL_MIXED"

        assets = raw.setdefault("assets", {})
        crypto_scope = {s for s in by_sym if s not in CRYPTO_EXEMPT_TRADFI}
        counts = {"SHORT": 0, "LONG": 0, "MIXED": 0}
        for sym, entry in assets.items():
            sym_u = sym.upper()
            if sym_u in LEGACY_DISABLED:
                entry["enabled"] = False
            if sym_u not in crypto_scope:
                cur_m = str(entry.get("narrative") or "MIXED").upper()
                counts[cur_m] = counts.get(cur_m, 0) + 1
                continue
            a_live = by_sym.get(sym_u)
            cur_n = str(entry.get("narrative") or "MIXED").upper()
            e4 = float((a_live or {}).get("ema233_4h") or 0.0)
            dp = float((a_live or {}).get("d_ema233_pct") or 0.0)
            if eff_regime == "RISK_OFF_SHORT":
                new_n = "SHORT" if (e4 > 0.0 and dp < -0.5) else "MIXED"
            elif eff_regime == "RISK_ON_LONG" and long_val:
                new_n = "LONG" if (e4 > 0.0 and dp > 0.5) else "MIXED"
            else:
                new_n = "MIXED"
            if new_n != cur_n:
                flips.append(f"{sym}:{cur_n}->{new_n}")
            entry["narrative"] = new_n
            entry["updated_at_utc"] = now_iso
            entry["evidence_valid_until"] = now_ts + 8 * 3600
            entry["macro_score"] = new_score
            counts[new_n] = counts.get(new_n, 0) + 1

        raw["updated_at_utc"] = now_iso
        raw["last_check_utc"] = now_iso
        raw["composite_macro_parts"] = new_parts
        raw["composite_macro_score"] = new_score
        raw["composite_macro_regime"] = eff_regime
        raw["market_liq_regime"] = mkt_liq
        raw["continuous_flow_regime"] = {**flow_eval, "updated_utc": now_iso, "prev_regime": prev_fl_reg}
        raw["regime_summary"] = (
            f"ContV4 {now_iso[:19]}Z: Score={new_score:+d} [{eff_regime}] Flow={flow_eval['regime']} "
            f"Reasons={flow_eval['reasons'] or ['NONE']} Alerts={flow_eval['alerts'] or ['NONE']} narr={counts}"
        )
        tmp = MN_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        tmp.replace(MN_PATH)
    invalidate_macro_narrative_cache()

    return {
        "updated_utc": now_iso,
        "score": new_score,
        "base_no_flow": int(base_no_flow),
        "eff_regime": eff_regime,
        "flow_regime": flow_eval["regime"],
        "reasons": flow_eval["reasons"],
        "alerts": flow_eval["alerts"],
        "flips": flips[:15],
        "flip_cnt": len(flips),
        "fut_ok": flow_eval["fut_ok"],
        "spot_ok": flow_eval["spot_ok"],
        "fut_top20": flow_eval["fut_top20"],
        "spot_top20": flow_eval["spot_top20"],
        "mkt_imb_24h": mkt_liq.get("imb_24h"),
        "counts": counts,
    }


def main() -> int:
    res = run_sync(open_if_missing=False)
    print(f"=== CONTINUOUS FLOW+LIQ SYNC ({res['updated_utc'][:19]}Z) ===")
    print(f"REGIME: {res['eff_regime']} (Score={res['score']:+d}, Base={res['base_no_flow']:+d}) | Flow={res['flow_regime']} | MktImb24={res['mkt_imb_24h']}")
    print(f"CDP   : fut_ok={res['fut_ok']} top20={res['fut_top20']} | spot_ok={res['spot_ok']} top20={res['spot_top20']}")
    print(f"FLAGS : reasons={res['reasons']} alerts={res['alerts']} | flips={res['flip_cnt']} {res['flips']}")
    print(f"COUNTS: {res['counts']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

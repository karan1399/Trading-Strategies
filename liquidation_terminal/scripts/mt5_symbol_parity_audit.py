#!/usr/bin/env python3
"""READ-ONLY feed-vs-broker parity audit for every enabled narrative symbol.

Never sends an order and never changes Market Watch (no `symbol_select`).  For each enabled
asset it resolves the MT5 symbol the executor would route to and reports the price grid,
contract-size risk, spread gates and the feed/broker price ratio the executor must translate.

    python liquidation_terminal/scripts/mt5_symbol_parity_audit.py [--base-url http://localhost:3057]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.engine.z2_live_executor import (  # noqa: E402
    SYMBOL_EXPIRATION_SPECIFIED,
    _SCALED_MT5_PROXY_SYMS,
    _mt5_candidates,
    _symbol_factor_bucket,
    spread_ceiling_bps_for_symbol,
)
from scripts.mt5_order_risk import ACCOUNT_LOGIN, HARD_CAP_USD  # noqa: E402

SL_ATR_MULT = 2.25


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://localhost:3057")
    ap.add_argument("--narrative", default="data/macro_narrative.json")
    ap.add_argument("--out", default="liquidation_terminal/reports/mt5_symbol_parity_audit.json")
    args = ap.parse_args()
    import MetaTrader5 as mt5

    if not mt5.initialize():
        print(f"MT5 init failed: {mt5.last_error()}")
        return 2
    try:
        account = mt5.account_info()
        if account is None or int(account.login) != ACCOUNT_LOGIN:
            print(f"Refusing to audit: connected login {getattr(account, 'login', None)} != {ACCOUNT_LOGIN}")
            return 2
        cfg = json.loads((ROOT / args.narrative).read_text(encoding="utf-8"))
        syms = [k for k, v in (cfg.get("assets") or {}).items() if isinstance(v, dict) and v.get("enabled", True)]
        rows = []
        for sym in syms:
            row: dict = {"sym": sym, "bucket": _symbol_factor_bucket(sym), "flags": []}
            info, msym = None, ""
            for cand in _mt5_candidates(sym):
                info = mt5.symbol_info(cand)
                if info is not None:
                    msym = cand
                    tick = mt5.symbol_info_tick(cand)
                    if tick is not None and float(tick.bid or 0.0) > 0.0:
                        break
            if info is None:
                row["flags"].append("UNRESOLVED_ON_BROKER")
                rows.append(row)
                continue
            tick = mt5.symbol_info_tick(msym)
            bid, ask = (float(tick.bid or 0.0), float(tick.ask or 0.0)) if tick is not None else (0.0, 0.0)
            point, tick_size = float(info.point), float(info.trade_tick_size or 0.0)
            row.update(msym=msym, digits=int(info.digits), point=point, tick_size=tick_size, contract_size=float(info.trade_contract_size),
                       vol_min=float(info.volume_min), vol_step=float(info.volume_step), stops_level_pts=int(info.trade_stops_level or 0),
                       trade_mode=int(info.trade_mode), visible=bool(info.visible), bid=bid, ask=ask)
            if not bid or ask < bid:
                row["flags"].append("NO_LIVE_QUOTE" + ("" if info.visible else "(not in Market Watch)"))
            if int(info.trade_mode) != 4:
                row["flags"].append(f"TRADE_MODE_{int(info.trade_mode)}")
            if tick_size > 0 and abs(tick_size - point) > point * 1e-6:
                row["flags"].append(f"TICK_GT_POINT({tick_size:g} vs {point:g})")
            if not (int(getattr(info, "expiration_mode", 0) or 0) & SYMBOL_EXPIRATION_SPECIFIED):
                row["flags"].append("NO_SPECIFIED_EXPIRY(limit-on-drift unavailable)")
            feed_px = feed_atr = 0.0
            try:
                feed = json.load(urllib.request.urlopen(f"{args.base_url}/api/liq/spike-feed?sym={sym}", timeout=45))
                closed = [c for c in (feed.get("candles") or []) if c.get("isClosed") is not False]
                if closed:
                    feed_px, feed_atr = float(closed[-1].get("close") or 0.0), float(closed[-1].get("atr") or 0.0)
                row.update(feed_venue=feed.get("klineVenue"), feed_fallback=bool(feed.get("klineFallback")), feed_stale=bool(feed.get("stale")))
                if feed.get("klineFallback") or feed.get("stale"):
                    row["flags"].append("FEED_DEGRADED")
            except Exception as exc:
                row["flags"].append(f"FEED_ERR:{type(exc).__name__}")
            if bid and feed_px:
                mid = 0.5 * (bid + ask)
                ratio = mid / feed_px
                sp_bps = (ask - bid) / mid * 1e4
                ceiling = spread_ceiling_bps_for_symbol(sym)
                row.update(feed_close=feed_px, ratio=round(ratio, 5), spread_bps=round(sp_bps, 2), spread_ceiling_bps=ceiling)
                if abs(ratio - 1.0) > 0.01 and sym not in _SCALED_MT5_PROXY_SYMS:
                    row["flags"].append(f"BASIS_{(ratio - 1) * 100:+.2f}%_NOT_IN_PROXY_SET(drift veto will fire)")
                elif abs(ratio - 1.0) > 0.01:
                    row["flags"].append(f"PROXY_SCALE_{ratio:.4f}")
                if sp_bps > ceiling:
                    row["flags"].append(f"SPREAD_OVER_CEILING({sp_bps:.1f}>{ceiling:.1f}bps)")
                if feed_atr > 0:
                    stop_dist = SL_ATR_MULT * feed_atr * ratio
                    pnl = mt5.order_calc_profit(mt5.ORDER_TYPE_SELL, msym, float(info.volume_min), bid, bid + stop_dist + (ask - bid))
                    row.update(stop_dist=round(stop_dist, int(info.digits)), spread_sl_ratio=round((ask - bid) / stop_dist, 4),
                               min_lot_risk_usd=round(-float(pnl), 2) if pnl is not None else None)
                    if pnl is None:
                        row["flags"].append("ORDER_CALC_PROFIT_UNAVAILABLE")
                    elif -float(pnl) > float(HARD_CAP_USD):
                        row["flags"].append(f"MIN_LOT_RISK_${-float(pnl):.2f}_OVER_CAP")
                    if (ask - bid) / stop_dist > 0.14:
                        row["flags"].append(f"SPREAD_SL_RATIO_{(ask - bid) / stop_dist * 100:.0f}%_OVER_14%")
            rows.append(row)
            print(f"{sym:9} {row.get('msym', '?'):11} dg={row.get('digits')} tick={row.get('tick_size')} cs={row.get('contract_size')} "
                  f"ratio={row.get('ratio')} sp={row.get('spread_bps')}bps minLot$={row.get('min_lot_risk_usd')} {'; '.join(row['flags']) or 'OK'}", flush=True)
        out = {"generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "login": int(account.login), "symbols": rows}
        (ROOT / args.out).write_text(json.dumps(out, indent=1), encoding="utf-8")
        print(f"wrote {args.out}: {sum(1 for r in rows if r['flags'])}/{len(rows)} symbols flagged")
        return 0
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())

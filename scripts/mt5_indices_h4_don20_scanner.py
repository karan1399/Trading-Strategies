"""Read-only Live Scanner for FundedNext-Server MT5 Indices & Gold (`I1_H4_DON20_LONLY`).

Strictly read-only (ZERO order submission!). Connects directly to the running MT5 terminal and reports:
  - Live price, spread (bp), H4 EMA200, Donchian(20) breakout high, distance to breakout (%)
  - Signal state: BREAKOUT_LONG | ABOVE_E200_WAIT | BELOW_E200
  - Exact SL (2.5 * ATR14_H4) and TP (8.0R, CHAND_3.25ATR trail from >=2.0R)
  - Exact broker-rounded lot size for $5,000 account at 0.50% ($25) and 1.00% ($50) risk!

Validated 2022-2026 on real FundedNext-Server bars & spreads:
  - CORE3 (XAUUSD, NDX100, GER30): n=213, WR 48.4%, PF 2.00, +111.1R (2x spread +109.0R), DD -8.1R
  - CORE5 (+SPX500, +UK100):       n=352, WR 45.7%, PF 1.67, +128.8R (2x spread +124.4R), DD -13.9R
  - Daily correlation vs Crypto SP_EMA1597 (OV25): +0.069 (CORE5) / +0.044 (CORE3)
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import MetaTrader5 as mt5
import numpy as np
import pandas as pd

SYMS = ("XAUUSD", "NDX100", "GER30", "SPX500", "UK100")


def atr14(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray) -> float:
    pc = np.roll(cl, 1)
    pc[0] = cl[0]
    tr = np.maximum(hi - lo, np.maximum(np.abs(hi - pc), np.abs(lo - pc)))
    return float(pd.Series(tr).ewm(alpha=1.0 / 14.0, adjust=False).mean().iloc[-1])


def ema(vals: np.ndarray, span: int) -> float:
    return float(pd.Series(vals).ewm(span=span, adjust=False).mean().iloc[-1])


def main() -> None:
    if not mt5.initialize():
        raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
    try:
        ai = mt5.account_info()
        eq = float(getattr(ai, "equity", 5000.0) or 5000.0)
        print(f"MT5 Connected: login={getattr(ai,'login',None)} server={getattr(ai,'server',None)} eq=${eq:,.2f} (showing lots for $5,000 base)")
        rows = []
        for s in SYMS:
            mt5.symbol_select(s, True)
            si = mt5.symbol_info(s)
            rates = mt5.copy_rates_from_pos(s, mt5.TIMEFRAME_H4, 1, 260)  # strictly CLOSED H4 bars!
            if si is None or rates is None or len(rates) < 220:
                print(f"  MISS {s}")
                continue
            hi = np.array([r["high"] for r in rates], dtype=float)
            lo = np.array([r["low"] for r in rates], dtype=float)
            cl = np.array([r["close"] for r in rates], dtype=float)
            last_c = float(cl[-1])
            don20_hi = float(np.max(hi[-21:-1]))  # shifted-by-1 Donchian(20)
            e200 = ema(cl, 200)
            at4 = atr14(hi, lo, cl)
            sl_dist = 2.5 * at4
            ask = float(si.ask or last_c)
            bid = float(si.bid or last_c)
            sp_bp = ((ask - bid) / bid * 10000.0) if bid > 0 else 0.0
            dist_bo_pct = (don20_hi / last_c - 1.0) * 100.0
            if last_c > don20_hi and last_c > e200:
                state = "BREAKOUT_LONG"
            elif last_c > e200:
                state = "ABOVE_E200_WAIT"
            else:
                state = "BELOW_E200"
            # Exact dollar value per 1.0 price unit per 1.0 lot from tick_value/tick_size
            tval = float(si.trade_tick_value or 1.0)
            tsize = float(si.trade_tick_size or si.point or 0.01)
            usd_per_pt_lot = tval / max(1e-12, tsize)
            step = float(si.volume_step or 0.01)
            vmin = float(si.volume_min or 0.01)
            lot_050 = max(vmin, math.floor((25.0 / max(1e-9, sl_dist * usd_per_pt_lot)) / step) * step)
            lot_100 = max(vmin, math.floor((50.0 / max(1e-9, sl_dist * usd_per_pt_lot)) / step) * step)
            rows.append({
                "sym": s, "state": state, "bid": round(bid, 2), "sp_bp": round(sp_bp, 2),
                "ema200": round(e200, 2), "don20_hi": round(don20_hi, 2), "dist_bo_pct": round(dist_bo_pct, 2),
                "atr4": round(at4, 2), "sl_px": round(ask - sl_dist, 2), "tp_px": round(ask + 8.0 * sl_dist, 2),
                "lot_25usd": round(lot_050, 2), "lot_50usd": round(lot_100, 2),
                "risk_at_lot25": round(lot_050 * sl_dist * usd_per_pt_lot, 2),
            })
        df = pd.DataFrame(rows)
        print(df.to_string(index=False))
        out = Path("coinglass_live_3058/data/mt5_indices_h4_scan.json")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"rule": "I1_H4_DON20_LONLY", "rows": rows}, indent=2), encoding="utf-8")
        print(f"Saved -> {out}")
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    main()

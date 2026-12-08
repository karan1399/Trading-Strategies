#!/usr/bin/env python3
"""
Export live MetaTrader 5 running positions, pending orders, live spreads, and
tradeable symbol specifications into desk/MT5_LIVE_BOOK.md for Arena.ai review.

Never writes account login ID, server name, or credentials.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import MetaTrader5 as mt5

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "desk" / "MT5_LIVE_BOOK.md"

ORDER_TYPE_LABELS = {
    mt5.ORDER_TYPE_BUY: "BUY",
    mt5.ORDER_TYPE_SELL: "SELL",
    mt5.ORDER_TYPE_BUY_LIMIT: "BUY_LIMIT",
    mt5.ORDER_TYPE_SELL_LIMIT: "SELL_LIMIT",
    mt5.ORDER_TYPE_BUY_STOP: "BUY_STOP",
    mt5.ORDER_TYPE_SELL_STOP: "SELL_STOP",
    mt5.ORDER_TYPE_BUY_STOP_LIMIT: "BUY_STOP_LIMIT",
    mt5.ORDER_TYPE_SELL_STOP_LIMIT: "SELL_STOP_LIMIT",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _ts_utc(epoch: int | float) -> str:
    if not epoch:
        return "-"
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _calc_pnl(is_buy: bool, symbol: str, volume: float, price_a: float, price_b: float) -> float | None:
    if price_a <= 0 or price_b <= 0 or volume <= 0:
        return None
    ot = mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL
    val = mt5.order_calc_profit(ot, symbol, volume, price_a, price_b)
    return float(val) if val is not None else None


def _is_buy_type(order_type: int) -> bool:
    return order_type in {
        mt5.ORDER_TYPE_BUY,
        mt5.ORDER_TYPE_BUY_LIMIT,
        mt5.ORDER_TYPE_BUY_STOP,
        mt5.ORDER_TYPE_BUY_STOP_LIMIT,
    }


def _fmt_px(val: float, digits: int) -> str:
    if val <= 0:
        return "-"
    return f"{val:.{max(0, min(digits, 8))}f}"


def _fmt_money(val: float | None) -> str:
    if val is None:
        return "NONE"
    return f"${val:,.2f}"


def collect_mt5_snapshot() -> tuple[str, tuple[Any, ...]]:
    """Collect live MT5 book + symbol spread snapshot and return (markdown, book_signature)."""
    if not mt5.initialize():
        err = mt5.last_error()
        raise RuntimeError(f"MT5 initialize failed: {err}")

    try:
        info = mt5.account_info()
        if info is None:
            raise RuntimeError(f"MT5 account_info returned None: {mt5.last_error()}")

        positions = list(mt5.positions_get() or [])
        orders = list(mt5.orders_get() or [])
        all_symbols = list(mt5.symbols_get() or [])

        sym_map = {s.name: s for s in all_symbols}
        visible_syms = sorted((s for s in all_symbols if s.visible), key=lambda s: s.name)

        now_str = _utc_now()
        equity = float(info.equity)
        balance = float(info.balance)
        margin = float(info.margin)
        free_margin = float(info.margin_free)
        margin_level = float(info.margin_level)
        floating_pnl = float(info.profit)
        cap_1pct = equity * 0.01

        pos_rows: list[str] = []
        pos_sig: list[tuple[Any, ...]] = []
        total_open_sl_risk = 0.0
        unprotected_positions = 0

        for p in sorted(positions, key=lambda x: (x.symbol, x.ticket)):
            s = sym_map.get(p.symbol)
            digits = int(s.digits) if s else 5
            spread_pts = int(s.spread) if s else 0
            mid = ((s.bid + s.ask) / 2.0) if (s and s.bid > 0 and s.ask > 0) else float(p.price_current)
            spread_pct = ((s.ask - s.bid) / mid * 100.0) if (s and mid > 0) else 0.0

            is_buy = p.type == mt5.POSITION_TYPE_BUY
            side = "BUY" if is_buy else "SELL"
            sl_pnl = _calc_pnl(is_buy, p.symbol, p.volume, p.price_open, p.sl) if p.sl > 0 else None
            tp_pnl = _calc_pnl(is_buy, p.symbol, p.volume, p.price_open, p.tp) if p.tp > 0 else None

            if sl_pnl is None:
                unprotected_positions += 1
                sl_risk_str = "NO_SL"
                cur_r_str = "-"
            else:
                sl_risk = max(0.0, -sl_pnl)
                total_open_sl_risk += sl_risk
                sl_risk_str = f"${sl_risk:,.2f}" if sl_pnl < 0 else f"+${sl_pnl:,.2f} (BE+)"
                cur_r_str = f"{(p.profit / sl_risk):+.2f}R" if sl_risk > 0 else "BE+"

            pos_sig.append((p.ticket, p.symbol, p.type, round(p.volume, 4), round(p.sl, digits), round(p.tp, digits)))
            pos_rows.append(
                f"| {p.ticket} | {p.symbol} | {side} | {p.volume:.2f} | "
                f"{_fmt_px(p.price_open, digits)} | {_fmt_px(p.price_current, digits)} | "
                f"{spread_pts} ({spread_pct:.3f}%) | {_fmt_px(p.sl, digits)} | {_fmt_px(p.tp, digits)} | "
                f"{sl_risk_str} | {_fmt_money(tp_pnl)} | {cur_r_str} | ${p.swap:,.2f} | "
                f"${p.profit:+,.2f} | {_ts_utc(p.time)} | {p.comment or '-'} |"
            )

        ord_rows: list[str] = []
        ord_sig: list[tuple[Any, ...]] = []
        total_pending_sl_risk = 0.0

        for o in sorted(orders, key=lambda x: (x.symbol, x.ticket)):
            s = sym_map.get(o.symbol)
            digits = int(s.digits) if s else 5
            point = float(s.point) if (s and s.point > 0) else 10 ** (-digits)
            spread_pts = int(s.spread) if s else 0
            bid = float(s.bid) if s else 0.0
            ask = float(s.ask) if s else 0.0
            mid = ((bid + ask) / 2.0) if (bid > 0 and ask > 0) else float(o.price_open)
            spread_pct = ((ask - bid) / mid * 100.0) if (s and mid > 0) else 0.0

            is_buy = _is_buy_type(o.type)
            ref_px = ask if is_buy else bid
            dist_pts = abs(o.price_open - ref_px) / point if (ref_px > 0 and point > 0) else 0.0
            dist_pct = abs(o.price_open - ref_px) / ref_px * 100.0 if ref_px > 0 else 0.0

            sl_pnl = _calc_pnl(is_buy, o.symbol, o.volume_current, o.price_open, o.sl) if o.sl > 0 else None
            tp_pnl = _calc_pnl(is_buy, o.symbol, o.volume_current, o.price_open, o.tp) if o.tp > 0 else None
            if sl_pnl is not None and sl_pnl < 0:
                sl_risk = -sl_pnl
                total_pending_sl_risk += sl_risk
                sl_risk_str = f"${sl_risk:,.2f}"
                rr_str = f"{(tp_pnl / sl_risk):.2f}R" if (tp_pnl and tp_pnl > 0) else "-"
            else:
                sl_risk_str = "NO_SL" if o.sl <= 0 else _fmt_money(sl_pnl)
                rr_str = "-"

            ord_sig.append((o.ticket, o.symbol, o.type, round(o.volume_current, 4), round(o.price_open, digits), round(o.sl, digits), round(o.tp, digits)))
            ord_rows.append(
                f"| {o.ticket} | {o.symbol} | {ORDER_TYPE_LABELS.get(o.type, str(o.type))} | "
                f"{o.volume_current:.2f} | {_fmt_px(o.price_open, digits)} | "
                f"{_fmt_px(ref_px, digits)} | {dist_pts:.0f} ({dist_pct:.2f}%) | "
                f"{spread_pts} ({spread_pct:.3f}%) | {_fmt_px(o.sl, digits)} | {_fmt_px(o.tp, digits)} | "
                f"{sl_risk_str} | {_fmt_money(tp_pnl)} | {rr_str} | {_ts_utc(o.time_setup)} | {o.comment or '-'} |"
            )

        sym_rows: list[str] = []
        for s in visible_syms:
            mid = (s.bid + s.ask) / 2.0 if (s.bid > 0 and s.ask > 0) else 0.0
            spread_pct = ((s.ask - s.bid) / mid * 100.0) if mid > 0 else 0.0
            cat = s.path.split("\\")[0] if s.path else "-"
            sym_rows.append(
                f"| {s.name} | {cat} | {_fmt_px(s.bid, s.digits)} | {_fmt_px(s.ask, s.digits)} | "
                f"{s.spread} | {spread_pct:.3f}% | {s.digits} | {s.volume_min:.2f} | "
                f"{s.volume_step:.2f} | {s.volume_max:.2f} | {s.trade_contract_size:g} | {s.trade_stops_level} |"
            )

        total_book_sl_risk = total_open_sl_risk + total_pending_sl_risk
        headroom = cap_1pct - total_book_sl_risk

        lines = [
            "# MT5 Live Book, Pending Orders & Asset Spread Snapshot",
            "",
            f"- **Updated**: `{now_str}`",
            f"- **Scope**: Live MT5 running positions, pending limit/stop orders, and all `{len(visible_syms)}` visible broker symbols (out of `{len(all_symbols)}` total). Credentials/login omitted.",
            "",
            "## 1. Account & Risk Summary",
            "",
            "| Metric | Value |",
            "|---|---|",
            f"| Balance | `${balance:,.2f}` |",
            f"| Equity | `${equity:,.2f}` |",
            f"| Floating PnL | `${floating_pnl:+,.2f}` |",
            f"| Margin Used | `${margin:,.2f}` |",
            f"| Free Margin | `${free_margin:,.2f}` |",
            f"| Margin Level | `{margin_level:,.1f}%` |",
            f"| Open Positions | `{len(positions)}` (`{unprotected_positions}` without SL) |",
            f"| Pending Orders | `{len(orders)}` |",
            f"| Open SL Risk (at SL) | `${total_open_sl_risk:,.2f}` |",
            f"| Pending SL Risk (at SL) | `${total_pending_sl_risk:,.2f}` |",
            f"| Combined Book SL Risk | `${total_book_sl_risk:,.2f}` |",
            f"| 1.0% Equity Cap | `${cap_1pct:,.2f}` |",
            f"| Risk Headroom vs 1.0% Cap | `${headroom:+,.2f}` |",
            "",
            f"## 2. Running Open Trades ({len(positions)})",
            "",
        ]

        if pos_rows:
            lines.extend([
                "| Ticket | Symbol | Side | Lots | Entry | Current | Spread pts (%) | SL | TP | SL Risk | TP Target | Current R | Swap | Floating PnL | Open Time (UTC) | Comment |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
                *pos_rows,
            ])
        else:
            lines.append("_No open positions._")

        lines.extend([
            "",
            f"## 3. Pending Limit & Stop Orders ({len(orders)})",
            "",
        ])

        if ord_rows:
            lines.extend([
                "| Ticket | Symbol | Type | Lots | Order Price | Ref Bid/Ask | Dist pts (%) | Spread pts (%) | SL | TP | SL Risk | TP Target | R:R | Setup Time (UTC) | Comment |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|",
                *ord_rows,
            ])
        else:
            lines.append("_No pending limit/stop orders._")

        lines.extend([
            "",
            f"## 4. Visible MT5 Assets & Live Spreads ({len(visible_syms)} symbols)",
            "",
            "| Symbol | Category | Bid | Ask | Spread pts | Spread % | Digits | Min Lot | Step | Max Lot | Contract Size | Stops Level pts |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|",
            *sym_rows,
            "",
        ])

        return "\n".join(lines), (tuple(pos_sig), tuple(ord_sig))
    finally:
        mt5.shutdown()


def write_mt5_snapshot(out_path: Path = DEFAULT_OUT) -> tuple[Path, tuple[Any, ...]]:
    content, sig = collect_mt5_snapshot()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    return out_path, sig


def main() -> int:
    parser = argparse.ArgumentParser(description="Export live MT5 book & spreads to desk/MT5_LIVE_BOOK.md")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="Output markdown path")
    args = parser.parse_args()
    path, sig = write_mt5_snapshot(args.out)
    print(f"[{_utc_now()}] wrote {path} | open={len(sig[0])} | pending={len(sig[1])}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Custom Level Trader — Interactive 1H Mean Reversion & Trend Continuation Server.

Runs on http://127.0.0.1:3056 by default.
Allows entering arbitrary price levels (e.g. "61600, 58753.5" or clicking on chart).
Evaluates 1-hour candles:
- If price hits the level and closes back inside -> Mean Reversion with SL behind the 1H candle and 1:2 RR.
- If price closes beyond / after the limit line -> Trend Continuation with SL behind the 1H candle and 1:2 RR.
"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import numpy as np
import pandas as pd

ROOT = Path(r"C:\Users\SIGMA\Documents\Trading-Strategies")
MT5_PARQUET_DIR = ROOT / "historical_data" / "mt5_parquet"
DIR_1H = MT5_PARQUET_DIR / "1H"
DIR_4H = MT5_PARQUET_DIR / "4H"


def list_symbols() -> list[str]:
    """Return available symbols with 1H parquet data."""
    if not DIR_1H.is_dir():
        return []
    syms = sorted([p.stem for p in DIR_1H.glob("*.parquet")])
    priority = [s for s in syms if any(k in s.upper() for k in ("BTCUSD", "XAUUSD", "ETHUSD", "SOLUSD", "EURUSD", "GBPUSD"))]
    rest = [s for s in syms if s not in priority]
    return priority + rest


def get_auto_levels(symbol: str) -> list[float]:
    """Detect prominent recent 4H CHOCH/Pivot levels for easy pre-filling."""
    p4 = DIR_4H / f"{symbol}.parquet"
    if not p4.is_file():
        return []
    try:
        df4 = pd.read_parquet(p4, columns=["high", "low", "close"]).tail(30)
        h4 = df4["high"].values
        l4 = df4["low"].values
        pivots: list[float] = []
        for i in range(2, len(df4) - 2):
            if h4[i] >= max(h4[i - 2], h4[i - 1], h4[i + 1], h4[i + 2]):
                pivots.append(round(float(h4[i]), 2))
            if l4[i] <= min(l4[i - 2], l4[i - 1], l4[i + 1], l4[i + 2]):
                pivots.append(round(float(l4[i]), 2))
        return list(dict.fromkeys(pivots[-4:]))
    except Exception:
        return []


def run_custom_levels(
    symbol: str,
    levels: list[float],
    rr: float = 2.0,
    enable_rej: bool = True,
    enable_brk: bool = True,
    one_shot: bool = True,
    time_window: str = "all",
    exit_mode: str = "fixed",
) -> dict[str, Any]:
    """Simulate 1H Mean Reversion and Trend Breakout around user-defined levels."""
    p1 = DIR_1H / f"{symbol}.parquet"
    if not p1.is_file():
        raise FileNotFoundError(f"Missing 1H parquet for {symbol}")

    df = pd.read_parquet(p1, columns=["timestamp", "open", "high", "low", "close"])
    df = df.dropna().drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)
    df["timestamp"] = df["timestamp"].astype(np.int64)

    # Apply Time Window filter
    if time_window in ("7d", "14d", "30d", "60d", "90d", "180d"):
        days = int(time_window.replace("d", ""))
        min_ts = int(df["timestamp"].max()) - days * 86400
        df = df[df["timestamp"] >= min_ts].reset_index(drop=True)

    if len(df) == 0:
        raise ValueError(f"No 1H candles in window {time_window} for {symbol}")

    start_dt = pd.to_datetime(df["timestamp"].iloc[0], unit="s").strftime("%Y-%m-%d %H:%M")
    end_dt = pd.to_datetime(df["timestamp"].iloc[-1], unit="s").strftime("%Y-%m-%d %H:%M")
    span_days = round((df["timestamp"].iloc[-1] - df["timestamp"].iloc[0]) / 86400.0, 1)

    ts = df["timestamp"].to_numpy(dtype=np.int64)
    hi = df["high"].to_numpy(dtype=float)
    lo = df["low"].to_numpy(dtype=float)
    cl = df["close"].to_numpy(dtype=float)

    trades: list[dict[str, Any]] = []
    open_t: dict[str, Any] | None = None
    used_events: set[tuple[int, float, str]] = set()

    clean_levels = sorted([lvl for lvl in levels if np.isfinite(lvl) and lvl > 0])

    for i in range(1, len(df)):
        # 1. Manage active trade
        if open_t is not None:
            side = open_t["side"]
            entry = open_t["entry"]
            orig_sl = open_t["orig_sl"]
            cur_sl = open_t["sl"]
            risk = open_t["risk"]
            peak_r = open_t["peak_r"]

            bar_r = ((hi[i] - entry) / risk) if side == "BUY" else ((entry - lo[i]) / risk)
            if bar_r > peak_r:
                peak_r = bar_r
                open_t["peak_r"] = peak_r

            # Adjust SL based on exit_mode
            if exit_mode == "be_1r":
                if peak_r >= 1.0 and cur_sl == orig_sl:
                    cur_sl = entry
                    open_t["sl"] = cur_sl
            elif exit_mode == "trail_after_2r":
                if peak_r >= 2.0:
                    trail_level = peak_r - 1.0
                    new_sl = (entry + trail_level * risk) if side == "BUY" else (entry - trail_level * risk)
                    if side == "BUY" and new_sl > cur_sl:
                        cur_sl = new_sl
                        open_t["sl"] = cur_sl
                    elif side == "SELL" and new_sl < cur_sl:
                        cur_sl = new_sl
                        open_t["sl"] = cur_sl
            elif exit_mode == "bar_trail":
                if peak_r >= 1.0:
                    prev_sl = lo[i - 1] if side == "BUY" else hi[i - 1]
                    if side == "BUY" and prev_sl > cur_sl:
                        cur_sl = prev_sl
                        open_t["sl"] = cur_sl
                    elif side == "SELL" and prev_sl < cur_sl:
                        cur_sl = prev_sl
                        open_t["sl"] = cur_sl

            hit_sl = (lo[i] <= cur_sl) if side == "BUY" else (hi[i] >= cur_sl)
            hit_tp = (hi[i] >= open_t["tp"]) if side == "BUY" else (lo[i] <= open_t["tp"])

            if hit_sl or hit_tp:
                open_t["exit_ts"] = int(ts[i])
                if hit_tp and not (exit_mode == "trail_after_2r" and peak_r >= 2.0):
                    open_t["exit_price"] = float(open_t["tp"])
                    open_t["outcome"] = "WIN"
                    open_t["pnl_r"] = float(rr)
                else:
                    open_t["exit_price"] = float(cur_sl)
                    pnl_r = ((cur_sl - entry) / risk) if side == "BUY" else ((entry - cur_sl) / risk)
                    open_t["outcome"] = "WIN" if pnl_r > 0.05 else ("LOSS" if pnl_r < -0.05 else "BE")
                    open_t["pnl_r"] = round(float(pnl_r), 2)
                trades.append(open_t)
                open_t = None
                continue

        prev_c = cl[i - 1]
        cur_c = cl[i]
        cur_h = hi[i]
        cur_l = lo[i]

        # 2. Check interaction with each custom level
        for lvl in clean_levels:
            cand: tuple[str, str, float, float, float] | None = None

            # Test Level from Below (Approached from below)
            if prev_c <= lvl and cur_h >= lvl:
                if enable_rej and cur_c <= lvl:
                    # Touched/hit level, but closed back below -> Mean Reversion Short
                    # SL placed behind 1H candle high
                    cand = ("SELL", "HIGH_REJ", lvl, cur_c, cur_h)
                elif enable_brk and cur_c > lvl:
                    # Closed after/above limit line -> Trend Breakout Long
                    # SL placed behind 1H candle low
                    cand = ("BUY", "HIGH_BRK", lvl, cur_c, cur_l)

            # Test Level from Above (Approached from above)
            elif prev_c >= lvl and cur_l <= lvl:
                if enable_rej and cur_c >= lvl:
                    # Touched/hit level, but closed back above -> Mean Reversion Long
                    # SL placed behind 1H candle low
                    cand = ("BUY", "LOW_REJ", lvl, cur_c, cur_l)
                elif enable_brk and cur_c < lvl:
                    # Closed after/below limit line -> Trend Breakdown Short
                    # SL placed behind 1H candle high
                    cand = ("SELL", "LOW_BRK", lvl, cur_c, cur_h)

            if cand is not None:
                side, trig, l_val, entry, sl = cand
                risk = (entry - sl) if side == "BUY" else (sl - entry)
                key = (i, l_val, trig) if not one_shot else (int(l_val * 100), trig)

                if risk > 0 and key not in used_events:
                    used_events.add(key)
                    tp = float(entry + rr * risk) if side == "BUY" else float(entry - rr * risk)
                    if exit_mode == "trail_after_2r":
                        tp = float(entry + 25.0 * risk) if side == "BUY" else float(entry - 25.0 * risk)
                    open_t = {
                        "side": side,
                        "trigger": trig,
                        "level": float(l_val),
                        "entry_ts": int(ts[i]),
                        "entry": float(entry),
                        "orig_sl": float(sl),
                        "sl": float(sl),
                        "tp": float(tp),
                        "risk": float(risk),
                        "peak_r": 0.0,
                        "exit_ts": None,
                        "exit_price": None,
                        "outcome": "OPEN",
                        "pnl_r": 0.0,
                    }
                    break  # Only 1 trade per bar

    if open_t is not None:
        open_t["exit_ts"] = int(ts[-1])
        trades.append(open_t)

    closed = [t for t in trades if t["outcome"] in ("WIN", "LOSS", "BE")]
    wins = sum(1 for t in closed if t["outcome"] == "WIN")
    losses = sum(1 for t in closed if t["outcome"] == "LOSS")
    total_r = sum(t["pnl_r"] for t in closed)
    gross_win = sum(t["pnl_r"] for t in closed if t["pnl_r"] > 0)
    gross_loss = abs(sum(t["pnl_r"] for t in closed if t["pnl_r"] < 0))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (999.0 if gross_win > 0 else 0.0)

    candles = [
        {"time": int(r.timestamp), "open": float(r.open), "high": float(r.high), "low": float(r.low), "close": float(r.close)}
        for r in df.itertuples(index=False)
    ]

    return {
        "symbol": symbol,
        "tf": "1H",
        "time_window": time_window,
        "date_range": {
            "start": start_dt,
            "end": end_dt,
            "days": span_days,
            "bars": len(df),
        },
        "levels": clean_levels,
        "candles": candles,
        "trades": trades,
        "stats": {
            "total_trades": len(closed),
            "open_trades": sum(1 for t in trades if t["outcome"] == "OPEN"),
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round((wins / len(closed)) * 100.0, 1) if closed else 0.0,
            "profit_factor": pf,
            "total_r": round(total_r, 2),
        },
    }


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>1H Custom Level Trader — Mean Reversion & Trend Continuation</title>
<script src="https://unpkg.com/lightweight-charts@4.1.1/dist/lightweight-charts.standalone.production.js"></script>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; }
  body { background: #0b0e14; color: #c9d1d9; display: flex; flex-direction: column; height: 100vh; overflow: hidden; }
  .bar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; padding: 10px 14px; background: #161b22; border-bottom: 1px solid #30363d; font-size: 13px; }
  .bar strong { color: #58a6ff; font-size: 14px; margin-right: 4px; }
  label { display: flex; align-items: center; gap: 6px; cursor: pointer; color: #8b949e; }
  select, input[type="text"], input[type="number"] {
    background: #0d1117; color: #c9d1d9; border: 1px solid #30363d; border-radius: 6px; padding: 5px 8px; font-size: 13px; outline: none;
  }
  select:focus, input:focus { border-color: #58a6ff; }
  button {
    background: #238636; color: #fff; border: 1px solid rgba(240,246,252,0.1); border-radius: 6px; padding: 6px 12px; font-size: 13px; font-weight: 600; cursor: pointer; transition: 0.15s;
  }
  button:hover { background: #2ea043; }
  button.secondary { background: #21262d; color: #c9d1d9; border-color: #30363d; }
  button.secondary:hover { background: #30363d; }
  .stats { display: flex; flex-wrap: wrap; gap: 16px; padding: 8px 14px; background: #0d1117; border-bottom: 1px solid #21262d; font-size: 12px; }
  .stat b { color: #58a6ff; }
  .stat.pos b { color: #3fb950; }
  .stat.neg b { color: #f85149; }
  #chart { width: 100%; height: 60vh; min-height: 420px; }
  .blotter { padding: 10px 14px; max-height: 30vh; overflow: auto; background: #0b0e14; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid #21262d; }
  th { color: #8b949e; position: sticky; top: 0; background: #161b22; }
  tr.trade-row { cursor: pointer; }
  tr.trade-row:hover { background: #161b22; }
  .tag-sell { color: #f85149; font-weight: 700; }
  .tag-buy { color: #3fb950; font-weight: 700; }
  .win { color: #3fb950; font-weight: 600; }
  .loss { color: #f85149; font-weight: 600; }
  .level-badge { display: inline-block; padding: 2px 6px; border-radius: 4px; background: #1f2937; color: #f3f4f6; margin-right: 4px; font-size: 11px; }
</style>
</head>
<body>
  <div class="bar">
    <strong>1H Custom Level Trader</strong>
    <label>Symbol <select id="sym"></select></label>
    <label>Levels: 
      <input id="levelsInput" type="text" placeholder="e.g. 61600, 58753.5" value="61600, 58753.5" style="width: 220px;" title="Comma-separated price levels" />
    </label>
    <button onclick="loadChart()">Apply Levels</button>
    <button class="secondary" onclick="autoFill4hLevels()">Auto-Fill 4H Pivots</button>
    <label>RR <input id="rr" type="number" value="2.0" step="0.25" min="0.5" style="width:64px" /></label>
    <label>Exit Mode 
      <select id="exitMode" onchange="loadChart()">
        <option value="fixed" selected>Fixed RR Target</option>
        <option value="trail_after_2r">Trail After 2.0R (Open Runner)</option>
        <option value="be_1r">Breakeven @ 1.0R</option>
        <option value="bar_trail">1H Bar-by-Bar Trail</option>
      </select>
    </label>
    <label>Window 
      <select id="timeWindow" onchange="loadChart()">
        <option value="all" selected>All History (~7-10 Mo)</option>
        <option value="7d">Last 7 Days</option>
        <option value="14d">Last 14 Days</option>
        <option value="30d">Last 30 Days</option>
        <option value="60d">Last 60 Days</option>
        <option value="90d">Last 90 Days</option>
        <option value="180d">Last 180 Days</option>
      </select>
    </label>
    <label><input id="enRej" type="checkbox" checked /> Mean Rev (Close Back)</label>
    <label><input id="enBrk" type="checkbox" checked /> Trend (Close After)</label>
    <label><input id="oneShot" type="checkbox" /> 1x / Level</label>
    <span style="font-size:11px;color:#8b949e;margin-left:auto;">Click chart to add level &middot; Gold lines: Custom Levels</span>
  </div>

  <div class="stats" id="stats">Loading 1H parquet data...</div>
  <div id="chart"></div>

  <div class="blotter">
    <table>
      <thead>
        <tr><th>#</th><th>Side</th><th>Trigger</th><th>Level</th><th>Entry Time (UTC)</th><th>Entry</th><th>SL</th><th>TP</th><th>Exit Time (UTC)</th><th>Outcome</th><th>R</th></tr>
      </thead>
      <tbody id="tbody"></tbody>
    </table>
  </div>

<script>
let currentData = null;
let priceLines = [];

const chartEl = document.getElementById('chart');
const chart = LightweightCharts.createChart(chartEl, {
  layout: { background: { color: '#0b0e14' }, textColor: '#c9d1d9' },
  grid: { vertLines: { color: '#161b22' }, horzLines: { color: '#161b22' } },
  crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
  rightPriceScale: { borderColor: '#30363d' },
  timeScale: { borderColor: '#30363d', timeVisible: true, secondsVisible: false },
});

const candleSeries = chart.addCandlestickSeries({
  upColor: '#26a69a', downColor: '#ef5350', borderVisible: false,
  wickUpColor: '#26a69a', wickDownColor: '#ef5350',
});

// Click chart to add level
chart.subscribeClick((param) => {
  if (!param || !param.point) return;
  const price = candleSeries.coordinateToPrice(param.point.y);
  if (price && price > 0) {
    const rounded = Math.round(price * 100) / 100;
    const inp = document.getElementById('levelsInput');
    const existing = inp.value.trim();
    inp.value = existing ? existing + ', ' + rounded : String(rounded);
    loadChart();
  }
});

async function init() {
  try {
    const res = await fetch('/api/symbols');
    const syms = await res.json();
    const sel = document.getElementById('sym');
    sel.innerHTML = syms.map(s => `<option value="${s}">${s}</option>`).join('');
    sel.addEventListener('change', () => {
      autoFill4hLevels(true);
    });
    loadChart();
  } catch (err) {
    console.error(err);
  }
}

async function autoFill4hLevels(silent = false) {
  const sym = document.getElementById('sym').value;
  try {
    const res = await fetch(`/api/autolevels?symbol=${encodeURIComponent(sym)}`);
    const lvls = await res.json();
    if (lvls && lvls.length) {
      document.getElementById('levelsInput').value = lvls.join(', ');
      loadChart();
    } else if (!silent) {
      alert('No 4H auto pivots found for ' + sym);
    }
  } catch (e) {
    console.error(e);
  }
}

async function loadChart() {
  const sym = document.getElementById('sym').value || 'BTCUSD.pi';
  const levels = document.getElementById('levelsInput').value;
  const win = document.getElementById('timeWindow').value;
  const exitMode = document.getElementById('exitMode').value;
  const rr = document.getElementById('rr').value;
  const rej = document.getElementById('enRej').checked ? '1' : '0';
  const brk = document.getElementById('enBrk').checked ? '1' : '0';
  const oneshot = document.getElementById('oneShot').checked ? '1' : '0';

  const qs = new URLSearchParams({
    symbol: sym,
    levels: levels,
    window: win,
    exit: exitMode,
    rr: rr,
    rej: rej,
    brk: brk,
    oneshot: oneshot,
  });

  document.getElementById('stats').innerHTML = '<span style="color:#8b949e">Calculating 1H trades...</span>';

  try {
    const res = await fetch(`/api/chart?${qs.toString()}`);
    const data = await res.json();
    if (data.error) {
      document.getElementById('stats').innerHTML = `<span style="color:#f85149">Error: ${data.error}</span>`;
      return;
    }
    currentData = data;
    render(data);
  } catch (err) {
    document.getElementById('stats').innerHTML = `<span style="color:#f85149">Fetch error: ${err.message}</span>`;
  }
}

function render(data) {
  candleSeries.setData(data.candles);

  // Clear previous horizontal lines
  for (const pl of priceLines) {
    try { candleSeries.removePriceLine(pl); } catch (_) {}
  }
  priceLines = [];

  // Plot custom user levels as distinct gold/cyan horizontal price lines
  const colors = ['#f59e0b', '#06b6d4', '#ec4899', '#8b5cf6', '#10b981'];
  (data.levels || []).forEach((lvl, idx) => {
    const col = colors[idx % colors.length];
    const pl = candleSeries.createPriceLine({
      price: lvl,
      color: col,
      lineWidth: 2,
      lineStyle: LightweightCharts.LineStyle.Dashed,
      axisLabelVisible: true,
      title: `Lvl: ${lvl}`,
    });
    priceLines.push(pl);
  });

  // Plot Trade Markers
  const markers = [];
  data.trades.forEach((t, i) => {
    const isBuy = t.side === 'BUY';
    const isRej = t.trigger.includes('REJ');
    markers.push({
      time: t.entry_ts,
      position: isBuy ? 'belowBar' : 'aboveBar',
      color: isBuy ? '#26a69a' : '#ef5350',
      shape: isRej ? (isBuy ? 'arrowUp' : 'arrowDown') : (isBuy ? 'triangleUp' : 'triangleDown'),
      text: `${t.side} (${isRej ? 'Rej' : 'Brk'}) @ ${t.entry}`,
    });
  });
  markers.sort((a, b) => a.time - b.time);
  candleSeries.setMarkers(markers);

  // Update Stats KPI Header
  const st = data.stats;
  const dr = data.date_range || {};
  const pos = st.total_r >= 0;
  document.getElementById('stats').innerHTML = `
    <span class="stat">Symbol: <b>${data.symbol} (1H)</b></span>
    <span class="stat">Date Range: <b style="color:#f3f4f6">${dr.start || '-'} &rarr; ${dr.end || '-'} (${dr.days || 0}d, ${dr.bars || 0} bars)</b></span>
    <span class="stat">Active Levels: <b>${(data.levels || []).map(l => `<span class="level-badge">${l}</span>`).join(' ') || 'None'}</b></span>
    <span class="stat">Total Trades: <b>${st.total_trades}</b> (Open: ${st.open_trades})</span>
    <span class="stat">Wins / Losses: <b style="color:#3fb950">${st.wins}W</b> / <b style="color:#f85149">${st.losses}L</b></span>
    <span class="stat">Win Rate: <b>${st.win_rate_pct}%</b></span>
    <span class="stat">Profit Factor: <b>${st.profit_factor}</b></span>
    <span class="stat ${pos ? 'pos' : 'neg'}">Net Return: <b>${pos ? '+' : ''}${st.total_r}R</b></span>
  `;

  // Render Blotter Table
  const fmt = (ts) => ts ? new Date(ts * 1000).toISOString().replace('T', ' ').slice(0, 16) : '-';
  const tbody = document.getElementById('tbody');
  tbody.innerHTML = data.trades.map((t, idx) => `
    <tr class="trade-row" onclick="chart.timeScale().setVisibleRange({from: ${t.entry_ts - 86400 * 2}, to: ${t.exit_ts ? t.exit_ts + 86400 * 2 : t.entry_ts + 86400 * 2}})">
      <td>${idx + 1}</td>
      <td class="${t.side === 'BUY' ? 'tag-buy' : 'tag-sell'}">${t.side}</td>
      <td><b>${t.trigger}</b></td>
      <td><span class="level-badge">${t.level}</span></td>
      <td>${fmt(t.entry_ts)}</td>
      <td><b>${t.entry}</b></td>
      <td style="color:#f85149">${t.sl}</td>
      <td style="color:#3fb950">${t.tp}</td>
      <td>${fmt(t.exit_ts)}</td>
      <td class="${t.outcome === 'WIN' ? 'win' : 'loss'}">${t.outcome}</td>
      <td class="${t.pnl_r >= 0 ? 'win' : 'loss'}">${t.pnl_r >= 0 ? '+' : ''}${t.pnl_r}R</td>
    </tr>
  `).join('');

  chart.timeScale().fitContent();
}

window.addEventListener('resize', () => chart.applyOptions({ width: chartEl.clientWidth }));
init();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/symbols":
            body = json.dumps(list_symbols()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/autolevels":
            qs = parse_qs(parsed.query)
            sym = qs.get("symbol", ["BTCUSD.pi"])[0]
            lvls = get_auto_levels(sym)
            body = json.dumps(lvls).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/chart":
            qs = parse_qs(parsed.query)
            syms = list_symbols()
            sym = qs.get("symbol", [syms[0] if syms else ""])[0]
            levels_raw = qs.get("levels", [""])[0]

            # Parse comma or space separated levels
            levels: list[float] = []
            for token in levels_raw.replace(",", " ").split():
                try:
                    v = float(token.strip())
                    if v > 0:
                        levels.append(v)
                except ValueError:
                    pass

            rr = float(qs.get("rr", ["2.0"])[0])
            en_rej = qs.get("rej", ["1"])[0] == "1"
            en_brk = qs.get("brk", ["1"])[0] == "1"
            one_shot = qs.get("oneshot", ["0"])[0] == "1"
            time_window = qs.get("window", ["all"])[0]
            exit_mode = qs.get("exit", ["fixed"])[0]

            try:
                payload = run_custom_levels(
                    sym,
                    levels=levels,
                    rr=rr,
                    enable_rej=en_rej,
                    enable_brk=en_brk,
                    one_shot=one_shot,
                    time_window=time_window,
                    exit_mode=exit_mode,
                )
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                body = json.dumps({"error": str(exc)}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            return

        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        return


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=3056)
    args = parser.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"[CustomLevelTrader] Listening on http://127.0.0.1:{args.port} (mt5_parquet={MT5_PARQUET_DIR})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()

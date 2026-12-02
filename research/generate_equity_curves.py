"""
Equity Curve Generator — 11 Strategy Backtest Suite
Reads research/backtest_results.json, renders comparison grid PNG
"""
import json, sys
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.gridspec as gridspec
from pathlib import Path

ARTIFACT_DIR = Path(__file__).resolve().parent

with open('research/backtest_results.json') as f:
    results = json.load(f)

# ── Color coding by verdict ──────────────────────────────────────────────────
VERDICT_COLOR = {
    'RESEARCH-READY':    '#00ff88',
    'PROMISING':         '#44aaff',
    'EXPLORATORY':       '#ffdd44',
    'INSUFFICIENT_DATA': '#aaaaaa',
    'REJECT':            '#ff4444',
}

# ── Filter to strategies with actual trades ──────────────────────────────────
active = {k: v for k, v in results.items() if v['n'] > 0 and 'eq' in v}
# Sort by PF descending
sorted_keys = sorted(active.keys(),
                     key=lambda k: active[k]['pf'] if active[k]['pf'] < 1e6 else 999,
                     reverse=True)

# ── Grid layout ──────────────────────────────────────────────────────────────
n_plots = len(sorted_keys)
ncols = 4
nrows = (n_plots + ncols - 1) // ncols

fig = plt.figure(figsize=(22, 5 * nrows), facecolor='#0d1117')
gs = gridspec.GridSpec(nrows, ncols, figure=fig, hspace=0.55, wspace=0.3)

EQUITY_START = 4667.91

for idx, key in enumerate(sorted_keys):
    r = active[key]
    eq = np.array(r['eq'])
    
    ax = fig.add_subplot(gs[idx // ncols, idx % ncols])
    ax.set_facecolor('#161b22')
    
    color = VERDICT_COLOR.get(r['verdict'], '#888888')
    
    # Equity curve
    xs = np.arange(len(eq))
    ax.plot(xs, eq, color=color, linewidth=1.8, zorder=3)
    ax.fill_between(xs, EQUITY_START, eq, where=(eq >= EQUITY_START),
                    alpha=0.15, color='#00ff88', zorder=2)
    ax.fill_between(xs, EQUITY_START, eq, where=(eq < EQUITY_START),
                    alpha=0.15, color='#ff4444', zorder=2)
    ax.axhline(EQUITY_START, color='#555', linewidth=0.8, linestyle='--', zorder=1)
    
    # Labels
    pf_str = f"{r['pf']:.2f}" if r['pf'] < 1e6 else "∞"
    title = r['name'].replace('#', '').strip()
    ax.set_title(f"{title}\nWR={r['wr']:.0%} | PF={pf_str} | n={r['n']}",
                 color='#e6edf3', fontsize=8.5, pad=6)
    
    # Verdict badge
    ax.text(0.98, 0.04, r['verdict'], transform=ax.transAxes,
            fontsize=7, color=color, ha='right', va='bottom',
            bbox=dict(boxstyle='round,pad=0.3', facecolor='#0d1117', alpha=0.7))
    
    # Ticks
    ax.tick_params(colors='#8b949e', labelsize=7)
    ax.spines[['top', 'right', 'left', 'bottom']].set_color('#30363d')
    
    # Final PnL annotation
    pnl = r['final_pnl']
    pnl_color = '#00ff88' if pnl >= 0 else '#ff4444'
    ax.text(0.02, 0.96, f"PnL ${pnl:+.0f}", transform=ax.transAxes,
            fontsize=8, color=pnl_color, va='top', fontweight='bold')
    
    ax.set_xlabel('Trade #', color='#8b949e', fontsize=7)
    ax.set_ylabel('Equity $', color='#8b949e', fontsize=7)

# Hide empty subplots
for idx in range(n_plots, nrows * ncols):
    fig.add_subplot(gs[idx // ncols, idx % ncols]).set_visible(False)

# ── Super title ──────────────────────────────────────────────────────────────
fig.suptitle('11-Strategy Backtest League — EURUSD / US Equities (MT5 Live Data)\n'
             'Account #11808165 | Equity $4,667.91 | Risk $25/trade (0.5–1%)',
             color='#e6edf3', fontsize=13, y=1.01, fontweight='bold')

# ── Legend ───────────────────────────────────────────────────────────────────
legend_items = [plt.Line2D([0], [0], color=c, linewidth=3, label=v)
                for v, c in VERDICT_COLOR.items()]
fig.legend(handles=legend_items, loc='lower center', ncol=5,
           facecolor='#161b22', edgecolor='#30363d',
           labelcolor='#e6edf3', fontsize=8.5,
           bbox_to_anchor=(0.5, -0.04))

out_path = Path(ARTIFACT_DIR) / 'strategy_league_equity_curves.png'
plt.savefig(out_path, dpi=140, bbox_inches='tight', facecolor=fig.get_facecolor())
plt.close()
print(f"[SAVED] {out_path}", flush=True)

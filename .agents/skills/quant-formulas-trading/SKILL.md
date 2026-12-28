---
name: quant-formulas-trading
description: Use the tested quantdesk library (49 quant trading formulas) whenever the user asks to size a position, price an option or get greeks/implied vol, measure risk (Sharpe, Sortino, drawdown, VaR, CVaR, deflated Sharpe), forecast volatility (GARCH, Parkinson), quote like a market maker (Avellaneda-Stoikov), plan execution of a large order (Almgren-Chriss, square-root impact), analyse a pair or spread (hedge ratio, z-score, half-life, Hurst, Kalman), compute momentum, or build portfolio weights (min variance, max Sharpe, risk parity, Black-Litterman).
---

# Quant trading formulas

Use the `quantdesk` Python package instead of re-deriving formulas. Every function has a test against a textbook value or a simulation.

## Setup (do this once per environment)

1. Try `python -c "import quantdesk"`.
2. If that fails, install it. Pick the first option that works:
   - the plugin root (two folders above this skill's base directory): `pip install -e <plugin_root>`;
   - from GitHub: `pip install "git+https://github.com/DipperPol/quant-formulas-trading"`.
3. For market data, use `yfinance` (install it if missing) unless the user gives their own data.

## Which function for which question

| User asks | Call |
|---|---|
| "how much should I bet / leverage" | `sizing.kelly_binary`, `sizing.kelly_continuous`, `sizing.fractional_kelly`, `sizing.vol_target_weight` |
| "price this option", greeks, IV | `options.bs_price`, `options.bs_greeks`, `options.implied_vol`, `options.binomial_crr` (American) |
| "is this strategy good" | `risk.sharpe`, `risk.sortino`, `risk.max_drawdown`, `risk.calmar` |
| "how much can I lose" | `risk.var_historical`, `risk.var_parametric`, `risk.cvar` |
| "is my backtest real or luck" | `risk.probabilistic_sharpe`, `risk.deflated_sharpe` (needs number of trials) |
| volatility now / forecast | `volatility.parkinson_vol`, `volatility.garman_klass_vol`, `volatility.garch11_filter`, `volatility.garch11_forecast`, `risk.ewma_vol` |
| bid/ask quotes, inventory | `market_making.as_quotes`, `as_reservation_price`, `as_optimal_spread`, `microprice` |
| spread / impact from trades | `market_making.roll_spread`, `market_making.kyle_lambda`, `execution.sqrt_impact` |
| "how do I sell a big position" | `execution.almgren_chriss_trajectory`, `execution.implementation_shortfall_bps` |
| pairs trading | `stat_arb.hedge_ratio_ols`, `stat_arb.kalman_hedge_ratio`, `stat_arb.zscore`, `stat_arb.ou_half_life`, `stat_arb.hurst_exponent` |
| trend / momentum | `stat_arb.tsmom_signal` |
| portfolio weights | `portfolio.min_variance`, `portfolio.max_sharpe`, `portfolio.risk_parity`, `portfolio.black_litterman`, `portfolio.risk_contributions` |

Read the function's docstring before you call it: units matter. Most functions take per-period returns and annualise with `periods=252`.

## How to answer

1. Write a short script that imports from `quantdesk`, then run it. Show the numbers.
2. Name the formula and its author in one line, e.g. "Avellaneda-Stoikov (2008) reservation price".
3. Explain each number in plain words: what it means for the trade.
4. Always end with what the model ignores, such as fees, slippage, fat tails, regime changes and look-ahead bias. Say it in one or two lines.
5. Never promise returns. This is analysis, not investment advice.

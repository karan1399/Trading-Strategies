# `strategies/` — Unified Strategy Library (`s01` .. `s28` Modular Architecture)

Active profitable strategies live in sequentially numbered folders (`s01_` .. `s28_`), each containing `__init__.py` and `strategy.py` (or `overlay.py`) with strictly causal zero-lookahead signal/portfolio interfaces:

```text
strategies/
├── core/                           # Shared indicators, fp_features, registry, stack
├── tests/                          # Causality, dollar-neutrality & backward-compat tests
├── archive/unprofitable/           # Quarantined standalone prop losers (aliases preserved)
├── s01_williams_pullback/          # Williams %R Trend Pullback
├── s02_donchian_breakout/          # Donchian Channel Breakout
├── s03_ema233_imb_rejection/       # EMA233 + Footprint Imbalance Rejection
├── s04_vc_squeeze_breakout/        # TTM BB-in-KC Squeeze Breakout
├── s05_ema_zero_orderflow/         # EMA Touch + CVD + Zero-Print Pullback
├── s06_imbalance_stack/            # Multi-Level Footprint Imbalance Stack
├── s07_daily_pivot_breakout/       # D1 Turning-Point Pivot Breakout
├── s08_vol_target_overlay/         # Causal Inverse-Vol Dollar-Risk Overlay
├── s09_donchian_trend_cta/         # Institutional Donchian Trend CTA
├── s10_ema_pullback/               # Dual-EMA Pullback Trend Continuation
├── s11_of_initiative_breakout/     # OF Initiative Breakout (+ optional D1 EMA50/200 Gate)
├── s12_oi_2h_liq_break/            # 2H OI Liquidation Cluster Breakout
├── s13_oi_2h_reclaim_fade/         # 2H Failed Breakout Reclaim Fade
├── s14_oi_4h_sqz_mom/              # 4H OI Squeeze Momentum
├── s15_rsi2_mean_reversion/        # Connors RSI(2) Trend Mean Reversion
├── s16_zero_auction_reversal/      # Footprint Unfinished/Zero Auction Reversal
├── s17_kl_triple_rsi/              # Kaminsky-Lo Safe Triple-RSI Mean Reversion (1D)
├── s18_kl_flush_reclaim/           # Kaminsky-Lo Safe 4H OI Liquidation Flush Reclaim
├── s19_cs_carry_momentum/          # Market-Neutral CS Funding Carry + 14d-1d Mom + Delta (4H)
├── s20_crowded_funding_fade/       # Binance Crowded-Long Positive-Funding Bear Rally Fade (4H)
├── s21_smart_money_ls_breakout/    # Binance Smart-Money Top-Trader vs Global L/S Breakout (4H)
├── s22_funding_carry_squeeze/      # Neg-Funding Bull Squeeze / Pos-Funding Bear Break + CVD (4H)
├── s23_turtle_soup_stophunt/       # Turtle-Soup 20-Bar Failed-Breakout Stop-Hunt + FP Trap (4H)
├── s24_tdseq_cci_exhaustion/       # Freqtrade TD-Sequential 6 + CCI Exhaustion + FP Turn (4H)
├── s25_ema_hysteresis_cvd/         # EMA200 ±1.5% Hysteresis + ADX + CVD + Breadth Deadband (4H)
├── s26_dualthrust_orderflow_1d/    # Dual-Thrust 4D Secular Range Expansion + Orderflow (1D)
├── s27_vpin_toxicity_reclaim/      # López de Prado VPIN Toxicity Liquidity-Vacuum Reclaim (4H)
└── s28_cs_lowvol_quality/          # Market-Neutral CS Low-Vol Secular Quality + Carry (1D)
```

- All runtime configs live in [`engine/config.json`](../engine/config.json) and [`engine/config_m4_v3b.json`](../engine/config_m4_v3b.json) (no redundant per-strategy `config.json` files).
- Legacy imports (`strategies.sleeves.*`, `strategies.ig_s*`, and unnumbered `strategies.<name>`) resolve automatically via `strategies/__init__.py` and `strategies/core/registry.py`.
- Full 6-year walk-forward validation (`2021-01-01` → `2026-12-04`) across 27 Binance USDⓈ-M Perpetuals: [`research/validate_github_quant_strategies_binance.py`](../research/validate_github_quant_strategies_binance.py) & [`quant_audits/2026-12-06-github-quant-strategies-binance-6y.md`](../quant_audits/2026-12-06-github-quant-strategies-binance-6y.md).

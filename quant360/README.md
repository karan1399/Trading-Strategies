# Quant-360° Spot + Perpetual CVD Autonomous Engine (`quant360`)

Institutional 40-asset (`UNIVERSE_40`) Spot vs. Perpetual CVD divergence, Open Interest quadrant, and CoinGlass Legend sweep engine built with Arena.ai and integrated into the `Trading-Strategies` workspace.

## Package Layout

```text
quant360/
├── __init__.py
├── autobot.py                                      # v2.3.1 autonomous scan & execution bot (Delta India CLOB + MT5 proposals)
├── walk_forward_backtest.py                        # Cycle 27 40-asset x 122-day 15m sub-bar walk-forward & stress verifier
├── reports/
│   └── cycle27_quant360_backtest_forensics.json    # Saved Cycle 27 v2.1 audited backtest & stress forensics
└── tests/
    └── test_autobot_guards.py                      # Offline tests for contract_value reconciliation & guard math
```

## Core Strategy Engines

- `E1_BEAR_EXHAUSTION_SWEEP` — fading exhausted liquidation sweeps with Spot vs. Perp CVD divergence
- `E2_BEAR_LAGGARD_BREAKDOWN` — weak-laggard breakdown continuation when perp crowding expands without spot support
- `E3_BULL_LEADER_IGNITION` — spot-led breakout accumulation above structural value

## Launch Commands (PowerShell, repo root)

```powershell
# 1. Single live 40-asset scan + MT5 proposals export (no orders sent)
python -m quant360.autobot --scan --dry-run --export-master --data-dir .\data

# 2. 24/7 close-aligned (:00:05 UTC) daemon on Delta Exchange India (Rs 25-30 INR / $0.31 risk per slot)
python quant360/autobot.py --daemon-live --live-keys --exec-venue delta_india --clob-fixed-risk-usd 0.31 --align-1h-close --close-offset-sec 5.0 --mt5-rollover-window 23:30-00:30 --mt5-max-swap-r 0.20 --export-master --data-dir .\data

# 3. Walk-forward backtest stress audit
python quant360/walk_forward_backtest.py --data-dir .\data --download-if-missing
```

## v2.3.1 Bugfix & Open Review Items (For Arena.ai Review)

1. **Fixed in `v2.3.1` (`DeltaIndiaCLOBAdapter`):** `reconcile_account()` previously fell back to `contract_value = 1.0` for any manual Delta India position/order outside `UNIVERSE_40` (for example `XAUTUSD`, `contract_value = 0.001`), inflating a `$0.315` XAUTUSD resting order (`#1736007334`) into `$315.31` committed risk and zeroing `remaining_risk_headroom_usd`. Fixed by reading `product.contract_value` and caching all live `/v2/products` in `all_products_by_delta_sym`.
2. **Open Design Review (`Step 4` vs `Step 5`):** `Step 4` (`autobot.py`) currently dispatches only `trigger_mode=IMMEDIATE` candidates (`auto_punch_market_now`), while `ARMED_SWEEP_BOS_LIMIT` setups in `Step 5` are logged only. By contrast, `scripts/m15_bos_executor.py` now handles deterministic M15 sweep-touch + closed-candle BOS confirmation across manual/desktop-charted levels (`XAUUSD`, etc.).
3. **Open Review Question:** Should `quant360/autobot.py` also stage resting `ARMED_SWEEP_BOS_LIMIT` brackets passively on Delta India, or hand armed trigger zones cleanly to `scripts/m15_bos_executor.py` so market/post-only execution waits for 15m close BOS confirmation?
4. **Open Review Question:** When MT5 hits its `-3.0R` daily circuit breaker (`2026-12-02:MT5`), verify whether `quant360` should still export desktop proposals with a visible `[CB-PAUSED]` banner cleanly segregated from Delta India execution.

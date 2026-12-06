"""Canonical strategy registry mapping s01..s11 + legacy ig_s* aliases."""
from __future__ import annotations

import importlib
from typing import Callable, Dict, Any

STRATEGY_CATALOG: Dict[str, Dict[str, Any]] = {
    # Active Profitable Strategies (s01..s16 Unified Modular Layout)
    "s01_williams_pullback":      {"module": "strategies.s01_williams_pullback.strategy",      "magic": 42008, "tf": "H4",  "kind": "signal",           "role": "Williams %R Trend Pullback"},
    "s02_donchian_breakout":      {"module": "strategies.s02_donchian_breakout.strategy",      "magic": 42013, "tf": "H4",  "kind": "chart_plugin",     "role": "Donchian Range Breakout"},
    "s03_ema233_imb_rejection":   {"module": "strategies.s03_ema233_imb_rejection.strategy",   "magic": 42017, "tf": "H4",  "kind": "footprint_plugin", "role": "EMA233 Cluster Rejection with Footprint"},
    "s04_vc_squeeze_breakout":    {"module": "strategies.s04_vc_squeeze_breakout.strategy",    "magic": 42004, "tf": "H4",  "kind": "signal",           "role": "TTM BB-in-KC Squeeze Breakout"},
    "s05_ema_zero_orderflow":     {"module": "strategies.s05_ema_zero_orderflow.strategy",     "magic": 42012, "tf": "H4",  "kind": "footprint_plugin", "role": "EMA Touch + CVD Order Flow Continuation"},
    "s06_imbalance_stack":        {"module": "strategies.s06_imbalance_stack.strategy",        "magic": 42016, "tf": "H4",  "kind": "footprint_plugin", "role": "Order Book Imbalance Stack Continuation"},
    "s07_daily_pivot_breakout":   {"module": "strategies.s07_daily_pivot_breakout.strategy",   "magic": 42006, "tf": "H4",  "kind": "signal",           "role": "D1 Turning-Point Pivot Breakout"},
    "s08_vol_target_overlay":     {"module": "strategies.s08_vol_target_overlay.overlay",      "magic": None,  "tf": "ALL", "kind": "overlay",          "role": "Causal Inverse-Vol Dollar-Risk Scaler"},
    "s09_donchian_trend_cta":     {"module": "strategies.s09_donchian_trend_cta.strategy",     "magic": 42010, "tf": "H4",  "kind": "signal",           "role": "Donchian Channel Trend CTA"},
    "s10_ema_pullback":           {"module": "strategies.s10_ema_pullback.strategy",           "magic": 42011, "tf": "H4",  "kind": "signal",           "role": "Dual-EMA Pullback Trend Continuation"},
    "s11_of_initiative_breakout": {"module": "strategies.s11_of_initiative_breakout.strategy", "magic": 42021, "tf": "H4",  "kind": "footprint_plugin", "role": "Order Flow Initiative Volume Breakout"},
    "s12_oi_2h_liq_break":        {"module": "strategies.s12_oi_2h_liq_break.strategy",        "magic": 42019, "tf": "H2",  "kind": "oi_plugin",        "role": "2H Liquidation Sweep Breakout"},
    "s13_oi_2h_reclaim_fade":     {"module": "strategies.s13_oi_2h_reclaim_fade.strategy",     "magic": 42020, "tf": "H2",  "kind": "oi_plugin",        "role": "2H Sweep Failed Breakout Reclaim Fade"},
    "s14_oi_4h_sqz_mom":          {"module": "strategies.s14_oi_4h_sqz_mom.strategy",          "magic": 42018, "tf": "H4",  "kind": "oi_plugin",        "role": "4H OI Squeeze Momentum"},
    "s15_rsi2_mean_reversion":    {"module": "strategies.s15_rsi2_mean_reversion.strategy",    "magic": 42015, "tf": "H4",  "kind": "chart_plugin",     "role": "RSI(2) Trend Mean Reversion"},
    "s16_zero_auction_reversal":  {"module": "strategies.s16_zero_auction_reversal.strategy",  "magic": 42014, "tf": "H4",  "kind": "footprint_plugin", "role": "Auction Value Area Imbalance Reversal"},
    "s17_kl_triple_rsi":          {"module": "strategies.s17_kl_triple_rsi.strategy",          "magic": 42022, "tf": "D1",  "kind": "signal",           "role": "Kaminsky-Lo Safe Triple-RSI Mean Reversion"},
    "s18_kl_flush_reclaim":       {"module": "strategies.s18_kl_flush_reclaim.strategy",       "magic": 42023, "tf": "H4",  "kind": "signal",           "role": "Kaminsky-Lo Safe 4H OI Flush Reclaim"},
    "s19_cs_carry_momentum":      {"module": "strategies.s19_cs_carry_momentum.strategy",      "magic": 42024, "tf": "H4",  "kind": "cs_portfolio",     "role": "Market-Neutral Cross-Sectional Funding Carry + Momentum"},
    # GitHub + Binance 6Y Walk-Forward Validated Derivatives & Footprint Sleeves (s20..s28)
    "s20_crowded_funding_fade":   {"module": "strategies.s20_crowded_funding_fade.strategy",   "magic": 42025, "tf": "H4",  "kind": "signal",           "role": "Binance Crowded-Long Positive-Funding Bear Rally Fade"},
    "s21_smart_money_ls_breakout":{"module": "strategies.s21_smart_money_ls_breakout.strategy","magic": 42026, "tf": "H4",  "kind": "signal",           "role": "Binance Smart-Money Top-Trader L/S Divergence Breakout"},
    "s22_funding_carry_squeeze":  {"module": "strategies.s22_funding_carry_squeeze.strategy",  "magic": 42027, "tf": "H4",  "kind": "signal",           "role": "Negative-Funding Bull Squeeze / Positive-Funding Bear Break + CVD"},
    "s23_turtle_soup_stophunt":   {"module": "strategies.s23_turtle_soup_stophunt.strategy",   "magic": 42028, "tf": "H4",  "kind": "signal",           "role": "Turtle-Soup 20-Bar Failed-Breakout Stop-Hunt + Footprint Trap"},
    "s24_tdseq_cci_exhaustion":   {"module": "strategies.s24_tdseq_cci_exhaustion.strategy",   "magic": 42029, "tf": "H4",  "kind": "signal",           "role": "Freqtrade TD-Sequential 6 + CCI Exhaustion + Footprint Turn"},
    "s25_ema_hysteresis_cvd":     {"module": "strategies.s25_ema_hysteresis_cvd.strategy",     "magic": 42030, "tf": "H4",  "kind": "signal",           "role": "EMA200 Hysteresis Band + ADX + CVD + Breadth Deadband"},
    "s26_dualthrust_orderflow_1d":{"module": "strategies.s26_dualthrust_orderflow_1d.strategy","magic": 42031, "tf": "D1",  "kind": "signal",           "role": "Dual-Thrust 4D Range Expansion + EMA200 + Daily Orderflow"},
    "s27_vpin_toxicity_reclaim":  {"module": "strategies.s27_vpin_toxicity_reclaim.strategy",  "magic": 42032, "tf": "H4",  "kind": "signal",           "role": "Lopez de Prado VPIN Toxicity Liquidity-Vacuum Reclaim"},
    "s28_cs_lowvol_quality":      {"module": "strategies.s28_cs_lowvol_quality.strategy",      "magic": 42033, "tf": "D1",  "kind": "cs_portfolio",     "role": "Market-Neutral Cross-Sectional Low-Vol Secular Quality"},
    # Archived Unprofitable Strategies (Redirected to archive package)
    "s02_rsi2_meanrev":          {"module": "strategies.archive.unprofitable.s02_rsi2_meanrev.strategy",         "magic": 42009, "tf": "H1",  "kind": "signal",  "role": "[Archived] RSI(2) Trend Mean Reversion"},
    "s03_htf_ema_rejection":     {"module": "strategies.archive.unprofitable.s03_htf_ema_rejection.strategy",    "magic": 42003, "tf": "H4",  "kind": "signal",  "role": "[Archived] EMA233 Cluster Stall Rejection"},
    "s05_zscore_breakout":       {"module": "strategies.archive.unprofitable.s05_zscore_breakout.strategy",      "magic": 42007, "tf": "H4",  "kind": "signal",  "role": "[Archived] Rolling Vol Z-Score Breakout"},
    "s06_iv_wall_fade":          {"module": "strategies.archive.unprofitable.s06_iv_wall_fade.strategy",         "magic": 42002, "tf": "M15", "kind": "signal",  "role": "[Archived] Session IV Wall Fade"},
    "s11_or30_london_breakout":  {"module": "strategies.archive.unprofitable.s11_or30_london_breakout.strategy", "magic": 42005, "tf": "M15", "kind": "signal",  "role": "[Archived] London Open OR30 Breakout"},
}

LEGACY_MODULE_ALIASES: Dict[str, str] = {
    "strategies.ig_s1_williams_pullback.strategy": "strategies.s01_williams_pullback.strategy",
    "strategies.ig_s2_rsi2_meanrev.strategy":      "strategies.archive.unprofitable.s02_rsi2_meanrev.strategy",
    "strategies.ig_s5_zscore_breakout.strategy":   "strategies.archive.unprofitable.s05_zscore_breakout.strategy",
    "strategies.ig_s7_daily_pivot.strategy":       "strategies.s07_daily_pivot_breakout.strategy",
    "strategies.ig_s8_vol_target.overlay":         "strategies.s08_vol_target_overlay.overlay",
    "strategies.ig_s9_donchian_cta.strategy":      "strategies.s09_donchian_trend_cta.strategy",
    "strategies.ig_s10_ema_pullback.strategy":     "strategies.s10_ema_pullback.strategy",
    "strategies.sleeves.trend.s01_williams_pullback.strategy":         "strategies.s01_williams_pullback.strategy",
    "strategies.sleeves.mean_reversion.s02_rsi2_meanrev.strategy":     "strategies.archive.unprofitable.s02_rsi2_meanrev.strategy",
    "strategies.sleeves.mean_reversion.s03_htf_ema_rejection.strategy":"strategies.archive.unprofitable.s03_htf_ema_rejection.strategy",
    "strategies.sleeves.breakout.s04_vc_squeeze_breakout.strategy":    "strategies.s04_vc_squeeze_breakout.strategy",
    "strategies.sleeves.breakout.s05_zscore_breakout.strategy":        "strategies.archive.unprofitable.s05_zscore_breakout.strategy",
    "strategies.sleeves.mean_reversion.s06_iv_wall_fade.strategy":     "strategies.archive.unprofitable.s06_iv_wall_fade.strategy",
    "strategies.sleeves.breakout.s07_daily_pivot_breakout.strategy":   "strategies.s07_daily_pivot_breakout.strategy",
    "strategies.overlays.s08_vol_target_overlay.overlay":              "strategies.s08_vol_target_overlay.overlay",
    "strategies.sleeves.trend.s09_donchian_trend_cta.strategy":        "strategies.s09_donchian_trend_cta.strategy",
    "strategies.sleeves.trend.s10_ema_pullback.strategy":              "strategies.s10_ema_pullback.strategy",
    "strategies.sleeves.breakout.s11_or30_london_breakout.strategy":   "strategies.archive.unprofitable.s11_or30_london_breakout.strategy",
    "htf_gold":                                    "strategies.archive.unprofitable.s03_htf_ema_rejection.strategy",
    "vc_gold":                                     "strategies.s04_vc_squeeze_breakout.strategy",
    "ivwall":                                      "strategies.archive.unprofitable.s06_iv_wall_fade.strategy",
    "orb_nas":                                     "strategies.archive.unprofitable.s11_or30_london_breakout.strategy",
    # Legacy direct paths & unnumbered folder aliases
    "donchian_breakout":                           "strategies.s02_donchian_breakout.strategy",
    "ema233_imb_rejection":                        "strategies.s03_ema233_imb_rejection.strategy",
    "ema_zero_orderflow":                          "strategies.s05_ema_zero_orderflow.strategy",
    "imbalance_stack":                             "strategies.s06_imbalance_stack.strategy",
    "of_initiative_breakout":                      "strategies.s11_of_initiative_breakout.strategy",
    "oi_2h_liq_break":                             "strategies.s12_oi_2h_liq_break.strategy",
    "oi_2h_reclaim_fade":                          "strategies.s13_oi_2h_reclaim_fade.strategy",
    "oi_4h_sqz_mom":                               "strategies.s14_oi_4h_sqz_mom.strategy",
    "rsi2_mean_reversion":                         "strategies.s15_rsi2_mean_reversion.strategy",
    "zero_auction_reversal":                       "strategies.s16_zero_auction_reversal.strategy",
    "strategies.s02_rsi2_meanrev.strategy":        "strategies.archive.unprofitable.s02_rsi2_meanrev.strategy",
    "strategies.s03_htf_ema_rejection.strategy":   "strategies.archive.unprofitable.s03_htf_ema_rejection.strategy",
    "strategies.s05_zscore_breakout.strategy":     "strategies.archive.unprofitable.s05_zscore_breakout.strategy",
    "strategies.s06_iv_wall_fade.strategy":        "strategies.archive.unprofitable.s06_iv_wall_fade.strategy",
    "strategies.s11_or30_london_breakout.strategy":"strategies.archive.unprofitable.s11_or30_london_breakout.strategy",
}

_CACHE: Dict[str, Callable] = {}


def resolve_module_path(name_or_module: str) -> str:
    """Resolve short ID (s01..s11), legacy ig_s* module path, or canonical module path."""
    if name_or_module in STRATEGY_CATALOG:
        return STRATEGY_CATALOG[name_or_module]["module"]
    return LEGACY_MODULE_ALIASES.get(name_or_module, name_or_module)


def load_signal_fn(module_path: str) -> Callable:
    """Dynamically load causal `signal_at` callable from canonical or legacy sleeve path."""
    resolved = resolve_module_path(module_path)
    fn = _CACHE.get(resolved)
    if fn is not None:
        return fn
    mod = importlib.import_module(resolved)
    fn = getattr(mod, "signal_at")
    _CACHE[resolved] = fn
    return fn


GENERIC_STRATEGY_NAMES: Dict[str, str] = {
    # Live Execution + Track A shared strategy families
    "s01_williams_pullback":   "Trend Pullback — Williams %R",
    "ig_s1_williams_pullback": "Trend Pullback — Williams %R",
    "S01_Williams":            "Trend Pullback — Williams %R",
    "s02_rsi2_meanrev":        "Mean Reversion — RSI(2)",
    "ig_s2_rsi2_meanrev":      "Mean Reversion — RSI(2)",
    "S02_RSI2":                "Mean Reversion — RSI(2)",
    "s03_htf_ema_rejection":   "Mean Reversion — EMA-233 Rejection",
    "htf_gold":                "Mean Reversion — EMA-233 Rejection",
    "S03_2H_Imb":              "Mean Reversion — 2H Imbalance EMA-233",
    "s04_vc_squeeze_breakout": "Breakout — Bollinger/Keltner Squeeze",
    "vc_gold":                 "Breakout — Bollinger/Keltner Squeeze",
    "S04_Squeeze":             "Breakout — Bollinger/Keltner Squeeze",
    "s05_zscore_breakout":     "Breakout — Z-Score Volatility",
    "ig_s5_zscore_breakout":   "Breakout — Z-Score Volatility",
    "S05_ZBreak":              "Breakout — Z-Score Volatility",
    "s06_iv_wall_fade":        "Intraday Fade — Session 2-SD Wall",
    "ivwall":                  "Intraday Fade — Session 2-SD Wall",
    "s07_daily_pivot_breakout":"Breakout — Daily Pivot Level",
    "ig_s7_daily_pivot":       "Breakout — Daily Pivot Level",
    "S07_Pivot":               "Breakout — Daily Pivot Level",
    "s08_vol_target_overlay":  "Risk Overlay — Volatility Targeting",
    "s09_donchian_trend_cta":  "Breakout — Donchian Channel",
    "ig_s9_donchian_cta":      "Breakout — Donchian Channel",
    "S09_Donch":               "Breakout — Donchian Channel",
    "s10_ema_pullback":        "Trend Pullback — Dual EMA (89/233)",
    "ig_s10_ema_pullback":     "Trend Pullback — Dual EMA (89/233)",
    "S10_EMA89":               "Trend Pullback — Dual EMA (89/233)",
    "s11_or30_london_breakout":"Intraday Breakout — London Open Range",
    "orb_nas":                 "Intraday Breakout — London Open Range",
    # Track A Order-Flow-Only Research Families (Footprint Lab :8060)
    "Whale_p70":               "Order-Flow — Large Whale Execution",
    "Sweep_OF":                "Order-Flow — Liquidity Sweep Reclaim",
    "CVD_Div":                 "Order-Flow — CVD Volume Divergence",
    "Fund_VWAP":               "Order-Flow — Extreme Funding + VWAP Revert",
    "CG_Signals":              "Order-Flow — Footprint Absorption/Trap",
}


def generic_strategy_name(raw_name: str) -> str:
    """Return consistent plain-English strategy name across Track A, Track B, and docs."""
    return GENERIC_STRATEGY_NAMES.get(raw_name, raw_name)

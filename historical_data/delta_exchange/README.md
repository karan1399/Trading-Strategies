# Delta Exchange India Historical Dataset

Structured local OHLCV, product catalog, optimization reports, and live execution state for Delta Exchange India contracts. All path lookups resolve via `historical_data.paths`.

## Directory Layout
- `ohlc/1H/<SYMBOL>.parquet` — 262 symbols, 1-hour OHLCV candles
- `ohlc/4H/<SYMBOL>.parquet` — 262 symbols, 4-hour OHLCV candles
- `ohlc/1D/<SYMBOL>.parquet` — 262 symbols, daily OHLCV candles
- `catalog/` — `delta_products_catalog.json`, `catalog_summary.csv`
- `state/` — live trader runtime state & alert logs (`live_state.json`, `live_alert_status.json`, `live_alerts.log`)
- `reports/` — `delta_pa_optimization_report.json`
- `delta_pa_live_trader.py` — live Delta Exchange execution runtime (kept at package top level for import compatibility)

## Schema (`ohlc/{1H,4H,1D}/*.parquet`)
- `timestamp`: Unix epoch timestamp
- `datetime`: UTC timestamp
- `open`, `high`, `low`, `close`, `volume`: Float64 OHLCV

## Data Generator
Maintained via `scripts/delta_pa_dumper.py`.

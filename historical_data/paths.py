"""Canonical path resolution helpers for C:\\Users\\SIGMA\\Documents\\Trading-Strategies\\historical_data.

All readers and writers resolve the structured canonical layout first and fall
back to legacy flat/cache locations only when reading unmigrated fixtures (e.g.
temporary directories in unit tests).
"""

from __future__ import annotations

from pathlib import Path

HISTORICAL_ROOT = Path(__file__).resolve().parent
CRYPTOHFT_DIR = HISTORICAL_ROOT / "cryptohft_agg_liq"
MT5_DIR = HISTORICAL_ROOT / "mt5_parquet"
DELTA_DIR = HISTORICAL_ROOT / "delta_exchange"
BINANCE_DIR = HISTORICAL_ROOT / "binance_footprint"
TERMINAL_DUMP_DIR = HISTORICAL_ROOT / "terminal_liq_dump"

_TF_CANON = {
    "1m": "1M",
    "m1": "1M",
    "5m": "5M",
    "m5": "5M",
    "15m": "15M",
    "m15": "15M",
    "30m": "30M",
    "m30": "30M",
    "1h": "1H",
    "h1": "1H",
    "2h": "2H",
    "h2": "2H",
    "4h": "4H",
    "h4": "4H",
    "1d": "1D",
    "d1": "1D",
}


def canon_tf(tf: str) -> str:
    """Normalize timeframe tags (e.g. '15m', 'M15', '1H') -> '15M', '1H', etc."""
    key = tf.strip().lower()
    if key in _TF_CANON:
        return _TF_CANON[key]
    return tf.strip().upper()


def _resolve_file(canonical: Path, fallbacks: tuple[Path, ...] = (), *, for_write: bool = False) -> Path:
    if for_write:
        canonical.parent.mkdir(parents=True, exist_ok=True)
        return canonical
    if canonical.exists():
        return canonical
    for fb in fallbacks:
        if fb.exists():
            return fb
    return canonical


def _resolve_dir(canonical: Path, fallbacks: tuple[Path, ...] = (), *, for_write: bool = False) -> Path:
    if for_write:
        canonical.mkdir(parents=True, exist_ok=True)
        return canonical
    if canonical.is_dir():
        return canonical
    for fb in fallbacks:
        if fb.is_dir():
            return fb
    return canonical


def orderflow_tf_path(symbol: str, tf: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to aggTrades-built orderflow bars for (symbol, tf) in {5M,15M,1H,2H,4H}."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    sym = symbol.upper()
    ct = canon_tf(tf)
    lt = ct.lower()
    return _resolve_file(
        base / ct / f"{sym}.parquet",
        (
            base / f"{sym}_{lt}.parquet",
            base / "cache" / f"{sym}_{lt}.parquet",
        ),
        for_write=for_write,
    )


def orderflow_4h_ladder_dir(symbol: str | None = None, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return 4H tick-by-tick price ladder root or per-symbol directory."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    target = base / "4H_tick_ladder"
    if symbol:
        target = target / symbol.upper()
    if for_write:
        target.mkdir(parents=True, exist_ok=True)
    return target


def agg_tail_path(symbol: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to rolling 1m x tick-bucket aggTrades tail (<SYM>_agg_footprint.parquet)."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    sym = symbol.upper()
    return _resolve_file(
        base / "raw" / "aggtrades_1m_ladder" / "daily_tail" / f"{sym}_agg_footprint.parquet",
        (base / f"{sym}_agg_footprint.parquet",),
        for_write=for_write,
    )


def agg_monthly_dir(symbol: str | None = None, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to monthly 1m x tick-bucket aggTrades directory (globally or per symbol)."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    canon = base / "raw" / "aggtrades_1m_ladder" / "monthly"
    if symbol:
        sym = symbol.upper()
        return _resolve_dir(
            canon / sym,
            (canon, base / "monthly"),
            for_write=for_write,
        )
    return _resolve_dir(canon, (base / "monthly",), for_write=for_write)


def list_agg_monthly_files(symbol: str, base_dir: Path | None = None) -> list[Path]:
    """Return sorted monthly aggTrades parquet paths for a symbol across canonical & legacy folders."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    sym = symbol.upper()
    found: dict[str, Path] = {}
    search_dirs = (
        base / "monthly",
        base / "raw" / "aggtrades_1m_ladder" / "monthly",
        base / "raw" / "aggtrades_1m_ladder" / "monthly" / sym,
    )
    for d in search_dirs:
        if d.is_dir():
            for p in d.glob(f"{sym}_*.parquet"):
                found[p.name] = p
    return [found[k] for k in sorted(found)]


def list_agg_tail_symbols(base_dir: Path | None = None) -> list[str]:
    """List symbols having aggTrades footprint data."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    syms: set[str] = set()
    for d in (base / "raw" / "aggtrades_1m_ladder" / "daily_tail", base):
        if d.is_dir():
            for p in d.glob("*_agg_footprint.parquet"):
                syms.add(p.name.replace("_agg_footprint.parquet", ""))
    return sorted(syms)


def klines_path(symbol: str, tf: str = "1M", base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to native unmodified Binance Futures klines parquet for any TF."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    sym = symbol.upper()
    ct = canon_tf(tf)
    fallbacks = (base / f"{sym}_klines_{ct.lower()}.parquet",) if ct == "1M" else ()
    return _resolve_file(
        base / "raw" / "klines" / ct / f"{sym}.parquet",
        fallbacks,
        for_write=for_write,
    )


def metrics_full_path(symbol: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to multi-year 5m Open Interest & L/S metrics parquet."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    sym = symbol.upper()
    return _resolve_file(
        base / "raw" / "metrics_5m" / "full" / f"{sym}_metrics_5m_full.parquet",
        (base / f"{sym}_metrics_5m_full.parquet",),
        for_write=for_write,
    )


def metrics_tail_path(symbol: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to rolling 30d live Binance 5m metrics parquet."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    sym = symbol.upper()
    return _resolve_file(
        base / "raw" / "metrics_5m" / "tail" / f"{sym}_metrics_5m.parquet",
        (base / f"{sym}_metrics_5m.parquet",),
        for_write=for_write,
    )


def funding_path(symbol: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to Binance 8h settled funding rate history parquet."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    sym = symbol.upper()
    return _resolve_file(
        base / "raw" / "funding_8h" / f"{sym}_funding_8h.parquet",
        (base / f"{sym}_funding_8h.parquet",),
        for_write=for_write,
    )


def mt5_cross_check_path(symbol: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to commodity MT5 H4 cross-check parquet."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    sym = symbol.upper()
    return _resolve_file(
        base / "raw" / "mt5_cross_check" / f"{sym}_mt5_h4.parquet",
        (base / f"{sym}_mt5_h4.parquet",),
        for_write=for_write,
    )


def m1_ohlc_path(symbol: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to fast cached 1m OHLC array parquet."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    sym = symbol.upper()
    return _resolve_file(
        base / "derived" / "m1_ohlc" / f"{sym}_m1.parquet",
        (base / "cache" / f"{sym}_m1.parquet",),
        for_write=for_write,
    )


def meta_json_path(symbol: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to footprint cache build signature metadata JSON."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    sym = symbol.upper()
    return _resolve_file(
        base / "derived" / "m1_ohlc" / f"{sym}_meta.json",
        (base / "cache" / f"{sym}_meta.json",),
        for_write=for_write,
    )


def bars_custom_path(filename: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to materialized custom bar parquet (bars_15m, bars_vol_*, bars_range_*)."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    return _resolve_file(
        base / "derived" / "bars_custom" / filename,
        (base / filename,),
        for_write=for_write,
    )


def list_bars_custom_files(symbol: str, base_dir: Path | None = None) -> list[Path]:
    """Return materialized custom bar parquets matching <SYM>_bars_*.parquet."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    sym = symbol.upper()
    found: dict[str, Path] = {}
    for d in (base, base / "derived" / "bars_custom"):
        if d.is_dir():
            for p in d.glob(f"{sym}_bars_*.parquet"):
                found[p.name] = p
    return [found[k] for k in sorted(found)]


def backfill_status_path(filename: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to backfill status JSON."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    return _resolve_file(
        base / "derived" / "backfill_state" / filename,
        (base / filename,),
        for_write=for_write,
    )


def spec_path(filename: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to contract specification JSON under research/specs/."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    return _resolve_file(base / "research" / "specs" / filename, (base / filename,), for_write=for_write)


def model_path(filename: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to ML model bundle / blueprint under research/models/."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    return _resolve_file(base / "research" / "models" / filename, (base / filename,), for_write=for_write)


def report_path(filename: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to optimization JSON report under research/reports/."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    return _resolve_file(base / "research" / "reports" / filename, (base / filename,), for_write=for_write)


def portfolio_dir(name: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to research portfolio ledger/config directory."""
    base = Path(base_dir) if base_dir is not None else BINANCE_DIR
    return _resolve_dir(base / "research" / "portfolios" / name, (base / name,), for_write=for_write)


def delta_ohlc_path(symbol: str, tf: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to Delta Exchange OHLC parquet under delta_exchange/ohlc/<TF>/<SYM>.parquet."""
    base = Path(base_dir) if base_dir is not None else DELTA_DIR
    ct = canon_tf(tf)
    return _resolve_file(
        base / "ohlc" / ct / f"{symbol}.parquet",
        (base / f"ohlc_{ct.lower()}" / f"{symbol}.parquet",),
        for_write=for_write,
    )


def delta_ohlc_dir(tf: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return directory holding Delta Exchange OHLC parquets for a timeframe."""
    base = Path(base_dir) if base_dir is not None else DELTA_DIR
    ct = canon_tf(tf)
    return _resolve_dir(base / "ohlc" / ct, (base / f"ohlc_{ct.lower()}",), for_write=for_write)


def delta_catalog_path(filename: str = "delta_products_catalog.json", base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    base = Path(base_dir) if base_dir is not None else DELTA_DIR
    return _resolve_file(base / "catalog" / filename, (base / filename,), for_write=for_write)


def delta_state_path(filename: str = "live_state.json", base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    base = Path(base_dir) if base_dir is not None else DELTA_DIR
    return _resolve_file(base / "state" / filename, (base / filename,), for_write=for_write)


def delta_report_path(filename: str = "delta_pa_optimization_report.json", base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    base = Path(base_dir) if base_dir is not None else DELTA_DIR
    return _resolve_file(base / "reports" / filename, (base / filename,), for_write=for_write)


def terminal_dump_path(symbol: str, tf: str, base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to canonical upgraded-liq dump under terminal_liq_dump/<TF>/<SYM>.parquet."""
    base = Path(base_dir) if base_dir is not None else TERMINAL_DUMP_DIR
    return _resolve_file(base / canon_tf(tf) / f"{symbol.upper()}.parquet", (), for_write=for_write)


def cryptohft_tf_path(symbol: str, tf: str = "5M", base_dir: Path | None = None, *, for_write: bool = False) -> Path:
    """Return path to unified CryptoHFT+Binance bar parquet under cryptohft_agg_liq/<TF>/<SYM>.parquet."""
    base = Path(base_dir) if base_dir is not None else CRYPTOHFT_DIR
    sym = symbol.upper().strip()
    ct = canon_tf(tf)
    fallbacks = (base / f"{sym}_m30.parquet",) if ct == "30M" else ()
    return _resolve_file(base / ct / f"{sym}.parquet", fallbacks, for_write=for_write)

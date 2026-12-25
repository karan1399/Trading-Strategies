"""Frozen offline entry hypotheses. Inputs are completed canonical 30-minute bars."""

import numpy as np
import pandas as pd
from numba import njit

BAR = 1800
DAY = 86400
EMBARGO = 2 * DAY
YEARS = (2023, 2024, 2025, 2026)
METALS = {"XAU", "XAG", "XPT", "XPD"}
COMMODITIES = METALS | {"CL", "COPPER"}
DELTA = {"BTC", "ETH", "SOL", "XRP", "XAU", "XAG", "LINK", "AAVE", "UNI", "LTC", "BCH"}
RULES = {
    "breakout_control": ("Closed 20-bar extreme break, in 4H EMA233 direction", "Common raw-bar opportunity set, not a proposed edge"),
    "cascade_acceleration": ("Control + direction-signed synthetic net liquidation / quote volume > 0 and positive second difference", "Acceleration of forced demand may reinforce an aligned break"),
    "bocpd_shift": ("Control + recent-change posterior > 0.5 and posterior drift aligned; fixed one-day prior hazard", "An abrupt change in return drift can precede continuation"),
    "cusum_release": ("Control + prior volComp <= 0.85 and first aligned CUSUM crossing of 3 ATR units (drift 0.5)", "Compression releases when accumulated signed movement exceeds ordinary noise"),
    "sweep20_oi": ("Reclaim prior 20-bar extreme on an OI flush, then first contiguous BOS within 12 bars with rising OI and 4H trend alignment", "Failed auction with renewed position formation"),
    "sweep48_oi": ("As sweep20_oi, using a prior 48-bar extreme", "Daily-scale failed auction versus shorter microstructure sweep"),
    "granger_flow": ("Control + forecast and incremental forecast aligned in expanding linear ARX(2) vs AR(2)", "Lagged synthetic imbalance may add information beyond lagged returns"),
    "haar_release": ("Control + aligned trailing Haar 4-vs-4 log-price contrast whose energy exceeds the trailing prior-day median", "New low-frequency directional structure rather than noise in a level"),
    "major_contagion": ("Altcoin control + both BTC and ETH prior-bar signed flows aligned and current trend-signed BTC/ETH beta residual negative", "Delayed transmission to an idiosyncratic laggard; no hedge leg simulated"),
    "pc1_laggard": ("Altcoin control + both BTC and ETH prior-bar signed flows aligned and current trend-signed leave-one-asset-out PC1 residual negative", "Remove the expanding-window common crypto mode before selecting laggards"),
    "funding_unwind": ("Crypto control + signed funding change over two closed bars aligned and current OI falling", "Funding repricing plus position contraction may signal a forced unwind"),
    "long_capitulation": ("Long 20-bar sweep BOS + positive long liquidation on two adjacent bars, intensity rising then impact per liquidation USD falling, positive delta recovery", "Absorption of sustained forced selling followed by a new auction"),
}
FEATURES = ("imbalance", "curvature", "resilience", "change_probability", "cusum", "oi_rebuild", "granger_increment", "haar", "peer_flow", "residual", "pc1_residual", "funding_change", "delta_recovery")


def boundary(year):
    return int(pd.Timestamp(f"{year}-01-01", tz="UTC").timestamp())


@njit(cache=True)
def change_filter(values):
    limit = 96
    probs = np.zeros(limit + 1)
    sums = np.zeros(limit + 1)
    probs[0] = 1.0
    recent = np.full(len(values), np.nan)
    drift = recent.copy()
    count = 0
    hazard = 1.0 / 48.0
    for idx, value in enumerate(values):
        if not np.isfinite(value):
            probs[:] = 0.0
            sums[:] = 0.0
            probs[0] = 1.0
            count = 0
            continue
        nxt = np.zeros(limit + 1)
        nxt[1] = hazard * np.exp(-value * value / 4.0) / np.sqrt(2.0)
        for length in range(min(count, limit - 1) + 1):
            mean = sums[length] / (1 + length)
            var = 1.0 + 1.0 / (1 + length)
            nxt[length + 1] += probs[length] * (1 - hazard) * np.exp(-0.5 * (value - mean) ** 2 / var) / np.sqrt(var)
        mean = sums[limit] / (1 + limit)
        var = 1.0 + 1.0 / (1 + limit)
        tail_growth = probs[limit] * (1 - hazard) * np.exp(-0.5 * (value - mean) ** 2 / var) / np.sqrt(var)
        nxt[limit] += tail_growth
        if nxt[limit] > 0:
            tail_sum = (sums[limit - 1] + value) * (1 - tail_growth / nxt[limit]) + (sums[limit] * (limit - 1) / limit + value) * tail_growth / nxt[limit]
        else:
            tail_sum = 0.0
        total = nxt.sum()
        if total <= 0:
            continue
        for length in range(limit, 1, -1):
            sums[length] = sums[length - 1] + value
        sums[limit] = tail_sum
        sums[1] = value
        probs = nxt / total
        count += 1
        if count >= 48:
            recent[idx] = probs[1:3].sum()
            drift[idx] = 0.0
            for length in range(1, limit + 1):
                drift[idx] += probs[length] * sums[length] / (1 + length)
    return recent, drift


@njit(cache=True)
def cumulative_move(values):
    out = np.empty((len(values), 2))
    pos = neg = 0.0
    for idx, value in enumerate(values):
        if not np.isfinite(value):
            pos = neg = 0.0
        else:
            pos = max(0.0, pos + value - 0.5)
            neg = max(0.0, neg - value - 0.5)
        out[idx, 0], out[idx, 1] = neg, pos
    return out


def closed_ema(frame, duration, warmup=233, strict=True):
    buckets = frame.index.to_numpy() // duration * duration
    series = frame.close.groupby(buckets).agg(["last", "size"])
    if strict:
        series = series.loc[series["size"].eq(duration // BAR)]
    ema = series["last"].ewm(span=233, adjust=False, min_periods=warmup).mean()
    ema.index = ema.index + duration
    return ema.reindex(frame.index + BAR, method="ffill", tolerance=duration - 1 if strict else None).set_axis(frame.index)


def normalized_inputs(frame):
    price = np.log(frame.close.where(frame.close.gt(0)))
    move = price.diff().where(frame.index.to_series().diff().eq(BAR))
    signed = ((frame.short_liq_usd - frame.long_liq_usd) / frame.qvol.where(frame.qvol.gt(0))).clip(-1, 1)
    return move, signed


def granger_forecast(move, flow):
    data = pd.concat([move.rename("now"), move.shift(1).rename("prev"), flow.rename("flow"), flow.shift(1).rename("prev_flow")], axis=1)
    target = move.shift(-1)
    valid = (data.notna().all(axis=1) & target.notna() & data.index.to_series().diff().eq(BAR)).to_numpy()
    matrix = np.column_stack([np.ones(len(move)), data.to_numpy()])
    forecasts = np.full((len(move), 2), np.nan)
    for year in YEARS:
        cutoff = boundary(year)
        train = valid & (data.index + 2 * BAR <= cutoff - EMBARGO)
        test = data.notna().all(axis=1).to_numpy() & (data.index + BAR >= cutoff + EMBARGO) & (data.index + BAR < boundary(year + 1))
        if train.sum() < 960 or not test.any():
            continue
        ar = np.linalg.lstsq(matrix[train, :3], target.to_numpy()[train], rcond=None)[0]
        arx = np.linalg.lstsq(matrix[train], target.to_numpy()[train], rcond=None)[0]
        forecasts[test, 0] = matrix[test, :3] @ ar
        forecasts[test, 1] = matrix[test] @ arx
    return forecasts[:, 1], forecasts[:, 1] - forecasts[:, 0], forecasts[:, 0]


@njit(cache=True)
def first_bos(timestamps, closes, levels, seeds, direction):
    selected = np.full(len(closes), -1, dtype=np.int64)
    for origin in np.flatnonzero(seeds):
        for bar in range(origin + 1, min(origin + 13, len(closes))):
            if timestamps[bar] - timestamps[bar - 1] != BAR:
                break
            if direction * (closes[bar] - levels[origin]) > 0:
                selected[bar] = origin
                break
    return selected


def expanding_pc1(symbol, returns):
    other = returns.drop(columns=symbol)
    own = returns[symbol]
    residual = pd.Series(np.nan, index=returns.index)
    for year in YEARS:
        train = returns.loc[returns.index + BAR <= boundary(year) - EMBARGO].dropna()
        test = (returns.index + BAR >= boundary(year) + EMBARGO) & (returns.index + BAR < boundary(year + 1))
        if len(train) < 960 or not test.any():
            continue
        history = train[other.columns]
        mean, std = history.mean(), history.std().where(lambda dev: dev > 0)
        normalized = (history - mean) / std
        cov = normalized.cov().to_numpy()
        if not np.isfinite(cov).all():
            continue
        _, vectors = np.linalg.eigh(cov)
        loads = vectors[:, -1]
        factor = normalized.to_numpy() @ loads
        coeff = np.linalg.lstsq(np.column_stack([np.ones(len(train)), factor]), train[symbol].to_numpy(), rcond=None)[0]
        observed_factor = ((other.loc[test] - mean) / std).to_numpy() @ loads
        residual.loc[test] = own.loc[test].to_numpy() - coeff[0] - coeff[1] * observed_factor
    return residual


def raw_signals(symbol, frame, leaders, pc_residual):
    move, flow = normalized_inputs(frame)
    scale = (frame.atr14 / frame.close).shift(1).where(lambda vals: vals.gt(0))
    normalized = (move / scale).clip(-8, 8)
    recent, drift = change_filter(normalized.to_numpy())
    cusum = cumulative_move(normalized.to_numpy())
    forecast, increment, ar = granger_forecast(move, flow)
    log_price = np.log(frame.close.where(frame.close.gt(0)))
    averages = log_price.rolling(4).mean()
    haar = (averages - averages.shift(4)).where(frame.index.to_series().diff(7).eq(7 * BAR))
    energy = haar.abs().shift(1).rolling(48).median()
    flow_curvature = flow.diff().diff().where(frame.index.to_series().diff(2).eq(2 * BAR))
    htf = closed_ema(frame, 8 * BAR)
    oi_units = (frame.oi_usd / frame.close).where(frame.oi_usd.gt(0))
    oi = np.log(oi_units).diff().where(move.notna())
    delta = (frame.delta / (frame.bv + frame.sv).where(lambda vals: vals.gt(0))).clip(-1, 1)
    funding = frame.fund_bp.diff(2).where(frame.index.to_series().diff(2).eq(2 * BAR))
    if symbol not in COMMODITIES | {"BTC", "ETH"}:
        paired = leaders.reindex(frame.index)
        factor = (paired.btc_r + paired.eth_r) / 2
        beta = move.rolling(288).cov(factor).shift(1) / factor.rolling(288).var().shift(1).replace(0, np.nan)
        residual = move - beta * factor
        btc, eth = leaders[["btc_flow", "eth_flow"]].shift(1).reindex(frame.index).to_numpy().T
    else:
        residual = btc = eth = np.full(len(frame), np.nan)

    results = []
    for direction in (-1, 1):
        extreme = frame.high if direction == 1 else frame.low
        adverse = frame.low if direction == 1 else frame.high
        prior = extreme.shift(1).rolling(20).agg("max" if direction == 1 else "min")
        trend = ((frame.close - htf) * direction > 0) & frame.atr14.gt(0) & (frame.atr14 / frame.close).le(0.025)
        current_break = (frame.close - prior) * direction > 0
        base = trend & current_break & ~current_break.shift(1, fill_value=False) & frame.index.to_series().diff(20).eq(20 * BAR)
        aligned_flow = flow * direction
        aligned_curvature = flow_curvature * direction
        cus = cusum[:, int(direction == 1)]
        cross = (cus >= 3) & (np.r_[0, cus[:-1]] < 3)
        liq = frame.long_liq_usd if direction == 1 else frame.short_liq_usd
        impact = (move.abs() / liq.where(liq.gt(0))) * 1e6
        resilience = (impact.shift(1) - impact).where(frame.index.to_series().diff().eq(BAR))
        recovery = (delta - delta.shift(1)) * direction
        masks = {
            "breakout_control": base,
            "cascade_acceleration": base & aligned_flow.gt(0) & aligned_curvature.gt(0),
            "bocpd_shift": base & (recent > 0.5) & (direction * drift > 0),
            "cusum_release": base & cross & frame.vol_comp.shift(1).le(0.85),
            "granger_flow": base & (direction * forecast > 0) & (direction * increment > 0),
            "haar_release": base & (haar * direction > energy),
            "major_contagion": base & (direction * btc > 0) & (direction * eth > 0) & (direction * residual < 0),
            "pc1_laggard": base & (direction * btc > 0) & (direction * eth > 0) & (direction * pc_residual < 0),
            "funding_unwind": base & (symbol not in COMMODITIES) & (direction * funding > 0) & oi.lt(0),
        }
        for lookback in (20, 48):
            prior_edge = adverse.shift(1).rolling(lookback).agg("min" if direction == 1 else "max")
            reclaim = ((adverse - prior_edge) * direction < 0) & ((frame.close - prior_edge) * direction > 0)
            seed = reclaim & oi.lt(0) & frame.index.to_series().diff(lookback).eq(BAR * lookback)
            origin = first_bos(frame.index.to_numpy(), frame.close.to_numpy(), extreme.to_numpy(), seed.to_numpy(), direction)
            rule = f"sweep{lookback}_oi"
            masks[rule] = trend & (origin >= 0) & oi.gt(0)
            if lookback == 20 and direction == 1:
                absorbed = seed & liq.gt(liq.shift(1)) & liq.shift(1).gt(0) & resilience.gt(0) & recovery.gt(0)
                origin = first_bos(frame.index.to_numpy(), frame.close.to_numpy(), extreme.to_numpy(), absorbed.to_numpy(), direction)
                masks["long_capitulation"] = trend & (origin >= 0) & oi.gt(0) & delta.gt(0)
        data = pd.DataFrame({
            "imbalance": aligned_flow, "curvature": aligned_curvature, "resilience": resilience,
            "change_probability": recent, "cusum": cus, "oi_rebuild": oi,
            "granger_increment": direction * increment, "haar": direction * haar,
            "peer_flow": direction * (btc + eth) / 2, "residual": direction * residual,
            "pc1_residual": direction * pc_residual,
            "funding_change": direction * funding, "delta_recovery": recovery,
        }, index=frame.index)
        keep = pd.DataFrame(masks, index=frame.index).fillna(False)
        take = keep.any(axis=1)
        data = data.loc[take].join(keep.loc[take]).assign(direction=direction, sym=symbol)
        results.append(data)
    evaluation = {}
    target = move.shift(-1)
    for year in YEARS:
        valid = (frame.index + BAR >= boundary(year) + EMBARGO) & (frame.index + 2 * BAR < boundary(year + 1)) & np.isfinite(forecast) & target.notna()
        if valid.any():
            evaluation[str(year)] = {"n": int(valid.sum()), "ar_sse": float(np.sum((target.loc[valid] - ar[valid]) ** 2)),
                                     "arx_sse": float(np.sum((target.loc[valid] - forecast[valid]) ** 2))}
    return pd.concat(results).reset_index(names="signal_open"), evaluation

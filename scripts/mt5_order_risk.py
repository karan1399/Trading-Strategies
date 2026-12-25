"""Shared MT5 pending-entry risk checks. The broker API is passed in for testing."""

from decimal import Decimal
from math import isfinite

STRESS = Decimal("1.20")
HARD_CAP_USD = Decimal("20.00")  # Per-trade MT5 SL risk cap authorized on active MT5 #12198074 ($15-$20 target band).
ACCOUNT_LOGIN = 12198074


def _on_tick_grid(price, tick_size):
    tick = Decimal(str(tick_size))
    steps = Decimal(str(price)) / tick
    return abs(steps - steps.to_integral_value()) <= Decimal("1e-6")


def validate_bracket(entry, stop, target, buy, bid, ask, tick_size=None):
    if not all(isfinite(x) and x > 0 for x in (entry, stop, bid, ask)) or ask < bid:
        raise ValueError("Entry, stop and broker bid/ask must be valid")
    if tick_size is not None:
        if not isfinite(tick_size) or tick_size <= 0:
            raise ValueError("Broker tick size must be positive and finite")
        off_grid = [name for name, px in (("entry", entry), ("stop", stop), ("target", target))
                    if px and isfinite(px) and not _on_tick_grid(px, tick_size)]
        if off_grid:
            raise ValueError(f"Off-grid broker price ({', '.join(off_grid)}) for tick size {tick_size}")
    e, sl, b, a = map(lambda x: Decimal(str(x)), (entry, stop, bid, ask))
    direction = 1 if buy else -1
    distance = direction * (e - sl)
    if distance <= 0:
        raise ValueError("Stop must be beyond entry on the adverse side")
    if 5 * (a - b) > distance:
        raise ValueError("PIT-18 veto: broker spread exceeds 20% of stop distance")
    if target and (not isfinite(target) or target <= 0 or direction * (Decimal(str(target)) - e) < 2 * distance):
        raise ValueError("Supplied target must deliver at least 2.00R in the trade direction")


def size_order(
    mt5,
    info,
    entry,
    stop,
    buy,
    target_usd,
    cap_usd,
    lots=None,
    stress=None,
    min_target_usd=None,
    hard_cap_usd=None,
    allow_min_lot_fallback=False,
    min_lot_cap_usd=None,
):
    account = mt5.account_info()
    if account is None or account.login != ACCOUNT_LOGIN or account.currency != "USD":
        raise ValueError(f"Configured MT5 #{ACCOUNT_LOGIN} USD account unavailable")
    if not all(isfinite(x) and x > 0 for x in (entry, stop, target_usd, cap_usd)):
        raise ValueError("Entry, stop and risk budgets must be positive and finite")
    stress_mult = STRESS if stress is None else Decimal(str(stress))
    if not stress_mult.is_finite() or stress_mult < Decimal("1"):
        raise ValueError("Stress multiplier must be finite and >= 1.0")
    hard_cap = HARD_CAP_USD if hard_cap_usd is None else min(Decimal(str(hard_cap_usd)), HARD_CAP_USD)
    cap = min(Decimal(str(cap_usd)), hard_cap)
    budget = min(Decimal(str(target_usd)), cap)
    entry_decimal, stop_decimal = Decimal(str(entry)), Decimal(str(stop))
    if (buy and stop_decimal >= entry_decimal) or (not buy and stop_decimal <= entry_decimal):
        raise ValueError("Stop must be beyond entry on the adverse side")
    stressed_exit = entry_decimal + stress_mult * (stop_decimal - entry_decimal)
    if stressed_exit <= 0:
        raise ValueError("Stressed exit price is invalid")
    if not all(isfinite(x) and x > 0 for x in (info.volume_min, info.volume_max, info.volume_step)):
        raise ValueError("MT5 volume metadata is invalid")
    minimum, maximum, step = (Decimal(str(x)) for x in (info.volume_min, info.volume_max, info.volume_step))
    if minimum > maximum:
        raise ValueError("MT5 volume bounds are invalid")
    side = mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL

    def _on_grid(vol_dec):
        if vol_dec < minimum or vol_dec > maximum:
            return False
        steps = (vol_dec - minimum) / step
        nearest = steps.to_integral_value()
        return abs(steps - nearest) <= Decimal("1e-7")

    def loss(volume):
        pnl = mt5.order_calc_profit(side, info.name, float(volume), entry, float(stressed_exit))
        if pnl is None or not isfinite(pnl) or pnl > 0:
            raise ValueError("MT5 could not value the stressed loss in account currency")
        if pnl < 0:
            return Decimal(str(-pnl))
        # Handle 2-decimal MT5 rounding (e.g. XLMUSD/ADAUSD 0.01 lot -> -0.00) by probing larger aligned lots.
        max_k = int((maximum - minimum) // step)
        for mult in (100, 1000, max_k):
            k = min(max_k, max(1, mult))
            probe_vol = minimum + step * k
            if probe_vol <= volume:
                continue
            probe_pnl = mt5.order_calc_profit(side, info.name, float(probe_vol), entry, float(stressed_exit))
            if probe_pnl is not None and isfinite(probe_pnl) and probe_pnl < 0:
                return Decimal(str(-probe_pnl)) * volume / probe_vol
        raise ValueError("MT5 could not value the stressed loss in account currency")

    def checked(volume, ceiling):
        estimated = loss(volume)
        if estimated > ceiling:
            raise ValueError(f"Gate 11 veto: {volume} lots risks ${estimated:.2f} against the ${ceiling:.2f} cap")
        return float(volume), float(estimated)

    if lots is not None:
        if not isfinite(lots):
            raise ValueError("Lot size must be finite")
        volume = Decimal(str(round(float(lots), 8)))
        if not _on_grid(volume):
            raise ValueError("Lot size is outside the MT5 volume grid")
        explicit_cap = cap
        if allow_min_lot_fallback and abs(volume - minimum) <= step * Decimal("1e-6") and min_lot_cap_usd is not None:
            ml_cap = Decimal(str(min_lot_cap_usd))
            if ml_cap.is_finite() and ml_cap > 0:
                explicit_cap = ml_cap
        vol_f, est_f = checked(volume, explicit_cap)
        if min_target_usd is not None:
            min_target = min(Decimal(str(min_target_usd)), explicit_cap)
            if Decimal(str(est_f)) < min_target:
                raise ValueError(
                    f"Gate 11 veto: {volume} lots risks ${est_f:.2f} below ${min_target:.2f} floor"
                )
        return vol_f, est_f

    est_min = loss(minimum)
    if est_min > cap:
        if allow_min_lot_fallback:
            fallback_cap = cap
            if min_lot_cap_usd is not None:
                ml_cap = Decimal(str(min_lot_cap_usd))
                if not ml_cap.is_finite() or ml_cap <= 0:
                    raise ValueError("Minimum-lot risk cap must be positive and finite")
                fallback_cap = ml_cap
            if est_min <= fallback_cap:
                return float(minimum), float(est_min)
            raise ValueError(
                f"Gate 11 veto: {minimum} lots risks ${est_min:.2f} against the ${fallback_cap:.2f} cap"
            )
        raise ValueError(f"Gate 11 veto: {minimum} lots risks ${est_min:.2f} against the ${cap:.2f} cap")

    best = float(minimum), float(est_min)
    low, high = 1, int((maximum - minimum) // step)
    while low <= high:
        middle = (low + high) // 2
        volume = minimum + step * middle
        estimated = loss(volume)
        if estimated <= budget:
            best = float(volume), float(estimated)
            low = middle + 1
        else:
            high = middle - 1
    if min_target_usd is not None:
        min_target = min(Decimal(str(min_target_usd)), cap)
        best_vol = Decimal(str(best[0]))
        best_est = Decimal(str(best[1]))
        if best_est < min_target:
            next_vol = best_vol + step
            if next_vol <= maximum:
                next_est = loss(next_vol)
                if next_est <= cap:
                    return float(next_vol), float(next_est)
    return best

import numpy as np
import pandas as pd

from liquidation_terminal.research.initiation_replay import NULL_POLICY, replay
from liquidation_terminal.research.initiation_rules import BAR, change_filter, first_bos
from liquidation_terminal.research.initiation_validation import allocate, bootstrap_totals, daily, scenario_metrics


def test_change_filter_is_prefix_invariant():
    values = np.random.default_rng(73).normal(size=200)
    posterior = change_filter(values)
    revised = change_filter(np.r_[values, [8.0, -8.0]])
    for before, after in zip(posterior, revised):
        np.testing.assert_array_equal(before, after[:len(values)])


def test_bos_never_crosses_a_missing_bar():
    seeds = np.array([True, False, False])
    stamps = np.array([0, BAR, 3 * BAR])
    closes = np.array([100.0, 98.0, 102.0])
    levels = np.array([101.0, 100.0, 100.0])
    assert first_bos(stamps, closes, levels, seeds, 1).tolist() == [-1, -1, -1]


def test_short_same_minute_adverse_touch_precedes_target():
    minutes = np.array([1800, 1860])
    prices = np.array([[100.0, 110.0, 40.0, 99.0], [99.0, 100.0, 98.0, 99.0]])
    assert replay(minutes, prices, np.array([0]), np.array([4.0]), 0, 0, -1, 0, 100.0, NULL_POLICY, 2) == (-1.0, 1860, 1)


def test_step_stop_only_arms_after_favorable_minute_and_honors_gap_open():
    minutes = np.array([1800, 1860])
    prices = np.array([[100.0, 117.0, 92.0, 115.0], [93.0, 95.0, 92.0, 94.0]])
    realized, _, _ = replay(minutes, prices, np.array([0]), np.array([4.0]), 0, 0, 1, 0, 100.0, NULL_POLICY, 2)
    assert np.isclose(realized, -7 / 9)


def test_cap_reserves_slots_and_bootstrap_count_preserves_constant_series():
    trades = pd.DataFrame({"entry_ts": [1800] * 5, "priority": [0] * 5, "sym": ["BTC", "ETH", "SOL", "XAU", "XAG"],
                           "exit_ts": [3600] * 5, "direction": [-1] * 5})
    assert allocate(trades, "D11c").sym.tolist() == ["BTC", "ETH", "XAG"]
    assert bootstrap_totals(np.ones(17), 5000) == [17.0, 17.0]
    assert scenario_metrics(np.zeros(14))["target_0.08_overall_0.1"]["timeout_probability"] == 1


def test_calendar_sum_preserves_positional_values_from_filtered_series():
    trades = pd.DataFrame({"exit_ts": [86460, 86400, 86450]}, index=[20, 30, 40])
    ret = pd.Series([2.0, -1.0, 3.0], index=trades.index)
    np.testing.assert_array_equal(daily(trades, ret, np.array([0, 1, 2])), [-1.0, 5.0, 0.0])


def test_archived_legacy_cap_releases_slot_at_exit_time_only_when_explicit():
    trades = pd.DataFrame({"entry_ts": [1800, 1860], "priority": [0, 0], "sym": ["BTC", "BTC"],
                           "exit_ts": [1860, 1920], "direction": [-1, -1]})
    assert len(allocate(trades, "D11c")) == 1
    assert len(allocate(trades, "D11c", release_on_exit=True)) == 2

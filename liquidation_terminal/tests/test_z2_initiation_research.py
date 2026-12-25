import numpy as np

from liquidation_terminal.scripts.z2_initiation_mc import MINUTES, book_events, grid_risk, walk_paths
from liquidation_terminal.scripts.z2_initiation_research import forward_states, minute_path


def test_minute_path_uses_next_open_and_short_stop_wins_same_minute():
    bars = np.array([[100., 110., 65., 95.]])
    fill, risk, marks, lows = minute_path(bars, 110., -1)
    assert (fill, risk) == (100., 10.)
    assert marks.tolist() == lows.tolist() == [-1.]


def test_hmm_uses_filtered_state_not_future_observation():
    prefix = np.array([0.1, 0.2, 0.3])
    params = (0.15, 0.75, 0.12, 0.22)
    np.testing.assert_array_equal(forward_states(prefix, *params), forward_states(np.r_[prefix, 2.0], *params)[:3])


def test_grid_risk_uses_the_minimum_offset_and_respects_minimum_lot_cap():
    assert np.isclose(grid_risk(100., .03, .05, 19., 20., 45.), 18.)
    assert np.isclose(grid_risk(900., .03, .05, 19., 20., 45.), 27.)
    assert grid_risk(900., .03, .05, 19., 20., 26.) == 0.


def test_monte_carlo_counts_intraday_floating_breach_before_a_later_profit():
    books = np.zeros((1, MINUTES, 5), dtype=np.float32)
    books[0, 3] = [-180., -30., 0., 1., 1.]
    books[0, 4:] = [250., 250., 250., 1., 0.]
    draws = np.array([[0]], dtype=np.int64)
    events = book_events(books)
    halted = walk_paths(books, events, draws, 200., 175.)
    passed = walk_paths(books, events, draws, 200., 250.)
    assert halted[0, 0] == 2
    assert halted[0, 2] == 1
    assert halted[0, 3] == 180
    assert passed[0, 0] == 1


def test_monte_carlo_cannot_pass_when_floating_positions_mask_one_another():
    books = np.zeros((1, MINUTES, 5), dtype=np.float32)
    books[0, 3:] = [250., 250., 250., 2., 2.]
    draws = np.array([[0]], dtype=np.int64)
    result = walk_paths(books, book_events(books), draws, 200., 175.)
    assert result[0, 0] == 0

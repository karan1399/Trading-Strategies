"""Regression: the UI's 1D timeframe must not fail with rolling min_periods > window."""
import math

import numpy as np
import pytest

from liquidation_terminal.engine.synth_liq_wt import predict_tf_direct_liquidations


@pytest.mark.parametrize("seconds", [300, 900, 1800, 3600, 7200, 14400, 86400])
def test_supported_chart_timeframes_have_valid_liquidation_rank_windows(seconds):
    candles = []
    for i in range(180):
        close = 100 + i * .01 + math.sin(i / 5)
        candles.append({"ts": 1700000000 + i * seconds, "o": close - .1,
                        "h": close + 1, "l": close - 1, "c": close,
                        "qvol": 10000, "vol": 100, "taker_buy_qvol": 5500})
    # An explicit empty bundle exercises the fallback model, not untrusted pickles.
    result = predict_tf_direct_liquidations(candles, [10000] * len(candles),
                                            tf_sec=seconds, bundle={})
    for key in ("synth_l_rk", "synth_s_rk"):
        assert len(result[key]) == len(candles)
        assert np.isfinite(result[key]).all()
        assert ((result[key] >= 0) & (result[key] <= 1)).all()

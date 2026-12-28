"""Unit tests for coinglass_live_3058.ray_tracker & /api/rays endpoint."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np

from coinglass_live_3058.ray_tracker import (
    RayTracker,
    calc_rank_pct,
    compute_1d_naked_rays,
    pick_clean_rays,
    posmed_z,
)


def _make_daily_arrays(n: int = 30):
    base_dk = 1795000000 - (1795000000 % 86400)
    dk = np.array([base_dk + i * 86400 for i in range(n)], dtype=np.int64)
    hi = np.full(n, 105.0)
    lo = np.full(n, 95.0)
    cl = np.full(n, 100.0)
    llq = np.full(n, 1_000_000.0)
    slq = np.full(n, 1_000_000.0)
    return dk, hi, lo, cl, llq, slq


class TestRayTracker(unittest.TestCase):
    def test_posmed_z_and_rank_basic(self):
        arr = np.array([1e6] * 20 + [10e6], dtype=np.float64)
        z = posmed_z(arr, 20, win=60, min_w=10)
        rk = calc_rank_pct(np.log1p(arr), 20, win=60, min_w=10)
        self.assertGreater(z, 2.0)
        self.assertAlmostEqual(rk, 100.0)

    def test_compute_rays_breach_and_min_age(self):
        dk, hi, lo, cl, llq, slq = _make_daily_arrays(30)
        # Day 15: huge long-liq spike -> Resistance at 120.0 (never breached)
        hi[15], lo[15], cl[15] = 120.0, 98.0, 102.0
        llq[15], slq[15] = 20_000_000.0, 1_000_000.0
        # Day 18: huge short-liq spike -> Support at 80.0 (never breached)
        hi[18], lo[18], cl[18] = 104.0, 80.0, 101.0
        slq[18], llq[18] = 20_000_000.0, 1_000_000.0
        # Day 20: long-liq spike at 110.0, breached on day 22 by close 112.0
        hi[20], lo[20], cl[20] = 110.0, 96.0, 100.0
        llq[20], slq[20] = 18_000_000.0, 1_000_000.0
        cl[22] = 112.0
        # Day 29: fresh spike (age=1 < min_age=2) -> must NOT appear
        hi[29], llq[29], slq[29] = 130.0, 25_000_000.0, 1_000_000.0

        now_dk = int(dk[-1]) + 86400
        res, sup = compute_1d_naked_rays(dk, hi, lo, cl, llq, slq, now_dk=now_dk, min_age_days=2)
        res_lvls = [r["lvl"] for r in res]
        sup_lvls = [s["lvl"] for s in sup]
        self.assertIn(120.0, res_lvls)
        self.assertNotIn(110.0, res_lvls)  # breached by day 22 close
        self.assertNotIn(130.0, res_lvls)  # min_age_days=2 excludes day 29
        self.assertIn(80.0, sup_lvls)
        # Day 29 wicked to 130.0 (>= 120.0) without closing above 120.0 -> correctly marked TESTED
        r120 = next(r for r in res if r["lvl"] == 120.0)
        self.assertTrue(r120["tested"])

    def test_touch_cross_cooldown_and_persistence(self):
        with tempfile.TemporaryDirectory() as td:
            alerts_p = Path(td) / "ray_alerts.json"
            eng = MagicMock()
            eng.status_payload.return_value = {"assets": []}
            rt = RayTracker(
                eng,
                alerts_path=alerts_p,
                touch_pct=0.25,
                reset_pct=0.60,
                cooldown_sec=1800.0,
            )
            rt._ready = True
            rt._rays = {
                "BTC": {
                    "last_dk": 1798000000,
                    "res": [{"lvl": 50000.0, "day": "12-10", "tested": False, "rk": 80.0, "z": 0.51, "dom": 4.27}],
                    "sup": [{"lvl": 46000.0, "day": "12-22", "tested": False, "rk": 93.0, "z": 1.90, "dom": 4.75}],
                }
            }

            # Away from rays -> no alert
            a0 = rt.evaluate_live_prices({"BTC": {"price": 48000.0, "ema233_4h": 49000.0}}, now_ts=1000.0)
            self.assertEqual(a0, [])

            # Enter 0.25% touch zone below RES (49900 -> 0.20%)
            a1 = rt.evaluate_live_prices({"BTC": {"price": 49900.0, "ema233_4h": 49000.0}}, now_ts=1010.0)
            self.assertEqual(len(a1), 1)
            self.assertEqual(a1[0]["side"], "RES")
            self.assertEqual(a1[0]["seq"], 1)

            # Immediate repeat within cooldown -> deduplicated
            a2 = rt.evaluate_live_prices({"BTC": {"price": 49910.0, "ema233_4h": 49000.0}}, now_ts=1020.0)
            self.assertEqual(a2, [])

            # Pull away >=0.60% (49500 -> 1.01%) then wait 65s and re-touch -> fires again
            rt.evaluate_live_prices({"BTC": {"price": 49500.0, "ema233_4h": 49000.0}}, now_ts=1050.0)
            a3 = rt.evaluate_live_prices({"BTC": {"price": 50010.0, "ema233_4h": 49000.0}}, now_ts=1080.0)
            self.assertEqual(len(a3), 1)
            self.assertTrue(a3[0]["crossed"])
            self.assertEqual(a3[0]["seq"], 2)

            # Alerts persisted cleanly
            saved = json.loads(alerts_p.read_text(encoding="utf-8"))
            self.assertEqual(saved["seq"], 2)
            self.assertEqual(len(saved["alerts"]), 2)

            # Reload into fresh tracker instance
            rt2 = RayTracker(eng, alerts_path=alerts_p)
            self.assertEqual(rt2._seq, 2)
            self.assertEqual(len(rt2._alerts), 2)

    def test_pick_clean_dedup_and_side(self):
        lvls = [
            {"lvl": 100.0, "day": "12-01", "dk": 1},
            {"lvl": 100.2, "day": "12-02", "dk": 2},  # within 0.35% -> outer RES wins (100.2)
            {"lvl": 105.0, "day": "12-03", "dk": 3},
            {"lvl": 95.0, "day": "12-04", "dk": 4},
            {"lvl": 94.8, "day": "12-01", "dk": 1},  # within 0.35% -> outer SUP wins (94.8)
        ]
        res = pick_clean_rays(lvls, 98.0, want_above=True)
        self.assertEqual([r["lvl"] for r in res], [100.2, 105.0])
        sup = pick_clean_rays(lvls, 98.0, want_above=False)
        self.assertEqual([s["lvl"] for s in sup], [94.8])
        # Intraday live wick below SUP must NOT drop it when side_px is last completed 1D close
        sup_wick = pick_clean_rays(lvls, 94.5, want_above=False, side_px=98.0)
        self.assertEqual([s["lvl"] for s in sup_wick], [94.8])


if __name__ == "__main__":
    unittest.main()

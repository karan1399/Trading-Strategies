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
    eval_30m_ray1d_basket,
    eval_30m_ray_rejection,
    eval_5m_bos_step,
    pick_clean_rays,
    posmed_z,
    update_shadow_position_5m,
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

    def _make_30m_candles(self, n: int = 35, *, t0: int = 1798380000, base_px: float = 7.55, last_hi=7.51, last_lo=7.42, last_cl=7.46, last_llq=50000.0, last_slq=100.0):
        out = []
        for i in range(n):
            ts = t0 + i * 1800
            is_last = i == (n - 1)
            out.append({
                "time": ts,
                "open": base_px - 0.02,
                "high": last_hi if is_last else (base_px + 0.05),
                "low": last_lo if is_last else (base_px - 0.05),
                "close": last_cl if is_last else base_px,
                "long_liq": last_llq if is_last else (1000.0 + (i % 5) * 100.0),
                "short_liq": last_slq if is_last else (1000.0 + (i % 5) * 100.0),
            })
        return out

    def test_eval_30m_ray_rejection_bidirectional(self):
        t0 = 1798380000
        candles = self._make_30m_candles(35, t0=t0, last_hi=7.509, last_lo=7.424, last_cl=7.460, last_llq=80000.0)
        last_open = t0 + 34 * 1800
        now_ts = float(last_open + 1900)  # immediately after last bar closes
        sup_rays = [{"lvl": 7.450, "day": "12-22", "dk": 1797897600}]
        res_rays = [{"lvl": 7.800, "day": "12-21", "dk": 1797811200}]

        # Long Watch armed on Support sweep + Long-Liq Z > 1.75
        out = eval_30m_ray_rejection(candles, res_rays, sup_rays, ema233_4h=7.90, now_ts=now_ts, lookback_closed_bars=1)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["side"], "LONG")
        self.assertEqual(out[0]["bos_lvl"], 7.509)
        self.assertEqual(out[0]["inv_lvl"], 7.424)
        self.assertGreater(out[0]["z_val"], 1.75)
        self.assertEqual(out[0]["edge_gate"], "WATCH_ONLY_LONG_NEG")

        # Short Watch armed on Resistance sweep + Short-Liq Z > 1.75 in BEAR -> EDGE_PASS
        candles_s = self._make_30m_candles(35, t0=t0, last_hi=7.805, last_lo=7.710, last_cl=7.760, last_llq=100.0, last_slq=90000.0)
        out_s = eval_30m_ray_rejection(candles_s, res_rays, sup_rays, ema233_4h=8.00, now_ts=now_ts, lookback_closed_bars=1)
        self.assertEqual(len(out_s), 1)
        self.assertEqual(out_s[0]["side"], "SHORT")
        self.assertEqual(out_s[0]["bos_lvl"], 7.710)
        self.assertEqual(out_s[0]["inv_lvl"], 7.805)
        self.assertEqual(out_s[0]["edge_gate"], "EDGE_PASS")

        # Low Liq Z must NOT arm watch
        candles_lowz = self._make_30m_candles(35, t0=t0, last_hi=7.509, last_lo=7.424, last_cl=7.460, last_llq=1100.0)
        self.assertEqual(eval_30m_ray_rejection(candles_lowz, res_rays, sup_rays, ema233_4h=7.90, now_ts=now_ts, lookback_closed_bars=1), [])

    def test_eval_5m_bos_step_confirm_invalidate_expire(self):
        close_ts = 1798444800
        watch = {
            "status": "ARMED",
            "side": "LONG",
            "close_ts": close_ts,
            "ttl_end_ts": close_ts + 24 * 300,
            "bos_lvl": 7.509,
            "inv_lvl": 7.424,
            "atr30": 0.04,
            "last_5m_ts": close_ts - 300,
        }
        # Bar 1 stays inside [inv, bos], Bar 2 closes > 7.509, Bar 3 open is entry (next 5m open)
        bars_confirm = [
            (close_ts, 7.46, 7.49, 7.44, 7.48, True),
            (close_ts + 300, 7.48, 7.53, 7.47, 7.52, True),
            (close_ts + 600, 7.52, 7.90, 7.51, 7.85, False),
        ]
        res = eval_5m_bos_step(watch, bars_confirm, now_ts=float(close_ts + 700))
        self.assertEqual(res["event"], "CONFIRMED")
        self.assertEqual(res["entry_px"], 7.52)
        self.assertAlmostEqual(res["sl_px"], 7.424 - 0.25 * 0.04, places=5)
        self.assertGreater(res["tp_px"], 7.52)

        # Invalidation on 5m close < inv_lvl
        bars_inv = [(close_ts, 7.45, 7.46, 7.40, 7.41, True)]
        self.assertEqual(eval_5m_bos_step(watch, bars_inv, now_ts=float(close_ts + 400))["event"], "INVALIDATED")

        # Expiration past 24 x 5m TTL
        bars_exp = [(close_ts + 24 * 300, 7.46, 7.48, 7.45, 7.47, True)]
        self.assertEqual(eval_5m_bos_step(watch, bars_exp, now_ts=float(close_ts + 25 * 300))["event"], "EXPIRED")

    def test_ray_tracker_bos5m_e2e_persistence(self):
        t0 = 1798380000
        candles = self._make_30m_candles(35, t0=t0, base_px=100.0, last_hi=101.0, last_lo=99.0, last_cl=100.0, last_llq=100.0, last_slq=80000.0)
        bar_close = t0 + 35 * 1800

        with tempfile.TemporaryDirectory() as td:
            eng = MagicMock()
            eng.status_payload.return_value = {
                "assets": [{"sym": "SOL", "price": 99.5, "ema233_4h": 105.0, "atr": 1.0}]
            }
            bos_p = Path(td) / "ray_bos5m_state.json"
            rt = RayTracker(eng, alerts_path=Path(td) / "alerts.json", bos5m_path=bos_p)
            rt._ready = True
            rt._rays = {
                "SOL": {
                    "last_dk": 1798243200,
                    "last_cl": 100.0,
                    "res": [{"lvl": 100.8, "day": "12-20", "dk": 1797724800, "tested": False}],
                    "sup": [],
                }
            }
            # Step 1: 30m Short Liq Sweep at Resistance -> arms SHORT 5M Watch
            evs1 = rt.evaluate_bos5m(
                candles_by_sym={"SOL": {"candles": candles, "ema233_4h": 105.0}},
                bars_5m_by_sym={},
                now_ts=float(bar_close + 60),
            )
            self.assertEqual(len(evs1), 1)
            self.assertEqual(evs1[0]["kind"], "WATCH_ARMED")
            self.assertEqual(evs1[0]["side"], "SHORT")
            self.assertEqual(evs1[0]["edge_gate"], "EDGE_PASS")
            self.assertEqual(len(rt.payload()["bos5m"]["watches"]), 1)

            # Step 2: 5m closes < bos_lvl (99.0) -> next 5m opens at 98.8 -> hits 3.0R TP!
            bars_5m = [
                (bar_close, 99.9, 100.1, 98.7, 98.8, True),          # confirm BOS < 99.0
                (bar_close + 300, 98.8, 98.9, 90.0, 91.0, True),    # entry 98.8, hits 3R TP
                (bar_close + 600, 91.0, 91.2, 90.9, 91.1, False),
            ]
            evs2 = rt.evaluate_bos5m(
                candles_by_sym={},
                bars_5m_by_sym={"SOL": bars_5m},
                now_ts=float(bar_close + 650),
            )
            self.assertEqual(evs2[-1]["kind"], "SHADOW_CLOSED")
            p = rt.payload()["bos5m"]
            self.assertEqual(p["armed_count"], 0)
            self.assertEqual(p["closed_count"], 1)
            self.assertEqual(p["closed_trades"][0]["exit_reason"], "TP")
            self.assertGreater(p["summary"]["edge_pass_r"], 2.5)

            # Reload from disk
            rt2 = RayTracker(eng, alerts_path=Path(td) / "alerts.json", bos5m_path=bos_p)
            self.assertEqual(len(rt2._bos_closed), 1)

    def test_eval_30m_ray1d_basket_sw3_and_reclaim(self):
        t0 = 1798380000
        # 1) Build 35 bars for REJ_30M_SW3: bar 32 sweeps RES 101.0 w/ Short-Liq Z > 1.75 (prior 3 lows >= 99.6), bar 33 closes < 99.6 in BEAR
        candles = self._make_30m_candles(34, t0=t0, base_px=100.0, last_hi=99.8, last_lo=99.0, last_cl=99.2, last_llq=100.0, last_slq=100.0)
        candles[32].update({"open": 100.2, "high": 101.2, "low": 99.8, "close": 100.1, "short_liq": 90000.0})
        res_rays = [{"lvl": 101.0, "day": "12-20", "dk": 1797724800}]
        now_ts = float(t0 + 34 * 1800 + 60)

        out = eval_30m_ray1d_basket("SOL", candles, res_rays, ema233_4h=105.0, now_ts=now_ts)
        self.assertEqual(len(out["confirmed"]), 1)
        c0 = out["confirmed"][0]
        self.assertEqual(c0["leg"], "REJ_30M_SW3")
        self.assertEqual(c0["side"], "short")
        self.assertGreater(c0["sl_px"], 101.2)
        self.assertLess(c0["tp_px"], 99.2)

        # BULL asset regime OR BTC BULL regime must suppress confirmation
        out_bull = eval_30m_ray1d_basket("SOL", candles, res_rays, ema233_4h=95.0, now_ts=now_ts)
        self.assertEqual(out_bull["confirmed"], [])
        out_btcbull = eval_30m_ray1d_basket("SOL", candles, res_rays, ema233_4h=105.0, btc_bear=False, now_ts=now_ts)
        self.assertEqual(out_btcbull["confirmed"], [])
        self.assertEqual(out_btcbull["watches"], [])  # retired bar returns 0 confirmed

        # 2) Build REC_30M_BRK: bar 28 breaches > 101.0 w/ Short-Liq Z > 1.75 (brk_lo=100.4, brk_hi=102.0), bar 30 reclaims < 101.0, bar 33 closes < 100.4
        c_rec = self._make_30m_candles(34, t0=t0, base_px=100.5, last_hi=100.6, last_lo=99.8, last_cl=100.0, last_llq=100.0, last_slq=100.0)
        c_rec[28].update({"open": 100.5, "high": 102.0, "low": 100.4, "close": 101.5, "short_liq": 95000.0})
        c_rec[30].update({"open": 101.4, "high": 101.5, "low": 100.6, "close": 100.7})
        out_rec = eval_30m_ray1d_basket("SOL", c_rec, res_rays, ema233_4h=105.0, now_ts=now_ts)
        self.assertEqual(len(out_rec["confirmed"]), 1)
        self.assertEqual(out_rec["confirmed"][0]["leg"], "REC_30M_BRK")
        self.assertGreater(out_rec["confirmed"][0]["sl_px"], 102.0)

    def test_dispatch_ray1d_basket_cap_and_isolation(self):
        import time as _t
        from coinglass_live_3058.store import CG3058Store
        from coinglass_live_3058.engine import CG3058Engine

        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "test3058.db"
            st = CG3058Store(db_path=db_p)
            eng = CG3058Engine(st)
            st.set_kv("delta_exec_enabled", True)
            st.set_kv("ray_day_exec_enabled", True)
            st.set_kv("sp_ema1597_exec_enabled", False)
            st.set_kv("sp_ema1597_only_mode", True)

            dispatched = []
            def fake_disp(sig_key, sym, delta_sym, cfm):
                dispatched.append((sig_key, sym, delta_sym, cfm["tp_r"]))
                st.open_trade(
                    signal_key=f"DELTA:{sig_key}", sym=sym, side="short", venue="DELTA", mode="LIVE",
                    entry_px=float(cfm["entry_px"]), sl_px=float(cfm["sl_px"]), tp_px=float(cfm["tp_px"]),
                    risk_usd=0.70, trail_phase="LIMIT_OPEN",
                )
            eng._dispatch_delta = fake_disp

            now_bar = (int(_t.time()) // 1800 - 1) * 1800
            sigs = [
                {"sym": s, "leg": "REJ_30M_SW3", "side": "short", "regime": "BEAR", "confirm_bar_ts": now_bar,
                 "sweep_bar_ts": now_bar - 1800, "age_bars": 1, "entry_px": 100.0, "sl_px": 102.0, "tp_px": 94.0,
                 "atr": 0.5, "ema233_4h": 110.0, "z_val": 2.4, "ray_lvl": 101.5}
                for s in ("BTC", "ETH", "SOL", "LINK", "AVAX")  # 5 valid signals -> max_open=4 caps 5th!
            ]
            # Wait: AVAX is not in BF 29 Delta list if absent; use ADA (present in Delta list)
            sigs[4]["sym"] = "ADA"
            eng.dispatch_ray1d_basket(sigs)
            # Only 4 live Delta trades dispatched due to RAY1D_LIVE_DELTA_MAX_CONC=4
            self.assertEqual(len(dispatched), 4)
            self.assertTrue(all(x[0].startswith("RAY1D:") and x[3] == 3.0 for x in dispatched))
            st.close()


if __name__ == "__main__":
    unittest.main()

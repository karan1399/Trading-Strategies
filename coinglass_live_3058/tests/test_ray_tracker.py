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
    aggregate_5m_to_15m,
    calc_rank_pct,
    compute_1d_naked_rays,
    eval_30m_liq_orb1230,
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
            {"lvl": 100.05, "day": "12-02", "dk": 2},  # within 0.10% -> outer RES wins (100.05)
            {"lvl": 100.25, "day": "12-05", "dk": 5}, # >0.10% apart -> kept separately
            {"lvl": 105.0, "day": "12-03", "dk": 3},
            {"lvl": 95.0, "day": "12-04", "dk": 4},
            {"lvl": 94.8, "day": "12-02", "dk": 2},   # >0.10% apart -> kept separately
            {"lvl": 94.75, "day": "12-01", "dk": 1},  # within 0.10% of 94.8 -> outer SUP wins (94.75)
        ]
        res = pick_clean_rays(lvls, 98.0, want_above=True)
        self.assertEqual([r["lvl"] for r in res], [100.05, 100.25, 105.0])
        sup = pick_clean_rays(lvls, 98.0, want_above=False)
        self.assertEqual([s["lvl"] for s in sup], [95.0, 94.75])
        # Intraday live wick below SUP must NOT drop it when side_px is last completed 1D close
        sup_wick = pick_clean_rays(lvls, 94.5, want_above=False, side_px=98.0)
        self.assertEqual([s["lvl"] for s in sup_wick], [95.0, 94.75])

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

            # Step 2: 5m closes < bos_lvl (99.0) -> next 5m opens at 98.8 -> reaches 3.59R low, locks STEP4R +2.50R!
            bars_5m = [
                (bar_close, 99.9, 100.1, 98.7, 98.8, True),          # confirm BOS < 99.0
                (bar_close + 300, 98.8, 98.9, 90.0, 91.0, True),    # entry 98.8, MFE 3.59R -> STEP4R LOCK_2.50R (92.675)
                (bar_close + 600, 91.0, 91.2, 90.9, 91.1, False),
            ]
            evs2 = rt.evaluate_bos5m(
                candles_by_sym={},
                bars_5m_by_sym={"SOL": bars_5m},
                now_ts=float(bar_close + 650),
            )
            self.assertEqual(evs2[-1]["kind"], "BOS_CONFIRMED")
            p_mid = rt.payload()["bos5m"]
            self.assertEqual(p_mid["open_count"], 1)
            self.assertEqual(p_mid["open_positions"][0]["trail_phase"], "LOCK_2.50R")
            exp_sl = round(float(p_mid["open_positions"][0]["entry_px"]) - 2.5 * float(p_mid["open_positions"][0]["risk_px"]), 8)
            self.assertAlmostEqual(float(p_mid["open_positions"][0]["sl_px"]), exp_sl, places=5)

            # Step 3: Subsequent 5m bar hits LOCK_2.50R trailing stop cleanly -> closes as TRAIL_LOCK (+2.50R)!
            bars_5m_exit = bars_5m[:2] + [
                (bar_close + 600, 91.0, 94.0, 90.9, 93.8, True),
            ]
            evs3 = rt.evaluate_bos5m(
                candles_by_sym={},
                bars_5m_by_sym={"SOL": bars_5m_exit},
                now_ts=float(bar_close + 950),
            )
            self.assertEqual(evs3[-1]["kind"], "SHADOW_CLOSED")
            p = rt.payload()["bos5m"]
            self.assertEqual(p["armed_count"], 0)
            self.assertEqual(p["closed_count"], 1)
            self.assertEqual(p["closed_trades"][0]["exit_reason"], "TRAIL_LOCK")
            self.assertAlmostEqual(float(p["closed_trades"][0]["r_mult"]), 2.5, places=3)
            self.assertAlmostEqual(float(p["summary"]["edge_pass_r"]), 2.5, places=2)

            # Reload from disk
            rt2 = RayTracker(eng, alerts_path=Path(td) / "alerts.json", bos5m_path=bos_p)
            self.assertEqual(len(rt2._bos_closed), 1)

    def test_eval_30m_ray1d_basket_f5_15m_reclaim_and_legacy_sw3(self):
        t0 = 1798380000
        # 1) Build 35 bars for legacy REJ_30M_SW3 (use_15m_bos=False, min_sl_pct=0.0)
        candles = self._make_30m_candles(34, t0=t0, base_px=100.0, last_hi=99.8, last_lo=99.0, last_cl=99.2, last_llq=100.0, last_slq=100.0)
        candles[32].update({"open": 100.2, "high": 101.2, "low": 99.8, "close": 100.1, "short_liq": 90000.0})
        res_rays = [{"lvl": 101.0, "day": "12-20", "dk": 1797724800}]
        now_ts = float(t0 + 34 * 1800 + 60)

        out = eval_30m_ray1d_basket("SOL", candles, res_rays, ema233_4h=105.0, now_ts=now_ts, min_sl_pct=0.0, tp_r=3.0, use_15m_bos=False)
        self.assertEqual(len(out["confirmed"]), 1)
        c0 = out["confirmed"][0]
        self.assertEqual(c0["leg"], "REJ_30M_SW3")
        self.assertGreater(c0["sl_px"], 101.2)

        # BULL asset regime OR BTC/ETH BULL regime must suppress confirmation
        self.assertEqual(eval_30m_ray1d_basket("SOL", candles, res_rays, ema233_4h=95.0, now_ts=now_ts, min_sl_pct=0.0, use_15m_bos=False)["confirmed"], [])
        self.assertEqual(eval_30m_ray1d_basket("SOL", candles, res_rays, ema233_4h=105.0, btc_bear=False, now_ts=now_ts, min_sl_pct=0.0, use_15m_bos=False)["confirmed"], [])
        self.assertEqual(eval_30m_ray1d_basket("SOL", candles, res_rays, ema233_4h=105.0, eth_bear=False, now_ts=now_ts, min_sl_pct=0.0, use_15m_bos=False)["confirmed"], [])

        # 2) Build F5 REJ_15M_BOS: bar 32 sweeps 101.0, 15m bars before sweep close have min low=99.8, latest 15m closes < 99.8
        sw_end = t0 + 33 * 1800
        bars_5m = []
        for k in range(15):
            ts5 = sw_end - (12 - k) * 300
            if k < 9:
                bars_5m.append((ts5, 100.3, 100.6, 99.8, 100.1, True))
            elif k < 12:
                bars_5m.append((ts5, 100.1, 100.2, 99.85, 100.0, True))
            else:
                bars_5m.append((ts5, 100.0, 100.0, 99.4, 99.5, True))
        b15 = aggregate_5m_to_15m(bars_5m, now_ts=float(sw_end + 1900))
        self.assertEqual(len(b15), 5)
        out_15 = eval_30m_ray1d_basket(
            "SOL", candles, res_rays, ema233_4h=105.0, btc_bear=True, eth_bear=True,
            bars_15m=b15, now_ts=float(sw_end + 1900),
        )
        self.assertEqual(len(out_15["confirmed"]), 1)
        self.assertEqual(out_15["confirmed"][0]["leg"], "REJ_15M_BOS")
        risk15 = out_15["confirmed"][0]["sl_px"] - out_15["confirmed"][0]["entry_px"]
        self.assertAlmostEqual(out_15["confirmed"][0]["entry_px"] - out_15["confirmed"][0]["tp_px"], 5.0 * risk15, places=4)
        self.assertEqual(
            eval_30m_ray1d_basket("SOL", candles, res_rays, ema233_4h=105.0, btc_bear=True, eth_bear=True, bars_15m=b15, now_ts=float(sw_end + 1900), min_sl_pct=0.05)["confirmed"],
            [],
        )

        # 3) Build REC_30M_BRK w/ 5.0R TP and >= 1.0% SL
        c_rec = self._make_30m_candles(34, t0=t0, base_px=100.5, last_hi=100.6, last_lo=99.8, last_cl=100.0, last_llq=100.0, last_slq=100.0)
        c_rec[28].update({"open": 100.5, "high": 102.0, "low": 100.4, "close": 101.5, "short_liq": 95000.0})
        c_rec[30].update({"open": 101.4, "high": 101.5, "low": 100.6, "close": 100.7})
        out_rec = eval_30m_ray1d_basket("SOL", c_rec, res_rays, ema233_4h=105.0, btc_bear=True, eth_bear=True, bars_15m=[], now_ts=now_ts)
        self.assertEqual(len(out_rec["confirmed"]), 1)
        self.assertEqual(out_rec["confirmed"][0]["leg"], "REC_30M_BRK")
        self.assertGreater(out_rec["confirmed"][0]["sl_px"], 102.0)

    def test_dispatch_ray1d_basket_cap_eth_gate_and_sl_floor(self):
        import time as _t
        from coinglass_live_3058.store import CG3058Store, compute_chand_trail
        from coinglass_live_3058.engine import CG3058Engine

        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "test3058.db"
            st = CG3058Store(db_path=db_p)
            try:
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

                now_bar = (int(_t.time()) // 900 - 1) * 900
                b_t = (now_bar // 1800) * 1800
                eng._caches["BTC"] = {"candles": [{"time": b_t - 3600, "close": 90.0}, {"time": b_t - 1800, "close": 90.0}, {"time": b_t, "close": 90.0}], "h4_ts": [b_t - 3600], "h4_ema": [100.0]}
                eng._caches["ETH"] = {"candles": [{"time": b_t - 3600, "close": 90.0}, {"time": b_t - 1800, "close": 90.0}, {"time": b_t, "close": 90.0}], "h4_ts": [b_t - 3600], "h4_ema": [100.0]}

                # ETH >= 4H EMA233 must veto cleanly
                for c in eng._caches["ETH"]["candles"]:
                    c["close"] = 105.0
                sigs_one = [{"sym": "SOL", "leg": "REJ_15M_BOS", "side": "short", "regime": "BEAR", "confirm_bar_ts": now_bar,
                             "sweep_bar_ts": now_bar - 900, "age_bars": 1, "entry_px": 100.0, "sl_px": 102.0, "tp_px": 90.0,
                             "atr": 0.5, "ema233_4h": 110.0, "z_val": 2.4, "ray_lvl": 101.5}]
                eng.dispatch_ray1d_basket(sigs_one)
                self.assertEqual(len(dispatched), 0)

                # Restore ETH < 4H EMA233; tight stop (< 1%) must veto; valid signals capped at 6 (RAY1D_LIVE_DELTA_MAX_CONC)
                for c in eng._caches["ETH"]["candles"]:
                    c["close"] = 90.0
                sigs = [
                    {"sym": s, "leg": "REJ_15M_BOS", "side": "short", "regime": "BEAR", "confirm_bar_ts": now_bar,
                     "sweep_bar_ts": now_bar - 900, "age_bars": 1, "entry_px": 100.0, "sl_px": (100.5 if s == "XRP" else 102.0),
                     "tp_px": 90.0, "atr": 0.5, "ema233_4h": 110.0, "z_val": 2.4, "ray_lvl": 101.5}
                    for s in ("BTC", "ETH", "SOL", "LINK", "XRP", "ADA", "DOGE", "LTC")
                ]
                eng.dispatch_ray1d_basket(sigs)
                self.assertEqual(len(dispatched), 6)
                self.assertNotIn("XRP", [x[1] for x in dispatched])
                self.assertTrue(all(x[0].startswith("RAY1D:") and x[3] == 5.0 for x in dispatched))

                nsl, mr, ph, imp = compute_chand_trail(
                    side="short", entry_px=100.0, sl_orig=102.0, sl_cur=102.0,
                    fav_px=95.0, atr=0.8, max_r_seen=0.0, cur_px=95.5,
                    mult=2.5, start_r=2.0, floor_r=0.50, pre_rungs=(),
                )
                self.assertTrue(imp)
                self.assertEqual(nsl, 97.0)
            finally:
                st.close()

    def test_d60_expansion_global_cap_twin_and_dry_ray1d_perf(self):
        from coinglass_live_3058.store import CG3058Store
        from coinglass_live_3058.engine import (
            CG3058Engine, DELTA_GLOBAL_MAX_CONC, DELTA_TOP60_EXTRA_SYMS, factor_twin_siblings,
        )

        self.assertEqual(DELTA_GLOBAL_MAX_CONC, 8)
        self.assertEqual(len(DELTA_TOP60_EXTRA_SYMS), 37)
        self.assertEqual(set(factor_twin_siblings("PAXG")), {"XAU", "XAUT"})

        with tempfile.TemporaryDirectory() as td:
            st = CG3058Store(db_path=Path(td) / "d60.db")
            try:
                eng = CG3058Engine(st)
                syms = {a["sym"] for a in eng.assets}
                self.assertGreaterEqual(len(syms), 76)
                for req_sym in ("AVAX", "HYPE", "1000PEPE", "PAXG", "XAUT"):
                    self.assertIn(req_sym, syms)
                    self.assertEqual(eng._meta_by_sym[req_sym]["delta_sym"], f"{req_sym}USD")

                # Open 8 mock at-risk LIVE DELTA trades across distinct symbols -> 9th blocked cleanly at global at-risk cap
                for i, s in enumerate(("BTC", "ETH", "SOL", "AVAX", "HYPE", "LINK", "XRP", "DOGE")):
                    st.open_trade(
                        signal_key=f"RAY1D:REJ_15M_BOS:{s}:short:{1000+i}",
                        sym=s, side="short", venue="DELTA", mode="LIVE",
                        entry_px=100.0, sl_px=102.0, tp_px=90.0, risk_usd=0.65,
                    )
                st.set_kv("delta_exec_enabled", True)
                st.set_kv("sp_ema1597_exec_enabled", True)
                eng._dispatch_delta("SP_EMA1597:ADA:short:2000", "ADA", "ADAUSD", {"side": "short", "entry_px": 1.0, "sl_px": 1.05, "tp_px": 0.6, "atr": 0.02})
                logs = st.recent_logs(20)
                self.assertTrue(any(l["event_type"] == "DELTA_GLOBAL_CAP" and l["sym"] == "ADA" for l in logs))

                # Trailing BTC's stop to BE/profit (+0.35R lock) releases an at-risk slot!
                with st._lock:
                    st._conn.execute("UPDATE trades SET sl_cur=99.3, trail_phase='LOCK_0.35R' WHERE sym='BTC' AND venue='DELTA'")
                    st._conn.commit()
                open_delta = st.get_open_live_trades(venue="DELTA")
                self.assertEqual(sum(1 for r in open_delta if eng._is_delta_trade_at_risk(r)), 7)

                # DRY_RAY1D must be present in snapshot_strategy_perf()
                st.open_trade(
                    signal_key="RAY1D:REJ_15M_BOS:XRP:short:3000",
                    sym="XRP", side="short", venue="RAY1D_DRY", mode="DRY",
                    entry_px=2.0, sl_px=2.04, tp_px=1.80, risk_usd=15.0,
                )
                perf = st.snapshot_strategy_perf()
                self.assertIn("DRY_RAY1D", perf["lanes"])
                self.assertEqual(perf["lanes"]["DRY_RAY1D"]["open_cnt"], 1)
            finally:
                st.close()

    def test_bos5m_and_ray1d_shift_watch_to_latest_liq_candle(self):
        from coinglass_live_3058.engine import CG3058Engine
        from coinglass_live_3058.store import CG3058Store

        t0 = 1798380000
        # 3 back-to-back long liquidation candles rejecting support ray 100.0 (bars 31, 32, 33)
        candles = self._make_30m_candles(34, t0=t0, base_px=101.0, last_hi=101.4, last_lo=99.8, last_cl=100.6, last_llq=95000.0, last_slq=100.0)
        candles[31].update({"open": 102.0, "high": 102.8, "low": 99.9, "close": 100.4, "long_liq": 80000.0})
        candles[32].update({"open": 101.5, "high": 102.2, "low": 99.85, "close": 100.3, "long_liq": 85000.0})
        candles[33].update({"open": 100.8, "high": 101.4, "low": 99.7, "close": 100.6, "long_liq": 95000.0})
        now_ts = float(t0 + 34 * 1800 + 60)

        with tempfile.TemporaryDirectory() as td:
            st = CG3058Store(db_path=Path(td) / "shift.db")
            eng = CG3058Engine(st, summary_path=Path(td) / "none.json")
            rt = RayTracker(eng, alerts_path=Path(td) / "a.json", bos5m_path=Path(td) / "b.json")
            rt._rays = {"FIL": {"res": [], "sup": [{"lvl": 100.0, "day": "12-20", "dk": 1797724800}], "last_close": 100.6}}
            rt.evaluate_bos5m(
                candles_by_sym={"FIL": {"candles": candles, "ema233_4h": 95.0}},
                bars_5m_by_sym={},
                now_ts=now_ts,
            )
            w = rt._bos_watches.get("FIL:LONG")
            self.assertIsNotNone(w)
            self.assertEqual(int(w["bar_ts"]), int(candles[33]["time"]))
            self.assertAlmostEqual(float(w["bos_lvl"]), 101.4, places=6)
            self.assertAlmostEqual(float(w["inv_lvl"]), 99.7, places=6)
            st.close()

        # Also verify REJ_15M_BOS shifts watch sweep_ts to consecutive latest sweep on same ray
        c_short = self._make_30m_candles(34, t0=t0, base_px=99.0, last_hi=101.1, last_lo=99.6, last_cl=100.2, last_llq=100.0, last_slq=92000.0)
        c_short[32].update({"open": 100.2, "high": 101.4, "low": 99.8, "close": 100.3, "short_liq": 88000.0})
        res_rays = [{"lvl": 101.0, "day": "12-20", "dk": 1797724800}]
        sw33_end = t0 + 34 * 1800
        bars_5m = []
        for k in range(15):
            ts5 = sw33_end - (12 - k) * 300
            if k < 9:
                bars_5m.append((ts5, 100.4, 100.7, 99.9, 100.2, True))
            elif k < 12:
                bars_5m.append((ts5, 100.2, 100.3, 99.95, 100.1, True))
            else:
                bars_5m.append((ts5, 100.0, 100.0, 99.4, 99.5, True))
        b15 = aggregate_5m_to_15m(bars_5m, now_ts=float(sw33_end + 1900))
        out_s = eval_30m_ray1d_basket(
            "SOL", c_short, res_rays, ema233_4h=105.0, btc_bear=True, eth_bear=True,
            bars_15m=b15, now_ts=float(sw33_end + 1900),
        )
        self.assertEqual(len(out_s["confirmed"]), 1)
        self.assertEqual(int(out_s["confirmed"][0]["sweep_bar_ts"]), int(c_short[33]["time"]))

    def test_ray1d_f6_sync2_persistence_climax_and_delta_e2e(self):
        import types
        import time as _time
        from unittest.mock import patch
        from coinglass_live_3058.engine import CG3058Engine
        from coinglass_live_3058.store import CG3058Store
        from liquidation_terminal.engine import delta_z2_executor as dz2

        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "cg3058.db"
            st = CG3058Store(db_p)
            try:
                st.set_kv("ray_day_exec_enabled", True)
                st.set_kv("delta_exec_enabled", True)
                st.set_kv("enforce_risk_caps", False)

                now_i = int(_time.time())
                cur_30m = (now_i // 1800) * 1800
                cur_15m = (now_i // 900) * 900
                t1 = cur_15m - 900 - 3600
                t2 = cur_15m - 900 - 1800
                t3 = cur_15m - 900  # latest closed 15m bar (< 900s past close regardless of wall clock)

                def _seed_eng() -> CG3058Engine:
                    e = CG3058Engine(st)
                    for ref in ("BTC", "ETH"):
                        e._caches[ref] = {
                            "candles": [
                                {"time": cur_30m - 9000, "close": 90.0},
                                {"time": cur_30m - 7200, "close": 90.0},
                                {"time": cur_30m - 5400, "close": 90.0},
                                {"time": cur_30m - 3600, "close": 90.0},
                                {"time": cur_30m - 1800, "close": 90.0},
                            ],
                            "h4_ts": [cur_30m - 28800, cur_30m - 14400],
                            "h4_ema": [100.0, 100.0],
                        }
                    # Seed 25 SOL 30m bars with CLIMAX + BEAR_DELTA on sweep_ts = t3 - 1800
                    sweep_sol = t3 - 1800
                    cs_sol = []
                    for k in range(25):
                        ts_k = sweep_sol - (22 - k) * 1800
                        qv = 1_000_000.0
                        fd = 100_000.0
                        if ts_k == sweep_sol:
                            qv = 3_000_000.0  # 3.0x >= 1.50 climax
                            fd = -900_000.0   # bear delta < 0
                        cs_sol.append({"time": ts_k, "open": 100.0, "high": 101.0, "low": 98.5, "close": 100.0, "qvol": qv, "fut_delta_usd": fd})
                    e._caches["SOL"] = {"candles": cs_sol}
                    return e

                eng1 = _seed_eng()
                # Step 1: Dispatch 1 signal (ADA) then 2nd (LINK) -> both below SYNC>=2 -> RAY1D_SYNC_WAIT, persisted in DB
                s_ada = {"sym": "ADA", "leg": "REJ_15M_BOS", "side": "short", "regime": "BEAR", "confirm_bar_ts": t1, "sweep_bar_ts": t1 - 900, "entry_px": 0.50, "sl_px": 0.515, "tp_px": 0.425, "atr": 0.008, "z_val": 3.1}
                s_link = {"sym": "LINK", "leg": "REJ_15M_BOS", "side": "short", "regime": "BEAR", "confirm_bar_ts": t2, "sweep_bar_ts": t2 - 900, "entry_px": 10.0, "sl_px": 10.3, "tp_px": 8.5, "atr": 0.15, "z_val": 2.9}
                self.assertEqual(eng1.dispatch_ray1d_basket([s_ada]), [])
                self.assertEqual(eng1.dispatch_ray1d_basket([s_link]), [])
                self.assertEqual(st.count_open_ray1d(), 0)
                self.assertEqual(st.recent_ray1d_signal_syms(t3 - 14400, t3), {"ADA", "LINK"})

                # Step 2: Simulate daemon restart (new engine instance reads SQLite signals) + fire 3rd signal (SOL w/ CLIMAX) -> SYNC=2 passes!
                eng2 = _seed_eng()
                post_calls: list[tuple[str, str, dict]] = []

                class _FakeDeltaClient:
                    def __init__(self, k: str, sec: str):
                        pass

                    def get_public(self, path: str):
                        if path == "/v2/products":
                            return {
                                "success": True,
                                "result": [
                                    {"id": 27, "symbol": "SOLUSD", "contract_value": "0.1", "tick_size": "0.01", "impact_size": 100, "trading_status": "operational", "state": "live"},
                                ],
                            }
                        if path == "/v2/tickers/SOLUSD":
                            return {"success": True, "result": {"quotes": {"best_bid": "99.95", "best_ask": "100.05"}}}
                        return {"success": False}

                    def request(self, method: str, path: str, query=None, body_obj=None):
                        if method == "GET" and path == "/v2/positions/margined":
                            return {"success": True, "result": []}
                        if method == "GET" and path == "/v2/orders":
                            return {"success": True, "result": []}
                        if method == "GET" and path == "/v2/wallet/balances":
                            return {"success": True, "result": [{"asset_symbol": "USD", "balance": "100.0", "available_balance": "90.0"}]}
                        if method == "POST":
                            post_calls.append((method, path, body_obj or {}))
                            if "/orders/leverage" in path:
                                return {"success": True, "result": {"leverage": (body_obj or {}).get("leverage")}}
                            if path == "/v2/orders":
                                return {"success": True, "result": {"id": 880123}}
                        return {"success": False}

                real_d_mod = dz2.load_delta_pa_helpers()
                s_sol = {"sym": "SOL", "leg": "REJ_15M_BOS", "side": "short", "regime": "BEAR", "confirm_bar_ts": t3, "sweep_bar_ts": t3 - 1800, "entry_px": 100.0, "sl_px": 102.0, "tp_px": 90.0, "atr": 0.8, "z_val": 4.2, "age_bars": 2}
                with patch.object(real_d_mod, "load_env_config", lambda: {"DELTA_API_KEY": "test-k", "DELTA_API_SECRET": "test-s"}), \
                     patch.object(real_d_mod, "DeltaClient", _FakeDeltaClient), \
                     patch("coinglass_live_3058.engine._sync_delta_state_3057"):
                    disp = eng2.dispatch_ray1d_basket([s_sol])

                self.assertEqual(len(disp), 1)
                self.assertIn("RAY1D:REJ_15M_BOS:SOL:short:", disp[0])
                self.assertEqual(st.count_open_ray1d(), 1)
                dry_rows = [r for r in st.snapshot_signals_trades(limit=20)["trades"] if r["venue"] == "RAY1D_DRY"]
                self.assertEqual(len(dry_rows), 1)
                self.assertAlmostEqual(float(dry_rows[0]["risk_usd"]), round(15.0 * 1.25, 2), places=2)
                self.assertIn("CLIMAX125", str(dry_rows[0]["filter_tags"] or ""))
                self.assertIn("SYNC2", str(dry_rows[0]["filter_tags"] or ""))

                # Verify real POST calls sent to Delta API with post_only bracket
                lev_posts = [c for c in post_calls if "/orders/leverage" in c[1]]
                ord_posts = [c for c in post_calls if c[1] == "/v2/orders"]
                self.assertEqual(len(lev_posts), 1)
                self.assertEqual(len(ord_posts), 1)
                ord_payload = ord_posts[0][2]
                self.assertEqual(ord_payload["product_symbol"], "SOLUSD")
                self.assertEqual(ord_payload["side"], "sell")
                self.assertTrue(bool(ord_payload.get("post_only")))
                self.assertGreater(float(ord_payload["bracket_stop_loss_price"]), float(ord_payload["limit_price"]))
                self.assertLess(float(ord_payload["bracket_take_profit_price"]), float(ord_payload["limit_price"]))
                live_delta = st.get_open_live_trades(venue="DELTA")
                self.assertEqual(len(live_delta), 1)
                self.assertAlmostEqual(float(live_delta[0]["size_mult"]), 1.25, places=2)

                # Confirm DRY open no longer blocks live Delta on another asset (or if DELTA missed earlier fill)
                from coinglass_live_3058.engine import _confirm_bar_sec
                self.assertEqual(_confirm_bar_sec({"confirm_tf": "15m"}), 900)
                self.assertEqual(_confirm_bar_sec({"bos_tf": "15m"}), 900)
                st.open_trade(
                    signal_key="RAY1D:REJ_15M_BOS:XRP:short:999",
                    sym="XRP", side="short", venue="RAY1D_DRY", mode="DRY",
                    entry_px=0.80, sl_px=0.82, tp_px=0.70, risk_usd=15.0,
                )
                class _FakeDeltaClientXRP(_FakeDeltaClient):
                    def get_public(self, path: str):
                        if path == "/v2/products":
                            return {
                                "success": True,
                                "result": [
                                    {"id": 27, "symbol": "SOLUSD", "contract_value": "0.1", "tick_size": "0.01", "impact_size": 100, "trading_status": "operational", "state": "live"},
                                    {"id": 28, "symbol": "XRPUSD", "contract_value": "1", "tick_size": "0.0001", "impact_size": 100, "trading_status": "operational", "state": "live"},
                                ],
                            }
                        if path == "/v2/tickers/XRPUSD":
                            return {"success": True, "result": {"quotes": {"best_bid": "0.7995", "best_ask": "0.8005"}}}
                        return super().get_public(path)

                eng2._delta_prod_cache.clear()
                s_xrp = {"sym": "XRP", "leg": "REJ_15M_BOS", "side": "short", "regime": "BEAR", "confirm_bar_ts": t3, "sweep_bar_ts": t3 - 1800, "entry_px": 0.80, "sl_px": 0.82, "tp_px": 0.70, "atr": 0.005, "z_val": 3.2, "age_bars": 1}
                with patch.object(real_d_mod, "load_env_config", lambda: {"DELTA_API_KEY": "test-k", "DELTA_API_SECRET": "test-s"}), \
                     patch.object(real_d_mod, "DeltaClient", _FakeDeltaClientXRP), \
                     patch("coinglass_live_3058.engine._sync_delta_state_3057"):
                    disp_x = eng2.dispatch_ray1d_basket([s_xrp])
                self.assertEqual(len(disp_x), 1)
                self.assertEqual(len(st.get_open_live_trades(venue="DELTA")), 2)
                self.assertTrue(bool(eng2.status_payload().get("ray_day_exec_enabled")))
                self.assertEqual(st.snapshot_strategy_perf()["lanes"]["DRY_RAY1D"]["label"], "0 · 1D-Ray F6_SYNC2 Bear")
            finally:
                st.close()

    def test_orb1230_eval_watch_shift_and_shadow_dry_dispatch_trail(self):
        import time as _time
        from coinglass_live_3058.engine import CG3058Engine
        from coinglass_live_3058.store import CG3058Store

        base_30m = 1796000000 - (1796000000 % 1800)
        candles = []
        for i in range(40):
            ts = base_30m + i * 1800
            c = {"time": ts, "open": 100.0, "high": 100.6, "low": 99.4, "close": 100.1, "long_liq": 10_000.0 + (i % 3) * 1_000.0, "short_liq": 10_000.0 + (i % 3) * 1_000.0}
            candles.append(c)
        # Bar 34: 1st Z>1.75 long_liq touching SUP ray 99.0; Bar 35: consecutive Z>1.75 long_liq touching same SUP ray -> watch shifts to bar 35
        candles[34] = {"time": base_30m + 34 * 1800, "open": 99.6, "high": 100.2, "low": 98.7, "close": 99.3, "long_liq": 400_000.0, "short_liq": 5_000.0}
        candles[35] = {"time": base_30m + 35 * 1800, "open": 99.3, "high": 99.8, "low": 98.4, "close": 99.1, "long_liq": 650_000.0, "short_liq": 5_000.0}
        # Bar 36: closed 30m break above shifted bar 35 orb_hi (99.8) -> Long confirmation
        candles[36] = {"time": base_30m + 36 * 1800, "open": 99.2, "high": 100.5, "low": 99.1, "close": 100.4, "long_liq": 8_000.0, "short_liq": 8_000.0}
        sup_rays = [{"dk": base_30m - 86400, "day": "2026-12-27", "lvl": 99.0, "kind": "SUP"}]
        res_rays = [{"dk": base_30m - 2 * 86400, "day": "2026-12-26", "lvl": 104.0, "kind": "RES"}]

        out_l = eval_30m_liq_orb1230(
            "SOL", candles[:37], res_rays, sup_rays,
            ema233_4h=105.0, now_ts=base_30m + 37 * 1800 + 60,
        )
        self.assertEqual(len(out_l["confirmed"]), 1)
        sig_l = out_l["confirmed"][0]
        self.assertEqual(sig_l["side"], "long")
        self.assertEqual(int(sig_l["sweep_bar_ts"]), int(candles[35]["time"]))
        self.assertEqual(sig_l["edge_tag"], "WATCH_SHADOW_NEG")
        self.assertAlmostEqual(float(sig_l["tp_r"]), 8.0, places=2)

        with tempfile.TemporaryDirectory() as td:
            st = CG3058Store(Path(td) / "cg3058.db")
            try:
                st.set_kv("delta_exec_enabled", True)
                st.set_kv("ray_day_exec_enabled", True)
                eng = CG3058Engine(st)
                sig_s = {
                    "sym": "ADA", "side": "short", "regime": "BEAR", "edge_tag": "POS_SHADOW",
                    "liq_dir": "LLQ", "touched_kind": "RES",
                    "confirm_bar_ts": int(candles[36]["time"]), "sweep_bar_ts": int(candles[35]["time"]),
                    "entry_px": 100.0, "sl_px": 102.0, "tp_px": 84.0, "atr": 0.5, "z_val": 3.0,
                }
                sig_sl1 = {
                    "sym": "XRP", "side": "short", "regime": "BEAR", "edge_tag": "WATCH_SHADOW_SL1",
                    "liq_dir": "LLQ", "touched_kind": "RES",
                    "confirm_bar_ts": int(candles[36]["time"]), "sweep_bar_ts": int(candles[35]["time"]),
                    "entry_px": 100.0, "sl_px": 100.5, "tp_px": 96.0, "atr": 0.1, "z_val": 3.0,
                }
                # Only POS_SHADOW (Short-in-Bear + SL >= 1.0%) opens DRY paper; Longs and sub-1% SLs stay Watch-Only
                disp = eng.dispatch_orb1230_basket([sig_l, sig_sl1, sig_s])
                self.assertEqual(len(disp), 1)
                self.assertEqual(st.count_open_orb1230(), 1)
                # Strictly shadow dry only: zero DELTA or MT5 live trades created
                self.assertEqual(len(st.get_open_live_trades()), 0)
                perf = st.snapshot_strategy_perf()
                self.assertIn("DRY_ORB1230", perf["lanes"])
                self.assertEqual(perf["lanes"]["DRY_ORB1230"]["open_cnt"], 1)

                # Test CHAND 2.5x ATR @ +2.0R (floor +0.50R) on ADA SHORT (entry=100, sl=102 => 1R=2.0):
                # At +1.30R (low=97.4), no early 1.0R BE choke; stays INITIAL (sl=102.0).
                st.update_open_trades_step3({"ADA": {"close": 97.5, "high": 99.8, "low": 97.4, "atr": 2.0}}, now_ts=int(_time.time()) + 60)
                ada_open = [r for r in st.snapshot_signals_trades(limit=20)["trades"] if r["sym"] == "ADA" and r["venue"] == "ORB1230_DRY"]
                self.assertEqual(len(ada_open), 1)
                self.assertEqual(ada_open[0]["trail_phase"], "INITIAL")
                self.assertAlmostEqual(float(ada_open[0]["sl_cur"]), 102.0, places=4)

                # At +2.25R (low=95.5) with atr=2.0 (95.5 + 2.5*2.0 = 100.5 -> clamped to +0.50R floor = 99.0)
                st.update_open_trades_step3({"ADA": {"close": 96.0, "high": 97.5, "low": 95.5, "atr": 2.0}}, now_ts=int(_time.time()) + 120)
                ada_open = [r for r in st.snapshot_signals_trades(limit=20)["trades"] if r["sym"] == "ADA" and r["venue"] == "ORB1230_DRY"]
                self.assertEqual(ada_open[0]["trail_phase"], "LOCK_0.50R")
                self.assertAlmostEqual(float(ada_open[0]["sl_cur"]), 99.0, places=4)
            finally:
                st.close()

    def test_ray1d_codex_fixes_d60_allowlist_mixed_tf_sync_climax_and_exchange_cap(self):
        import types
        import time as _time
        from unittest.mock import patch
        from coinglass_live_3058.engine import CG3058Engine, RAY1D_D60_SYMS
        from coinglass_live_3058.store import CG3058Store
        from liquidation_terminal.engine import delta_z2_executor as dz2

        for extra in ("LDO", "POL", "RUNE", "STX"):
            self.assertNotIn(extra, RAY1D_D60_SYMS)
        self.assertEqual(len(RAY1D_D60_SYMS), 60)

        with tempfile.TemporaryDirectory() as td:
            st = CG3058Store(Path(td) / "cg_codex.db")
            try:
                st.set_kv("ray_day_exec_enabled", True)
                st.set_kv("delta_exec_enabled", True)
                st.set_kv("enforce_risk_caps", False)
                eng = CG3058Engine(st)
                now_i = int(_time.time())
                cur_30m = (now_i // 1800) * 1800
                t0 = cur_30m - 1800  # 1800s ago; t0+900 is in past, t0+1800 <= now_i
                t_future = cur_30m + 1800  # unfinished bar!
                for ref in ("BTC", "ETH"):
                    eng._caches[ref] = {
                        "candles": [{"time": cur_30m - k * 1800, "close": 90.0} for k in (6, 5, 4, 3, 2, 1)],
                        "h4_ts": [cur_30m - 28800, cur_30m - 14400],
                        "h4_ema": [100.0, 100.0],
                    }

                # 1) Unlisted D60 symbol LDO & unfinished future signal must be rejected cleanly
                s_ldo = {"sym": "LDO", "leg": "REJ_15M_BOS", "side": "short", "regime": "BEAR", "confirm_bar_ts": t0, "sweep_bar_ts": t0 - 1800, "entry_px": 1.0, "sl_px": 1.03, "tp_px": 0.85, "atr": 0.01, "z_val": 3.0}
                s_fut = {"sym": "ADA", "leg": "REJ_15M_BOS", "side": "short", "regime": "BEAR", "confirm_bar_ts": t_future, "sweep_bar_ts": t_future - 1800, "entry_px": 0.5, "sl_px": 0.515, "tp_px": 0.425, "atr": 0.008, "z_val": 3.0}
                self.assertEqual(eng.dispatch_ray1d_basket([s_ldo, s_fut]), [])
                self.assertEqual(st.count_open_ray1d(), 0)

                # 2) Mixed-timeframe lookahead guard:
                #    15m REJ on ADA opened at t_mix (known_at = t_mix + 900) + two 30m REC on LINK & XRP opened at t_mix (known_at = t_mix + 1800).
                #    ADA MUST stay in RAY1D_SYNC_WAIT (known_at t_mix+900 < t_mix+1800)!
                t_mix = cur_30m - 3600
                s_15_early = {"sym": "ADA", "leg": "REJ_15M_BOS", "side": "short", "regime": "BEAR", "confirm_bar_ts": t_mix, "sweep_bar_ts": t_mix - 1800, "entry_px": 0.5, "sl_px": 0.515, "tp_px": 0.425, "atr": 0.008, "z_val": 3.0}
                s_30_rec1 = {"sym": "LINK", "leg": "REC_30M_BRK", "side": "short", "regime": "BEAR", "confirm_bar_ts": t_mix, "sweep_bar_ts": t_mix - 3600, "entry_px": 10.0, "sl_px": 10.3, "tp_px": 8.5, "atr": 0.15, "z_val": 3.0}
                s_30_rec2 = {"sym": "XRP", "leg": "REC_30M_BRK", "side": "short", "regime": "BEAR", "confirm_bar_ts": t_mix, "sweep_bar_ts": t_mix - 3600, "entry_px": 0.80, "sl_px": 0.824, "tp_px": 0.68, "atr": 0.01, "z_val": 3.0}
                eng.dispatch_ray1d_basket([s_15_early, s_30_rec1, s_30_rec2])
                open_dry_syms = {r["sym"] for r in st.snapshot_signals_trades(limit=20)["trades"] if r["venue"] == "RAY1D_DRY"}
                self.assertNotIn("ADA", open_dry_syms)
                self.assertIn("LINK", open_dry_syms)
                self.assertIn("XRP", open_dry_syms)

                # 3) Confirmation-bar CLIMAX parity: sweep bar had low qvol, confirmation bar (t0) spiked >= 1.5x 24h mean w/ bear delta
                cs_sol = []
                for k in range(25):
                    ts_k = (t0 - 1800) - (22 - k) * 1800
                    qv, fd = 1_000_000.0, 100_000.0
                    if ts_k == t0:
                        qv, fd = 2_800_000.0, -700_000.0
                    cs_sol.append({"time": ts_k, "open": 100.0, "high": 101.0, "low": 98.5, "close": 100.0, "qvol": qv, "fut_delta_usd": fd})
                eng._caches["SOL"] = {"candles": cs_sol}
                cl_ok, vrel, fdr = eng._confirm_climax_bear_delta("SOL", t0 + 1800)
                self.assertTrue(cl_ok)
                self.assertGreaterEqual(float(vrel or 0.0), 1.50)
                self.assertLess(float(fdr or 0.0), 0.0)

                # 4) Exchange-truth global slot cap: 3 DB DELTA trades + 5 unmanaged exchange positions = 8 -> blocks SOLUSD!
                for sym_db in ("DOGE", "SUI", "ARB"):
                    st.open_trade(
                        signal_key=f"DELTA:SP:{sym_db}:short:100", sym=sym_db, side="short", venue="DELTA", mode="LIVE",
                        entry_px=1.0, sl_px=1.05, tp_px=0.80, risk_usd=0.70,
                    )
                real_d_mod = dz2.load_delta_pa_helpers()

                class _FakeExCap:
                    def __init__(self, k, s):
                        pass

                    def get_public(self, path):
                        if path == "/v2/products":
                            return {"success": True, "result": [{"id": 27, "symbol": "SOLUSD", "contract_value": "1", "tick_size": "0.01", "trading_status": "operational"}]}
                        return {"success": False}

                    def request(self, m, path, query=None, body_obj=None):
                        if m == "GET" and path == "/v2/positions/margined":
                            return {
                                "success": True,
                                "result": [
                                    {"product_symbol": "SOLUSD", "size": 0},
                                    {"product_symbol": "BTCUSD", "size": 1},
                                    {"product_symbol": "ETHUSD", "size": -2},
                                    {"product_symbol": "ADAUSD", "size": 10},
                                    {"product_symbol": "XRPUSD", "size": -5},
                                    {"product_symbol": "LINKUSD", "size": 3},
                                ],
                            }
                        if m == "GET" and path == "/v2/orders":
                            return {"success": True, "result": []}
                        return {"success": False}

                with patch.object(real_d_mod, "load_env_config", lambda: {"DELTA_API_KEY": "k", "DELTA_API_SECRET": "s"}), \
                     patch.object(real_d_mod, "DeltaClient", _FakeExCap):
                    eng._dispatch_delta(
                        "RAY1D:REJ_15M_BOS:SOL:short:999", "SOL", "SOLUSD",
                        {"side": "short", "entry_px": 59.0, "sl_px": 60.2, "tp_px": 53.0, "atr": 0.5, "confirm_bar_ts": t0, "confirm_tf": "15m", "tp_r": 5.0},
                    )
                # Still only 3 DB DELTA trades (SOLUSD blocked by exchange+DB global cap 8/8)
                self.assertEqual(len(st.get_open_live_trades(venue="DELTA")), 3)
                self.assertTrue(any(e["event_type"] == "DELTA_GLOBAL_CAP" for e in st.recent_logs(5)))
            finally:
                st.close()

    def test_rebuild_rays_merges_live_engine_30m_candles(self):
        import pickle
        import threading
        import time
        from datetime import datetime, timezone
        from unittest.mock import patch
        now_i = int(time.time())
        now_dk = now_i - (now_i % 86400)
        day_m2 = now_dk - 2 * 86400
        day_m1 = now_dk - 86400

        # Build 15 prior days of 4H bars stopping on an incomplete 5-bar day_m2
        c4_ts, c4_hi, c4_lo, c4_cl, c4_llq, c4_slq = [], [], [], [], [], []
        start_dk = now_dk - 16 * 86400
        px = 100.0
        for d_off in range(14):
            dk = start_dk + d_off * 86400
            n_bars = 5 if dk == day_m2 else 6
            for b in range(n_bars):
                c4_ts.append(dk + b * 14400)
                c4_hi.append(px + 0.5)
                c4_lo.append(px - 0.5)
                c4_cl.append(px)
                c4_llq.append(10.0)
                c4_slq.append(10.0)
                px += 0.05

        # Live closed 30m bars for day_m2 (48 bars w/ huge long_liq flush -> 1D SUP ray @ 95.0) & day_m1 (48 quiet bars) + 4 today bars
        candles_30m = []
        for dk in (day_m2, day_m1, now_dk):
            n_b = 4 if dk == now_dk else 48
            for b in range(n_b):
                t30 = dk + b * 1800
                if (t30 + 1800) > now_i:
                    continue
                is_flush = (dk == day_m2 and b == 20)
                candles_30m.append({
                    "time": t30,
                    "open": 100.0,
                    "high": 101.0,
                    "low": 95.0 if is_flush else 99.0,
                    "close": 100.2,
                    "long_liq": 10.0,
                    "short_liq": 5_000_000.0 if is_flush else 10.0,
                })

        class _FakeEng:
            def __init__(self):
                self._lock = threading.Lock()
                self._caches = {"BTC": {"candles": candles_30m}}

            def status_payload(self):
                return {"assets": [{"sym": "BTC", "price": 100.2, "delta_sym": "BTCUSD"}]}

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            pkl_p = td / "_hf_cache_407.pkl"
            with open(pkl_p, "wb") as f:
                pickle.dump(
                    {
                        "c4": {
                            "BTC": {
                                "ts": np.asarray(c4_ts, dtype=np.int64),
                                "hi": np.asarray(c4_hi, dtype=np.float64),
                                "lo": np.asarray(c4_lo, dtype=np.float64),
                                "cl": np.asarray(c4_cl, dtype=np.float64),
                                "llq": np.asarray(c4_llq, dtype=np.float64),
                                "slq": np.asarray(c4_slq, dtype=np.float64),
                            }
                        }
                    },
                    f,
                )

            trk = RayTracker(
                _FakeEng(),
                cache_path=pkl_p,
                alerts_path=td / "alerts.json",
                bos5m_path=td / "bos5m.json",
            )
            with patch.object(trk, "_fetch_binance_closed_1d", return_value=[]):
                trk._rebuild_rays()
            st = trk.payload()
            exp_day = datetime.fromtimestamp(day_m1, tz=timezone.utc).strftime("%Y-%m-%d")
            self.assertEqual(st["cache_last_day"], exp_day)
            sup_lvls = [round(float(x["lvl"]), 4) for x in trk._rays["BTC"]["sup"]]
            self.assertIn(95.0, sup_lvls)

    def test_quantdesk_gk_invvol_depth_and_store_perf(self):
        from coinglass_live_3058.engine import CG3058Engine, RAY1D_D60_SYMS, _fetch_delta_l1_depth
        from coinglass_live_3058.store import CG3058Store

        with tempfile.TemporaryDirectory() as tmp:
            st = CG3058Store(Path(tmp) / "t.db")
            try:
                eng = CG3058Engine(st)
                known_at = 1_766_800_000  # closed boundary multiple of 14400? doesn't need to be, uses t+14400<=known_at
                d60_sample = sorted(s for s in RAY1D_D60_SYMS if s not in ("BTC", "1000PEPE"))[:12]
                syms = ["BTC", "1000PEPE"] + d60_sample
                for sym in syms:
                    amp = 0.003 if sym == "BTC" else (0.045 if sym == "1000PEPE" else 0.012)
                    bars = []
                    for k in range(24):
                        t4 = known_at - (24 - k) * 14400
                        px = 100.0 * (1.0 + (0.001 if k % 2 == 0 else -0.001))
                        bars.append({
                            "time": t4,
                            "open": px,
                            "high": px * (1.0 + amp),
                            "low": px * (1.0 - amp),
                            "close": px * (1.0 + 0.1 * amp),
                        })
                    eng._caches[sym] = {"h4_candles": bars}

                m_btc, gk_btc = eng._quantdesk_gk_invvol_mult("BTC", known_at)
                m_pepe, gk_pepe = eng._quantdesk_gk_invvol_mult("1000PEPE", known_at)
                self.assertEqual(m_btc, 1.35)
                self.assertEqual(m_pepe, 0.55)
                self.assertIsNotNone(gk_btc)
                self.assertIsNotNone(gk_pepe)

                # Causal check: injecting extreme future 4H bar after known_at must not alter multiplier
                eng._caches["BTC"]["h4_candles"].append({
                    "time": known_at - 3600,
                    "open": 100.0, "high": 150.0, "low": 50.0, "close": 120.0,
                })
                m_btc_after, _ = eng._quantdesk_gk_invvol_mult("BTC", known_at)
                self.assertEqual(m_btc_after, m_btc)

                class _FakeL1Client:
                    def get_public(self, path):
                        return {"success": True, "result": {"quotes": {"best_bid": "100.0", "best_ask": "102.0", "bid_size": "300", "ask_size": "100"}}}

                l1 = _fetch_delta_l1_depth(_FakeL1Client(), "BTCUSD")
                self.assertEqual(l1["microprice"], 101.5)
                self.assertEqual(l1["obi"], 0.5)

                # Store quantdesk lane analytics
                for idx, rv in enumerate([3.0, -1.0, 2.0, -1.0, 4.0, 1.5, -1.0, 2.5]):
                    sk = f"RAY1D:REJ_15M_BOS:BTC:short:{1700000000 + idx * 3600}"
                    st.open_trade(
                        signal_key=sk,
                        sym="BTC", side="short", venue="RAY1D_DRY", mode="DRY",
                        entry_px=100.0, sl_px=101.0, tp_px=95.0, risk_usd=15.0,
                    )
                    rows_db = st.snapshot_signals_trades(limit=5)["trades"]
                    tid = next(int(r["id"]) for r in rows_db if r["signal_key"] == sk)
                    st.close_trade(tid, exit_px=(100.0 - rv), exit_reason=("TP_HIT" if rv > 0 else "SL_HIT"), realized_r=rv, realized_usd=rv * 15.0)
                perf = st.snapshot_strategy_perf()["lanes"]["DRY_RAY1D"]
                self.assertEqual(perf["closed_cnt"], 8)
                self.assertIsNotNone(perf["qd_psr_pct"])
                self.assertIsNotNone(perf["qd_cvar_r"])
                self.assertIsNotNone(perf["qd_sortino"])
                self.assertIsNotNone(perf["qd_half_kelly_pct"])
            finally:
                st.close()

    def test_bos5m_live_delta_edge_pass_only_and_guards(self):
        import time as _time
        from unittest.mock import patch
        from coinglass_live_3058.engine import CG3058Engine
        from coinglass_live_3058.store import CG3058Store
        from liquidation_terminal.engine import delta_z2_executor as dz2

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            st = CG3058Store(tdp / "t.db")
            try:
                st.set_kv("delta_exec_enabled", True)
                st.set_kv("bos5m_exec_enabled", True)
                st.set_kv("enforce_risk_caps", False)
                eng = CG3058Engine(st)
                with eng._lock:
                    eng._trail_status["delta_eq_usd"] = 30.0
                    eng._trail_status["delta_unmanaged"] = []

                now_i = int(_time.time())
                b5_cur = (now_i // 300) * 300
                t_c = b5_cur - 300  # just-closed 5m confirmation bar (age < 300s <= 900s)
                t_open_30 = t_c - 1800

                # 1) Arm 3 watches via evaluate_bos5m:
                #    SOL: SHORT|BEAR (EDGE_PASS), ETH: LONG|BEAR (WATCH_ONLY), BTC: SHORT|BULL (WATCH_ONLY)
                candles_30m = {}
                for sym, regime, l_px, c_px in (
                    ("SOL", "BEAR", 98.5, 100.2),
                    ("ETH", "BEAR", 1500.0, 1520.0),
                    ("BTC", "BULL", 49500.0, 50100.0),
                ):
                    cs = self._make_30m_candles(24, t0=t_open_30 - 23 * 1800, base_px=c_px)
                    if sym in ("SOL", "BTC"):
                        cs[-1].update({"open": c_px, "high": c_px * 1.015, "low": c_px * 0.99, "close": c_px, "short_liq": 5_000_000.0, "long_liq": 100.0})
                        ema = c_px * (1.08 if regime == "BEAR" else 0.92)
                    else:
                        cs[-1].update({"open": c_px, "high": c_px * 1.01, "low": c_px * 0.985, "close": c_px, "long_liq": 5_000_000.0, "short_liq": 100.0})
                        ema = c_px * 1.08
                    candles_30m[sym] = {"candles": cs, "ema233_4h": ema}

                rt = RayTracker(eng, alerts_path=tdp / "alerts.json", bos5m_path=tdp / "bos5m.json")
                with rt._lock:
                    rt._rays = {
                        "SOL": {"res": [{"lvl": 101.0, "day": "12-20", "dk": 1797724800}], "sup": []},
                        "ETH": {"res": [], "sup": [{"lvl": 1505.0, "day": "12-20", "dk": 1797724800}]},
                        "BTC": {"res": [{"lvl": 50600.0, "day": "12-20", "dk": 1797724800}], "sup": []},
                    }

                c_by_sym = {s: candles_30m[s] for s in candles_30m}
                rt.evaluate_bos5m(candles_by_sym=c_by_sym, bars_5m_by_sym={"SOL": [], "ETH": [], "BTC": []}, now_ts=float(now_i))
                self.assertEqual(len(rt._bos_watches), 3)

                # Trigger all 3 simultaneously on closed 5m bars -> ONLY SOL EDGE_PASS must dispatch!
                bars_5m = {
                    "SOL": [(t_c, 100.0, 100.1, 98.0, 98.2, True), (b5_cur, 98.2, 98.3, 98.1, 98.2, False)],
                    "ETH": [(t_c, 1525.0, 1545.0, 1520.0, 1542.0, True), (b5_cur, 1542.0, 1545.0, 1540.0, 1543.0, False)],
                    "BTC": [(t_c, 49800.0, 49900.0, 49000.0, 49100.0, True), (b5_cur, 49100.0, 49200.0, 49050.0, 49120.0, False)],
                }

                post_calls = []

                class _FakeB5Delta:
                    def __init__(self, k, s):
                        pass

                    def get_public(self, path):
                        if path == "/v2/products":
                            return {
                                "success": True,
                                "result": [
                                    {"id": 27, "symbol": "SOLUSD", "contract_value": "0.1", "tick_size": "0.01", "impact_size": 100, "trading_status": "operational", "state": "live"},
                                ],
                            }
                        if path == "/v2/tickers/SOLUSD":
                            return {"success": True, "result": {"quotes": {"best_bid": "98.15", "best_ask": "98.25", "bid_size": "200", "ask_size": "150"}}}
                        return {"success": False}

                    def request(self, m, path, query=None, body_obj=None):
                        if m == "GET" and path == "/v2/positions/margined":
                            return {"success": True, "result": []}
                        if m == "GET" and path == "/v2/orders":
                            return {"success": True, "result": []}
                        if m == "GET" and path == "/v2/wallet/balances":
                            return {"success": True, "result": [{"asset_symbol": "USD", "balance": "30.0", "available_balance": "25.0"}]}
                        if m == "POST":
                            post_calls.append((path, body_obj or {}))
                            if "/orders/leverage" in path:
                                return {"success": True, "result": {"leverage": (body_obj or {}).get("leverage")}}
                            if path == "/v2/orders":
                                return {"success": True, "result": {"id": 990555}}
                        return {"success": False}

                real_d = dz2.load_delta_pa_helpers()
                with patch.object(real_d, "load_env_config", lambda: {"DELTA_API_KEY": "k", "DELTA_API_SECRET": "s"}), \
                     patch.object(real_d, "DeltaClient", _FakeB5Delta), \
                     patch("coinglass_live_3058.engine._sync_delta_state_3057"):
                    rt.evaluate_bos5m(candles_by_sym={}, bars_5m_by_sym=bars_5m, now_ts=float(now_i))

                ord_posts = [c[1] for c in post_calls if c[0] == "/v2/orders"]
                self.assertEqual(len(ord_posts), 1)
                self.assertEqual(ord_posts[0]["product_symbol"], "SOLUSD")
                self.assertEqual(ord_posts[0]["side"], "sell")
                live_trades = st.get_open_live_trades(venue="DELTA")
                self.assertEqual(len(live_trades), 1)
                self.assertIn("BOS5M:SOL:short:", live_trades[0]["signal_key"])
                self.assertTrue(bool(rt.payload()["bos5m"]["dry_only"] is False))

                # 2) Tight SL < 1.0%, outside D60 (LDO), and stale > 900s must all skip cleanly
                disp_bad = eng.dispatch_bos5m_basket([
                    {"sym": "SOL", "side": "short", "regime": "BEAR", "edge_gate": "EDGE_PASS", "confirm_bar_ts": t_c - 600, "entry_px": 100.0, "sl_px": 100.5, "tp_px": 98.5, "atr": 0.2, "z_val": 3.0},
                    {"sym": "LDO", "side": "short", "regime": "BEAR", "edge_gate": "EDGE_PASS", "confirm_bar_ts": t_c, "entry_px": 2.0, "sl_px": 2.05, "tp_px": 1.85, "atr": 0.02, "z_val": 3.0},
                    {"sym": "ADA", "side": "short", "regime": "BEAR", "edge_gate": "EDGE_PASS", "confirm_bar_ts": t_c - 1800, "entry_px": 0.5, "sl_px": 0.52, "tp_px": 0.44, "atr": 0.005, "z_val": 3.0},
                ])
                self.assertEqual(disp_bad, [])
            finally:
                st.close()

    def test_audit_bugfixes_server_store_and_ray_tracker(self):
        import json as _json
        import threading as _threading
        import urllib.request as _ur
        from http.server import ThreadingHTTPServer as _Srv
        import quantdesk.risk as _qrisk
        from coinglass_live_3058 import engine as _eng_mod
        from coinglass_live_3058 import store as _store_mod
        from coinglass_live_3058.ray_tracker import RayTracker, aggregate_5m_to_15m
        from coinglass_live_3058.server import make_handler

        # 1) Cross-module SP_EMA1597_MAX_CONC parity
        self.assertEqual(_store_mod.SP_EMA1597_MAX_CONC, _eng_mod.SP_EMA1597_MAX_CONC)
        self.assertEqual(_store_mod.SP_EMA1597_MAX_CONC, 8)

        # 2) compute_chand_trail must not report LOCK_* when SL cannot move (safe_side=False)
        sl_new, _mr, ph, moved = _store_mod.compute_chand_trail(
            side="short", entry_px=100.0, sl_orig=105.0, sl_cur=105.0,
            fav_px=85.0, atr=1.0, cur_px=106.0,
        )
        self.assertFalse(moved)
        self.assertEqual(sl_new, 105.0)
        self.assertFalse(ph.startswith("LOCK_"))

        # 3) aggregate_5m_to_15m must reject duplicate timestamps
        dup_5m = [
            (1700000100, 10.0, 11.0, 9.0, 10.5, True),
            (1700000100, 10.0, 11.0, 9.0, 10.5, True),
            (1700000100, 10.0, 11.0, 9.0, 10.5, True),
        ]
        self.assertEqual(aggregate_5m_to_15m(dup_5m, now_ts=1700010000.0), [])

        with tempfile.TemporaryDirectory() as td:
            st = _store_mod.CG3058Store(Path(td) / "t.db")
            try:
                # 4) store CVaR(0.05) and Sortino(periods=1)
                rs_sample = [-1.2, -1.0, -0.8, 0.5, 1.5, 2.0, 3.0, 4.0]
                for idx, rv in enumerate(rs_sample):
                    sk = f"RAY1D:REJ_15M_BOS:ETH:short:{1700000000 + idx * 3600}"
                    st.open_trade(
                        signal_key=sk, sym="ETH", side="short", venue="RAY1D_DRY", mode="DRY",
                        entry_px=100.0, sl_px=101.0, tp_px=95.0, risk_usd=15.0,
                    )
                    tid = next(int(r["id"]) for r in st.snapshot_signals_trades(limit=5)["trades"] if r["signal_key"] == sk)
                    st.close_trade(tid, exit_px=100.0 - rv, exit_reason="TP_HIT" if rv > 0 else "SL_HIT", realized_r=rv, realized_usd=rv * 15.0)
                perf = st.snapshot_strategy_perf()["lanes"]["DRY_RAY1D"]
                self.assertAlmostEqual(perf["qd_cvar_r"], round(float(_qrisk.cvar(rs_sample, 0.05)), 2), places=2)
                self.assertGreater(perf["qd_cvar_r"], 0.0)
                self.assertAlmostEqual(perf["qd_sortino"], round(float(_qrisk.sortino(rs_sample, periods=1)), 2), places=2)

                # 5) payload() safe when engine.status_payload() raises
                class _BoomEngine:
                    def status_payload(self):
                        raise RuntimeError("boom")
                rt = RayTracker(_BoomEngine(), cache_path=Path(td) / "missing.pkl")
                pl = rt.payload()
                self.assertIn("bos5m", pl)
                self.assertIn("ray_day", pl)

                # 5b) CoinGlass 1D feed overrides CryptoHFT c4 when _cg_1d_enabled=True AND never gets overwritten by snap_30m on covered days (also works for COMM_SYMS e.g. XAU)
                from unittest.mock import patch as _patch
                import pickle as _pickle
                import pandas as _pd
                now_dk = int(1798502400)
                c4_ts, c4_hi, c4_lo, c4_cl, c4_llq, c4_slq = [], [], [], [], [], []
                cg_rows = []
                snap_30m_fake = []
                for k in range(20):
                    dk = now_dk - (20 - k) * 86400
                    for b in range(6):
                        c4_ts.append(dk + b * 14400)
                        c4_hi.append(805.0); c4_lo.append(795.0); c4_cl.append(800.0)
                        c4_llq.append(10.0); c4_slq.append(10.0)
                    for b30 in range(48):
                        snap_30m_fake.append({
                            "time": dk + b30 * 1800,
                            "high": 805.0,
                            "low": 777.77 if k == 16 else 795.0,
                            "close": 800.0,
                            "long_liq": 10.0,
                            "short_liq": 99_000_000.0 if (k == 16 and b30 == 0) else 10.0,
                        })
                    hi_cg = 834.99 if k == 15 else 805.0
                    llq_cg = 10_000_000.0 if k == 15 else 10.0
                    cg_rows.append((dk, hi_cg, 795.0, 800.0, llq_cg, 10.0, 6))
                pkl_p = Path(td) / "cg_test.pkl"
                pkl_p.write_bytes(_pickle.dumps({"c4": {"XAU": {"ts": c4_ts, "hi": c4_hi, "lo": c4_lo, "cl": c4_cl, "llq": c4_llq, "slq": c4_slq}}}))

                class _XauEng:
                    assets = [{"sym": "XAU", "cg_pair": "Binance_XAUUSDT"}]
                    _caches = {"XAU": {"candles": snap_30m_fake}}
                    def status_payload(self):
                        return {"assets": [{"sym": "XAU", "price": 820.0, "delta_sym": "XAUTUSD"}]}

                rt_cg = RayTracker(_XauEng(), cache_path=pkl_p, alerts_path=Path(td) / "a.json", bos5m_path=Path(td) / "b.json")
                rt_cg._cg_1d_enabled = True
                cg_df = _pd.DataFrame(cg_rows, columns=["dk", "hi", "lo", "cl", "llq", "slq", "cnt"])
                with _patch.object(rt_cg, "_fetch_coinglass_1d_df", return_value=cg_df), \
                     _patch.object(rt_cg, "_fetch_binance_closed_1d", return_value=[]):
                    rt_cg._rebuild_rays()
                res_lvls = [round(float(x["lvl"]), 2) for x in rt_cg._rays["XAU"]["res"]]
                sup_lvls = [round(float(x["lvl"]), 2) for x in rt_cg._rays["XAU"]["sup"]]
                self.assertIn(834.99, res_lvls)
                self.assertNotIn(777.77, sup_lvls)

                # 5c) sync_live_delta_trails reflects updated exchange TP price in DB AND handles open RAY1D / BOS5M trades without NameError
                st.open_trade(
                    signal_key="DELTA:SP_EMA1597:ADA:short:1798529400",
                    sym="ADA", side="short", venue="DELTA", mode="LIVE",
                    entry_px=0.1231, sl_px=0.12603, tp_px=0.09969, risk_usd=0.8,
                    venue_pos_id="16614:ADAUSD", sl_order_id="10", tp_order_id="11", trail_phase="INITIAL",
                )
                st.open_trade(
                    signal_key="DELTA:RAY1D:REJ_15M_BOS:ZEC:short:1798529400",
                    sym="ZEC", side="short", venue="DELTA", mode="LIVE",
                    entry_px=830.0, sl_px=845.0, tp_px=755.0, risk_usd=0.8,
                    venue_pos_id="22222:ZECUSD", sl_order_id="20", tp_order_id="21", trail_phase="INITIAL",
                )
                st.open_trade(
                    signal_key="DELTA:BOS5M:SOL:short:1798529400",
                    sym="SOL", side="short", venue="DELTA", mode="LIVE",
                    entry_px=62.0, sl_px=63.0, tp_px=59.0, risk_usd=0.8,
                    venue_pos_id="33333:SOLUSD", sl_order_id="30", tp_order_id="31", trail_phase="INITIAL",
                )
                class _FakeTpClient:
                    def request(self, method, path, query=None, body_obj=None):
                        if "/v2/positions/margined" in path:
                            return {"success": True, "result": [
                                {"product_symbol": "ADAUSD", "product_id": 16614, "size": -275, "mark_price": 0.1235, "entry_price": 0.1231, "unrealized_pnl": -0.11},
                                {"product_symbol": "ZECUSD", "product_id": 22222, "size": -1, "mark_price": 828.0, "entry_price": 830.0, "unrealized_pnl": 0.2},
                                {"product_symbol": "SOLUSD", "product_id": 33333, "size": -1, "mark_price": 61.5, "entry_price": 62.0, "unrealized_pnl": 0.5},
                            ]}
                        if "/v2/orders" in path:
                            return {"success": True, "result": [
                                {"id": 10, "product_symbol": "ADAUSD", "product_id": 16614, "side": "buy", "stop_order_type": "stop_loss_order", "stop_price": "0.12603", "stop_trigger_method": "mark_price", "state": "open", "reduce_only": True},
                                {"id": 11, "product_symbol": "ADAUSD", "product_id": 16614, "side": "buy", "stop_order_type": "take_profit_order", "stop_price": "0.11288", "stop_trigger_method": "mark_price", "state": "open", "reduce_only": True},
                                {"id": 20, "product_symbol": "ZECUSD", "product_id": 22222, "side": "buy", "stop_order_type": "stop_loss_order", "stop_price": "845.0", "stop_trigger_method": "mark_price", "state": "open", "reduce_only": True},
                                {"id": 21, "product_symbol": "ZECUSD", "product_id": 22222, "side": "buy", "stop_order_type": "take_profit_order", "stop_price": "755.0", "stop_trigger_method": "mark_price", "state": "open", "reduce_only": True},
                                {"id": 30, "product_symbol": "SOLUSD", "product_id": 33333, "side": "buy", "stop_order_type": "stop_loss_order", "stop_price": "63.0", "stop_trigger_method": "mark_price", "state": "open", "reduce_only": True},
                                {"id": 31, "product_symbol": "SOLUSD", "product_id": 33333, "side": "buy", "stop_order_type": "take_profit_order", "stop_price": "59.0", "stop_trigger_method": "mark_price", "state": "open", "reduce_only": True},
                            ]}
                        return {"success": True, "result": []}
                eng_tp = _eng_mod.CG3058Engine(st, summary_path=Path(td) / "none.json")
                res_sync = eng_tp.sync_live_delta_trails(client_override=_FakeTpClient(), prod_map_override={"ADAUSD": {"tick_size": 0.00001}, "ZECUSD": {"tick_size": 0.01}, "SOLUSD": {"tick_size": 0.01}}, now_ts=1798536000)
                self.assertTrue(res_sync["ok"])
                self.assertEqual(res_sync["managed"], 3)
                ada_tr = next(r for r in st.get_open_live_trades(venue="DELTA") if r["sym"] == "ADA")
                self.assertAlmostEqual(float(ada_tr["tp_px"]), 0.11288, places=5)

                # 6) /api/toggle accepts bos5m
                class _StubEng:
                    def status_payload(self):
                        return {"ok": True}
                srv = _Srv(("127.0.0.1", 0), make_handler(_StubEng(), st))
                port = srv.server_address[1]
                th = _threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    req = _ur.Request(
                        f"http://127.0.0.1:{port}/api/toggle",
                        data=_json.dumps({"venue": "bos5m", "enabled": True, "confirm": True}).encode(),
                        headers={"Content-Type": "application/json"},
                    )
                    with _ur.urlopen(req, timeout=5) as resp:
                        body = _json.loads(resp.read().decode())
                        self.assertEqual(resp.status, 200)
                        self.assertTrue(body["ok"])
                        self.assertEqual(body["venue"], "bos5m")
                    self.assertTrue(bool(st.get_kv("bos5m_exec_enabled", False)))
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                st.close()


def test_sans_ui_tabs_and_hedge_always_on_rules() -> None:
    """Lock Sans UI fonts, Claude sidebar/setup-diagrams UX, per-study 4-tab nav, static image serving, and <46KB Hedge rules."""
    from pathlib import Path
    import importlib.util
    import threading
    import tempfile
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer
    from coinglass_live_3058.engine import CG3058Engine
    from coinglass_live_3058.server import make_handler
    from coinglass_live_3058.store import CG3058Store

    root = Path(__file__).resolve().parents[2]
    html = (root / "coinglass_live_3058" / "static" / "index.html").read_text(encoding="utf-8")
    for marker in (
        'font-family: var(--sans);',
        'family=Inter',
        'class="sidebar"',
        'id="studyNav"',
        'id="workTabs"',
        'id="tabMetrics"',
        'id="tabLive"',
        'id="tabPerf"',
        'id="tabTrades"',
        'id="setupGalleryBody"',
        '/static/setups/ray_short_long.png',
        '/static/setups/orb_short_long.png',
        '/static/setups/liq_trend_short_long.png',
        '/static/setups/swing_breakout_setups.png',
        'openRayWorkspace()',
        'id="kWatchCard"',
        'openArmedWatches()',
        'id="liveTelemetryCard"',
        'Plain-English Metric Guide',
        'buildPlaybookSvg(',
        'comm7_setups', 'nest_wedge', 'vwap6h_band', 'tl6h_break', 'fib_gp_short',
        'pb_short_ema89', 'btc_lag_catchup', 'volexp_breakdown', 'brk4h_compress', 'vwap4h_mom',
    ):
        assert marker in html, f"Missing UI marker: {marker}"

    for bad_label in ("BrightFunded 39-Asset", "Study 0 ·", "Study 12 ·", ">LIVE_DELTA<", ">SHADOW ONLY<", ">SHADOW_ONLY<", "SHADOW_DRY_ONLY"):
        assert bad_label not in html, f"Unexpected cryptic label still present in UI: {bad_label}"

    # Verify static setup diagrams exist and HTTP handler serves them while blocking traversal
    for img_name in ("ray_short_long.png", "orb_short_long.png", "liq_trend_short_long.png", "swing_breakout_setups.png"):
        assert (root / "coinglass_live_3058" / "static" / "setups" / img_name).is_file()

    with tempfile.TemporaryDirectory() as td:
        st = CG3058Store(Path(td) / "ui_static.db")
        eng = CG3058Engine(st, summary_path=Path(td) / "none.json")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(eng, st))
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/static/setups/ray_short_long.png", timeout=5) as r:
                assert r.status == 200
                assert r.headers.get("Content-Type", "").startswith("image/png")
                assert len(r.read()) > 10_000
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/static/../server.py", timeout=5)
                raise AssertionError("Expected 404 for static path traversal")
            except urllib.error.HTTPError as he:
                assert he.code == 404
        finally:
            srv.shutdown()
            srv.server_close()
            st.close()

    spec = importlib.util.spec_from_file_location("verify_hedge_rules", root / "scripts" / "verify_hedge_rules.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    audit = mod.audit_hedge_rules()
    assert audit["ok"] is True, f"Hedge rule audit failed: {audit}"
    assert audit["total_bytes"] < 46 * 1024

    for ui_tok in ("sidebarToggleBtn", "toggleSidebar", "applySidebarState", "30m Structure Confirmation", "_fmtBarUtcLocal", "Short-in-Bear + SL >= 1.0%", "rayFltMkBear", "rayMarkovSummary", "fmtMarkovCell"):
        assert ui_tok in html, f"Missing upgraded UI token: {ui_tok}"


def test_liq_day_markov_regime_and_intraday_early_shift():
    import numpy as np
    from coinglass_live_3058.ray_tracker import (
        compute_liq_day_markov_state,
        update_liq_markov_intraday,
    )

    # 30 daily bars: first 25 quiet bars, bar 25 = Blue Long-Liq Day (H=3580), bar 26 = breaks > 3580 (SHIFT_BULL)
    n = 28
    base_dk = 1796083200
    dk = np.array([base_dk + i * 86400 for i in range(n)], dtype=np.int64)
    hi = np.full(n, 3550.0, dtype=np.float64)
    lo = np.full(n, 3500.0, dtype=np.float64)
    cl = np.full(n, 3525.0, dtype=np.float64)
    llq = np.full(n, 10_000.0, dtype=np.float64)
    slq = np.full(n, 10_000.0, dtype=np.float64)
    # Vary first 25 history slightly so sd >= 0.15
    for idx in range(25):
        llq[idx] = 8_000.0 + (idx % 5) * 2_000.0
        slq[idx] = 8_000.0 + (idx % 5) * 2_000.0

    # Day 25: Blue Day H=3580
    llq[25] = 450_000.0
    hi[25] = 3580.0
    lo[25] = 3510.0
    cl[25] = 3563.0
    st_blue = compute_liq_day_markov_state(dk, hi, lo, cl, llq, slq, now_dk=int(dk[26]))
    assert st_blue["state"] == "BEAR_HOLD"
    assert st_blue["blue_hi"] == 3580.0
    assert st_blue["p_persist"] == 0.963

    # Intraday check before Day 26 close: 1 closed 30m bar > 3580 should NOT trigger H1_2
    t26 = int(dk[26])
    c_m30_1 = [{"time": t26, "close": 3590.0}]
    er_one = update_liq_markov_intraday(st_blue, c_m30_1, now_ts=t26 + 1805)
    assert er_one["early_shift"] == "NONE"

    # 2 consecutive closed 1H bars (> 3580 at 00:30Z->01:00Z close & 01:30Z->02:00Z close) -> EARLY_BULL_H1_2
    c_h1_2 = [
        {"time": t26, "close": 3585.0},
        {"time": t26 + 1800, "close": 3588.0},
        {"time": t26 + 3600, "close": 3590.0},
        {"time": t26 + 5400, "close": 3592.0},
    ]
    er_h1 = update_liq_markov_intraday(st_blue, c_h1_2, now_ts=t26 + 7205)
    assert er_h1["early_shift"] == "EARLY_BULL_H1_2"
    assert er_h1["eff_side"] == "BULL"

    # Day 26 closes 3620 > 3580 -> SHIFT_BULL (BULL_HOLD); Day 27 Yellow Day L=3721 -> Day 28 closes 3670 < 3721 -> SHIFT_BEAR
    cl[26] = 3620.0
    hi[26] = 3630.0
    st_bull = compute_liq_day_markov_state(dk, hi, lo, cl, llq, slq, now_dk=int(dk[27]))
    assert st_bull["state"] == "BULL_HOLD"
    assert st_bull["mstate"] == "SHIFT_BULL"
    assert st_bull["p_persist"] == 0.939

    # Day 27 Yellow Short-Liq Day L=3721
    slq[27] = 550_000.0
    hi[27] = 3857.0
    lo[27] = 3721.0
    cl[27] = 3826.0
    st_yel = compute_liq_day_markov_state(dk, hi, lo, cl, llq, slq, now_dk=int(dk[27]) + 86400)
    assert st_yel["state"] == "BULL_HOLD"
    assert st_yel["yel_lo"] == 3721.0

    # Extra Day 28 closes 3670 < 3721 -> SHIFT_BEAR
    dk2 = np.append(dk, int(dk[27]) + 86400)
    hi2 = np.append(hi, 3826.0)
    lo2 = np.append(lo, 3650.0)
    cl2 = np.append(cl, 3670.0)
    llq2 = np.append(llq, 10_000.0)
    slq2 = np.append(slq, 10_000.0)
    st_bear = compute_liq_day_markov_state(dk2, hi2, lo2, cl2, llq2, slq2, now_dk=int(dk2[-1]) + 86400)
    assert st_bear["state"] == "BEAR_HOLD"
    assert st_bear["mstate"] == "SHIFT_BEAR"
    assert st_bear["p_persist"] == 0.954


def test_delta_iv_lane_mults_pb_short_live_routing_and_crypto_dir_cap(tmp_path):
    """Verify D5_IV_WIRED_6 live Delta routing (InvVol multipliers, PB_SHORT route, and DELTA_MAX_CRYPTO_DIR=5)."""
    from unittest.mock import patch
    from coinglass_live_3058.engine import CG3058Engine, DELTA_IV_LANE_MULTS, DELTA_MAX_CRYPTO_DIR
    from coinglass_live_3058.store import CG3058Store
    from liquidation_terminal.engine import delta_z2_executor as dz2

    assert DELTA_MAX_CRYPTO_DIR == 5
    st = CG3058Store(db_path=tmp_path / "d5_iv.db")
    eng = CG3058Engine(st)
    try:
        st.set_kv("delta_exec_enabled", True)
        st.set_kv("ewma94_gate_enabled", False)
        st.set_kv("pb_short_exec_enabled", True)
        st.set_kv("vwap6h_exec_enabled", True)
        st.set_kv("tl4h_exec_enabled", True)
        st.set_kv("nest4h1h_exec_enabled", True)
        st.set_kv("sp_ema1597_exec_enabled", True)
        assert eng.status_payload()["pb_short_status"]["mode"] == "LIVE_DELTA"

        calls: list[tuple[str, float]] = []
        eng._dispatch_delta = lambda sk, sym, dsym, cfm: calls.append((sk, float(cfm.get("size_mult") or 1.0)))

        ev_pb = {"qvol24_usd": 50_000_000.0, "pb_short_confirmed": {"sym": "ETH", "side": "short", "confirm_bar_ts": 1798380000, "bars_ago_from_now": 0, "entry_px": 3000.0, "sl_px": 3100.0, "tp_px": 2750.0, "atr": 50.0}}
        eng._maybe_dispatch_pb_short(ev_pb, {"sym": "ETH", "delta_sym": "ETHUSD"})
        ev_w6 = {"qvol24_usd": 50_000_000.0, "vwap6h_confirmed": {"sym": "ADA", "side": "short", "confirm_bar_ts": 1798380000, "spike_bar_ts": 1798358400, "bars_ago_from_now": 0, "entry_px": 0.50, "sl_px": 0.55, "tp_px": 0.40, "atr": 0.02, "age_bars": 1}}
        eng._maybe_dispatch_vwap6h(ev_w6, {"sym": "ADA", "delta_sym": "ADAUSD"})
        assert any(sk.startswith("PB_SHORT:") and abs(m - DELTA_IV_LANE_MULTS["PB_SHORT"]) < 1e-6 for sk, m in calls)
        assert any(sk.startswith("VWAP6H:") and abs(m - DELTA_IV_LANE_MULTS["VWAP6H"]) < 1e-6 for sk, m in calls)

        # Restore real _dispatch_delta and verify DELTA_MAX_CRYPTO_DIR=5 blocks 6th same-side crypto short while allowing PAXG
        del eng._dispatch_delta
        for i, s in enumerate(("BTC", "ETH", "SOL", "XRP", "ADA")):
            st.open_trade(
                signal_key=f"RAY1D:REJ_15M_BOS:{s}:short:{2000+i}",
                sym=s, side="short", venue="DELTA", mode="LIVE",
                entry_px=100.0, sl_px=103.0, tp_px=85.0, risk_usd=0.65,
            )
        eng._dispatch_delta("PB_SHORT:LINK:short:3000", "LINK", "LINKUSD", {"side": "short", "entry_px": 15.0, "sl_px": 15.5, "tp_px": 13.75, "atr": 0.25})
        assert any(l["event_type"] == "DELTA_CRYPTO_DIR_CAP" and l["sym"] == "LINK" for l in st.recent_logs(10))

        # PAXG bypasses crypto-dir cap cleanly (hits FakeDelta only, not blocked by DELTA_CRYPTO_DIR_CAP)
        real_d_mod = dz2.load_delta_pa_helpers()

        class _FakePaxgClient:
            def __init__(self, k, s): pass
            def get_public(self, p): return {"success": False}
            def request(self, m, p, query=None, body_obj=None):
                if m == "GET" and p in ("/v2/positions/margined", "/v2/orders"): return {"success": True, "result": []}
                return {"success": False}

        with patch.object(real_d_mod, "load_env_config", lambda: {"DELTA_API_KEY": "k", "DELTA_API_SECRET": "s"}), \
             patch.object(real_d_mod, "DeltaClient", _FakePaxgClient):
            eng._dispatch_delta("SP_EMA1597:PAXG:short:3000", "PAXG", "PAXGUSD", {"side": "short", "entry_px": 2700.0, "sl_px": 2750.0, "tp_px": 2500.0, "atr": 10.0, "confirm_bar_ts": 3000})
        assert not any(l["event_type"] == "DELTA_CRYPTO_DIR_CAP" and l["sym"] == "PAXG" for l in st.recent_logs(10))
    finally:
        st.close()


def test_htf_real_evaluator_atr_fields_dispatch_to_delta(tmp_path):
    """Regression: PB_SHORT/VWAP6H/TL4H/VWAP4H (atr_h4) and NEST4H1H (atr_1h) must dispatch without KeyError('atr')."""
    from unittest.mock import patch
    from coinglass_live_3058.engine import CG3058Engine
    from coinglass_live_3058.store import CG3058Store
    from liquidation_terminal.engine import delta_z2_executor as dz2

    st = CG3058Store(db_path=tmp_path / "htf_atr.db")
    eng = CG3058Engine(st)
    try:
        st.set_kv("delta_exec_enabled", True)
        st.set_kv("enforce_risk_caps", True)
        st.set_kv("ewma94_gate_enabled", False)
        st.set_kv("vwap4h_sqz_gate_enabled", False)
        for k in ("pb_short_exec_enabled", "vwap6h_exec_enabled", "tl4h_exec_enabled", "nest4h1h_exec_enabled", "vwap4h_exec_enabled"):
            st.set_kv(k, True)

        real_d_mod = dz2.load_delta_pa_helpers()
        posted: list[dict] = []

        class _MockOrderClient:
            def __init__(self, k, s): pass
            def get_public(self, path):
                if path == "/v2/products":
                    return {"success": True, "result": [
                        {"id": 101, "symbol": "ADAUSD", "tick_size": "0.001", "contract_value": "0.01", "trading_status": "operational", "state": "live", "impact_size": 100},
                        {"id": 102, "symbol": "SOLUSD", "tick_size": "0.001", "contract_value": "0.01", "trading_status": "operational", "state": "live", "impact_size": 100},
                        {"id": 103, "symbol": "DOGEUSD", "tick_size": "0.001", "contract_value": "0.01", "trading_status": "operational", "state": "live", "impact_size": 100},
                        {"id": 104, "symbol": "XRPUSD", "tick_size": "0.001", "contract_value": "0.01", "trading_status": "operational", "state": "live", "impact_size": 100},
                        {"id": 105, "symbol": "ETHUSD", "tick_size": "0.001", "contract_value": "0.01", "trading_status": "operational", "state": "live", "impact_size": 100},
                    ]}
                if path.startswith("/v2/tickers/"):
                    return {"success": True, "result": {"quotes": {"best_bid": "99.98", "best_ask": "100.00", "bid_size": "50", "ask_size": "50"}}}
                return {"success": False}
            def request(self, m, path, query=None, body_obj=None):
                if m == "GET" and path in ("/v2/positions/margined", "/v2/orders"):
                    return {"success": True, "result": []}
                if m == "GET" and path == "/v2/wallet/balances":
                    return {"success": True, "result": [{"asset_symbol": "USD", "balance": "33.30", "available_balance": "30.00"}]}
                if m == "POST" and "/leverage" in path:
                    return {"success": True, "result": {}}
                if m == "POST" and path == "/v2/orders":
                    posted.append(body_obj)
                    return {"success": True, "result": {"id": len(posted), "state": "open"}}
                return {"success": True, "result": []}

        with patch.object(real_d_mod, "load_env_config", lambda: {"DELTA_API_KEY": "k", "DELTA_API_SECRET": "s"}), \
             patch.object(real_d_mod, "DeltaClient", _MockOrderClient):
            eng._maybe_dispatch_pb_short({"qvol24_usd": 50e6, "pb_short_confirmed": {"sym": "ADA", "side": "short", "confirm_bar_ts": 1798560000, "bars_ago_from_now": 0, "entry_px": 100.0, "sl_px": 103.0, "tp_px": 92.5, "atr_h4": 1.5}}, {"sym": "ADA", "delta_sym": "ADAUSD"})
            eng._maybe_dispatch_vwap6h({"qvol24_usd": 50e6, "vwap6h_confirmed": {"sym": "SOL", "side": "short", "confirm_bar_ts": 1798560000, "spike_bar_ts": 1798538400, "bars_ago_from_now": 0, "entry_px": 100.0, "sl_px": 103.5, "tp_px": 93.0, "atr_h4": 1.0, "age_bars": 1}}, {"sym": "SOL", "delta_sym": "SOLUSD"})
            eng._maybe_dispatch_tl4h({"qvol24_usd": 50e6, "tl4h_confirmed": {"sym": "DOGE", "side": "short", "confirm_bar_ts": 1798560000, "spike_bar_ts": 1798560000, "bars_ago_from_now": 0, "entry_px": 100.0, "sl_px": 103.5, "tp_px": 91.25, "atr_h4": 1.0}}, {"sym": "DOGE", "delta_sym": "DOGEUSD"})
            eng._maybe_dispatch_nest4h1h({"qvol24_usd": 50e6, "nest_confirmed": {"sym": "XRP", "side": "short", "confirm_bar_ts": 1798560000, "spike_bar_ts": 1798560000, "bars_ago_from_now": 0, "entry_px": 100.0, "sl_px": 103.5, "tp_px": 87.75, "atr_1h": 1.0}}, {"sym": "XRP", "delta_sym": "XRPUSD"})
            eng._maybe_dispatch_vwap4h({"qvol24_usd": 50e6, "vwap4h_confirmed": {"sym": "ETH", "side": "short", "confirm_bar_ts": 1798560000, "spike_bar_ts": 1798545600, "bars_ago_from_now": 0, "entry_px": 100.0, "sl_px": 103.5, "tp_px": 89.5, "atr_h4": 1.0, "age_bars": 1}}, {"sym": "ETH", "delta_sym": "ETHUSD"})

        errs = [l for l in st.recent_logs(25) if l["event_type"] == "DELTA_EXC"]
        assert errs == [], f"Unexpected DELTA_EXC errors: {errs}"
        assert {p["product_symbol"] for p in posted} == {"ADAUSD", "SOLUSD", "DOGEUSD", "XRPUSD", "ETHUSD"}, f"logs={[(l['event_type'], l['sym'], l['message']) for l in st.recent_logs(25)]}"
    finally:
        st.close()


def test_hard_core_veto_blocks_pb_short_live_and_dry_max_dir_does_not_starve_live(tmp_path: Path) -> None:
    """Verify qvol24<$15M blocks PB_SHORT live, while saturated DRY MAX_DIR=10 still allows live TL4H/PB_SHORT within Delta caps."""
    from pathlib import Path as _P
    from coinglass_live_3058.engine import CG3058Engine
    from coinglass_live_3058.store import CG3058Store

    ar_src = (_P(__file__).resolve().parents[2] / "scripts" / "cg_legend_autoretry.py").read_text(encoding="utf-8")
    assert "Paused after the page closed unexpectedly" in ar_src

    st = CG3058Store(tmp_path / "veto_split.db")
    eng = CG3058Engine(st)
    try:
        st.set_kv("delta_exec_enabled", True)
        st.set_kv("pb_short_exec_enabled", True)
        st.set_kv("tl4h_exec_enabled", True)
        st.set_kv("nest4h1h_exec_enabled", True)
        live_calls: list[tuple[str, str]] = []
        eng._dispatch_delta = lambda sk, sym, dsym, cfm: live_calls.append((sk, sym))

        # 0. Demoted BRK4H_DRY filling 10 shorts MUST NOT starve active Core-9 DRY lanes (COMM7 / TL4H)
        for idx, s in enumerate(("BTC", "ETH", "SOL", "XRP", "BNB", "LINK", "ADA", "AVAX", "SUI", "TON")):
            st.open_trade(signal_key=f"BRK4H:{s}:short:{idx+1}", sym=s, side="short", venue="BRK4H_DRY", mode="DRY", entry_px=100.0, sl_px=105.0, tp_px=80.0, risk_usd=15.0, opened_ts=1000 + idx)
        assert st.count_open_core_side("short") == 10
        assert st.count_open_core_side("short", for_venue="COMM7_DRY") == 0
        assert eng._core_anti_squeeze_veto("COMM7_DRY", "XAU", "short", {"qvol24_usd": 50e6}, min_qvol24=0.0) is None

        # 1. Illiquid DASH (qvol24=$12.9M < $15M) MUST block BOTH DRY and LIVE PB_SHORT
        eng._maybe_dispatch_pb_short({"qvol24_usd": 12.9e6, "pb_short_confirmed": {"sym": "DASH", "side": "short", "confirm_bar_ts": 1798560000, "bars_ago_from_now": 0, "entry_px": 30.0, "sl_px": 31.0, "tp_px": 27.5, "atr_h4": 0.5}}, {"sym": "DASH", "delta_sym": "DASHUSD"})
        assert live_calls == []
        assert any(l["event_type"] == "PB_SHORT_VETO" and "qvol24" in l["message"] for l in st.recent_logs(10))

        # 2. Saturate CORE9_PROP_VENUES MAX_DIR=10 (FIB_GP_DRY): skips DRY open on DOGE/FIL yet STILL routes live TL4H & PB_SHORT
        for idx, s in enumerate(("BTC", "ETH", "SOL", "XRP", "BNB", "LINK", "ADA", "AVAX", "SUI", "TON")):
            st.open_trade(signal_key=f"FIB_GP:{s}:short:{idx+1}", sym=s, side="short", venue="FIB_GP_DRY", mode="DRY", entry_px=100.0, sl_px=105.0, tp_px=80.0, risk_usd=15.0, opened_ts=1100 + idx)
        assert st.count_open_core_side("short", for_venue="TL4H_DRY") == 10
        eng._maybe_dispatch_tl4h({"qvol24_usd": 50e6, "tl4h_confirmed": {"sym": "DOGE", "side": "short", "confirm_bar_ts": 1798560000, "spike_bar_ts": 1798560000, "bars_ago_from_now": 0, "entry_px": 0.1, "sl_px": 0.105, "tp_px": 0.0875, "atr_h4": 0.002}}, {"sym": "DOGE", "delta_sym": "DOGEUSD"})
        eng._maybe_dispatch_pb_short({"qvol24_usd": 50e6, "pb_short_confirmed": {"sym": "FIL", "side": "short", "confirm_bar_ts": 1798560001, "bars_ago_from_now": 0, "entry_px": 0.45, "sl_px": 0.47, "tp_px": 0.40, "atr_h4": 0.01}}, {"sym": "FIL", "delta_sym": "FILUSD"})
        assert live_calls == [("TL4H:DOGE:short:1798560000", "DOGE"), ("PB_SHORT:FIL:short:1798560001", "FIL")]
        assert st.count_open_tl4h() == 0
    finally:
        st.close()


if __name__ == "__main__":
    unittest.main()

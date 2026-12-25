#!/usr/bin/env python3
"""Walk-forward OOS forensic & loss-avoidance validation for 30M Z2 + BOS."""
from __future__ import annotations

import json
import math
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.special import expit

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from liquidation_terminal.engine import liq_z2_tracker as z2_mod  # noqa: E402
from liquidation_terminal.engine.z2_live_executor import _FACTOR_FAMILIES, _symbol_factor_bucket  # noqa: E402
from liquidation_terminal.scripts import z2_multiclass_research as mc  # noqa: E402

BAR_SEC = 1800
DAY_SEC = 86400
TP_R = float(z2_mod.Z2_TP_R)
MAX_HOLD_BARS = 480
SEED = 20261217
MC_PATHS = 10000


def fx_currencies(sym: str, side: str) -> list[tuple[str, int]]:
    s = str(sym or "").upper().strip()
    if len(s) == 6 and s.isalpha():
        sign = 1 if side == "long" else -1
        return [(s[:3], sign), (s[3:], -sign)]
    return []


def utc_session(ts: int) -> str:
    h = (int(ts) % DAY_SEC) // 3600
    if h < 7:
        return "Asia"
    if h < 13:
        return "London"
    if h < 17:
        return "NY_Open"
    if h < 21:
        return "NY_PM"
    return "Late"


def contiguous_returns(bars: list[dict[str, Any]], bar_sec: int = BAR_SEC) -> tuple[np.ndarray, np.ndarray]:
    times = np.asarray([int(b["time"]) for b in bars], dtype=np.int64)
    closes = np.asarray([float(b.get("close") or 0.0) for b in bars], dtype=float)
    ok = (np.diff(times) == bar_sec) & (closes[1:] > 0.0) & (closes[:-1] > 0.0)
    return times[1:][ok], np.log(closes[1:][ok] / closes[:-1][ok])


def rolling_corr(ret_a, ret_b, as_of: int, win_bars: int = 240, min_obs: int = 60) -> float | None:
    lo = as_of - win_bars * BAR_SEC
    parts = []
    for times, rets in (ret_a, ret_b):
        i0 = int(np.searchsorted(times, lo, side="left"))
        i1 = int(np.searchsorted(times, as_of - BAR_SEC, side="left"))
        parts.append((times[i0:i1], rets[i0:i1]))
    _, ia, ib = np.intersect1d(parts[0][0], parts[1][0], assume_unique=True, return_indices=True)
    if ia.size < min_obs:
        return None
    xa, xb = parts[0][1][ia], parts[1][1][ib]
    if xa.std() <= 1e-12 or xb.std() <= 1e-12:
        return None
    return float(np.corrcoef(xa, xb)[0, 1])


def collect_panel_trades(syms: list[str]):
    mc.patch_offline()
    all_trades: list[dict[str, Any]] = []
    returns_map: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    coverage: list[dict[str, Any]] = []

    for sym in syms:
        cls = mc.asset_class(sym)
        try:
            series = mc.build_series(sym, cls, mc._long_window_for(sym))
        except Exception as exc:
            coverage.append({"sym": sym, "cls": cls, "error": repr(exc)[:120]})
            continue
        if series is None or len(series.bars) < 400:
            coverage.append({"sym": sym, "cls": cls, "bars": len(series.bars) if series else 0})
            continue
        bars = [{k: v for k, v in b.items() if k != "strategyZ"} for b in series.bars]
        end_ts = int(bars[-1]["time"])
        res = z2_mod.scan_candles_z2_state(
            sym, bars, series.trend, end_ts,
            narrative_bias="MIXED", allow_sqz=False, enabled=True, markov_bidir=True,
            tail_is_forming=False,
        )
        sigs = list(res.get("signals") or [])
        returns_map[sym] = contiguous_returns(bars, series.bar_sec)
        cbps = mc.venue_cost_bps(sym, cls, series.source)
        idx_by_open = {int(b["time"]): i for i, b in enumerate(bars)}
        atrs = np.asarray([float(b.get("atr") or 0.0) for b in bars], dtype=float)
        closes = np.asarray([float(b.get("close") or 1.0) for b in bars], dtype=float)
        atr_pct = np.where(closes > 0, atrs / closes, np.nan)

        sym_trades = 0
        for sig in sigs:
            cb = int(sig["confirmBarAt"])
            entry_ts = cb + series.bar_sec
            i0 = idx_by_open.get(entry_ts)
            ib = idx_by_open.get(cb)
            if i0 is None or ib is None or bars[i0].get("isClosed") is False:
                continue
            entry = float(bars[i0].get("open") or 0.0)
            sig_close = float(sig["confirmClose"])
            dist = abs(sig_close - float(sig["sl"]))
            if not (math.isfinite(entry) and entry > 0.0 and dist > 0.0):
                continue
            drift_r = abs(entry - sig_close) / dist
            if drift_r > 0.75:
                continue

            bos_bar = bars[ib]
            b_o = float(bos_bar.get("open") or sig_close)
            b_h = float(bos_bar.get("high") or sig_close)
            b_l = float(bos_bar.get("low") or sig_close)
            b_c = float(bos_bar.get("close") or sig_close)
            atr = float(sig.get("atr") or (dist / z2_mod.Z2_SL_ATR_MULT))
            bos_range_atr = (b_h - b_l) / max(atr, 1e-12)
            bos_body_atr = abs(b_c - b_o) / max(atr, 1e-12)
            bos_clv = ((b_c - b_l) / max(b_h - b_l, 1e-12)) if (b_h > b_l) else 0.5
            bos_delay = (cb - int(sig["spikeAt"])) / float(series.bar_sec)

            lo_w = max(0, ib - 287)
            win_ap = atr_pct[lo_w:ib + 1]
            win_ap = win_ap[np.isfinite(win_ap)]
            atr_rank = float((win_ap <= atr_pct[ib]).mean()) if win_ap.size >= 48 and math.isfinite(atr_pct[ib]) else 0.5

            i_spk = idx_by_open.get(int(sig["spikeAt"]))
            if i_spk is not None:
                sb = bars[i_spk]
                sl_u = float(sb.get("synthShortLiqUsd") or 0.0)
                ll_u = float(sb.get("synthLongLiqUsd") or 0.0)
                liq_asym = math.log1p(sl_u) - math.log1p(ll_u) if sig["side"] == "short" else math.log1p(ll_u) - math.log1p(sl_u)
            else:
                liq_asym = 0.0

            sign = 1.0 if sig["side"] == "long" else -1.0
            path = []
            expect = entry_ts
            for bar in bars[i0:i0 + MAX_HOLD_BARS]:
                if int(bar["time"]) != expect or bar.get("isClosed") is False:
                    break
                expect += series.bar_sec
                o_p, h_p, l_p, c_p = (float(bar.get(k) or 0.0) for k in ("open", "high", "low", "close"))
                if not (0.0 < l_p <= h_p and o_p > 0.0 and c_p > 0.0):
                    break
                fav = h_p if sign > 0 else l_p
                adv = l_p if sign > 0 else h_p
                path.append(((o_p - entry) * sign / dist, (fav - entry) * sign / dist, (adv - entry) * sign / dist, (c_p - entry) * sign / dist))
            if not path:
                continue
            arr = np.asarray(path, dtype=float)
            sl_pct = dist / entry
            cost_r_venue = (cbps / 1e4) / max(sl_pct, 1e-6)
            d_ema = sig.get("dEma233Atr")
            d_ema_f = float(d_ema) if d_ema is not None and math.isfinite(float(d_ema)) else float("nan")
            vwz = sig.get("vwz")
            vwz_f = float(vwz) if vwz is not None and math.isfinite(float(vwz)) else 0.0

            all_trades.append({
                "sym": sym, "cls": cls, "bucket": _symbol_factor_bucket(sym),
                "side": sig["side"], "entry_ts": entry_ts, "confirm_bar_at": cb,
                "z": float(sig["zScore"]), "bos_delay": float(bos_delay),
                "drift_r": float(drift_r), "bos_range_atr": float(bos_range_atr),
                "bos_body_atr": float(bos_body_atr), "bos_clv": float(bos_clv),
                "d_ema_atr": d_ema_f, "vwz": vwz_f, "atr_rank": atr_rank,
                "liq_asym": liq_asym, "sl_pct": sl_pct, "atr_r": atr / dist,
                "cost_r": cost_r_venue, "session": utc_session(entry_ts),
                "ema_aligned": bool(sig.get("ema233Aligned", True)),
                "markov_aligned": bool(sig.get("markovAligned", False)),
                "crowding_aligned": bool(sig.get("crowdingAligned", False)),
                "risk_mult": float(sig.get("riskMult") or 1.0),
                "open_r": arr[:, 0], "fav_r": arr[:, 1], "adv_r": arr[:, 2], "close_r": arr[:, 3],
            })
            sym_trades += 1
        coverage.append({"sym": sym, "cls": cls, "bars": len(bars), "source": series.source, "trades": sym_trades, "cost_bps": cbps})

    all_trades.sort(key=lambda t: (t["entry_ts"], -abs(t["z"]), t["sym"]))
    return all_trades, returns_map, coverage


def simulate_trade_exit(t: dict[str, Any], cfg: dict[str, Any]):
    o_r, f_r, a_r, c_r = t["open_r"], t["fav_r"], t["adv_r"], t["close_r"]
    be_trig = float(cfg.get("be_trigger_r", 0.0))
    be_lock = float(cfg.get("be_lock_r", 0.0))
    run_trig = float(cfg.get("runner_trigger_r", 0.0))
    run_floor = float(cfg.get("runner_floor_r", 0.0))
    run_atr = float(cfg.get("runner_atr_mult", 1.5))
    ts_bars = int(cfg.get("time_stop_bars", 0))
    ts_mfe = float(cfg.get("time_stop_min_mfe_r", 0.5))
    ts_only_neg = bool(cfg.get("time_stop_only_adverse", False))

    stop = -1.0
    mfe = 0.0
    mae = 0.0
    pending_time_exit = False
    c_marks = []
    f_marks = []
    n = len(o_r)
    for i in range(n):
        if o_r[i] <= stop:
            val = float(o_r[i])
            c_marks.append(val); f_marks.append(val)
            return val, i + 1, "GAP_STOP", mfe, min(mae, val), np.asarray(c_marks), np.asarray(f_marks)
        if pending_time_exit:
            val = float(o_r[i])
            c_marks.append(val); f_marks.append(val)
            return val, i + 1, "TIME_STOP", mfe, min(mae, val), np.asarray(c_marks), np.asarray(f_marks)
        mae = min(mae, float(a_r[i]))
        floor_i = max(stop, float(a_r[i]))
        if a_r[i] <= stop:
            c_marks.append(stop); f_marks.append(stop)
            return float(stop), i + 1, ("SL" if stop <= -1.0 + 1e-9 else "TRAIL_STOP"), mfe, mae, np.asarray(c_marks), np.asarray(f_marks)
        if f_r[i] >= TP_R:
            c_marks.append(TP_R); f_marks.append(floor_i)
            return TP_R, i + 1, "TP", max(mfe, TP_R), mae, np.asarray(c_marks), np.asarray(f_marks)
        mfe = max(mfe, float(f_r[i]))
        c_marks.append(float(c_r[i])); f_marks.append(floor_i)
        if be_trig > 0.0 and mfe >= be_trig:
            stop = max(stop, be_lock)
        if run_trig > 0.0 and mfe >= run_trig:
            chand = mfe - max(run_atr * float(t["atr_r"]), 0.5)
            stop = max(stop, run_floor, chand)
        if ts_bars > 0 and (i + 1) >= ts_bars and mfe < ts_mfe:
            if (not ts_only_neg) or c_r[i] <= 0.0:
                pending_time_exit = True
    val = float(c_r[-1]) if n else 0.0
    return val, n, "OPEN_MTM", mfe, mae, np.asarray(c_marks), np.asarray(f_marks)


def build_meta_predictions(trades, base_exits, l2: float = 10.0) -> list[float | None]:
    feats = np.asarray([
        [
            t["z"], t["bos_delay"], t["drift_r"], t["bos_range_atr"], t["bos_body_atr"], t["bos_clv"],
            0.0 if not math.isfinite(t["d_ema_atr"]) else t["d_ema_atr"],
            t["vwz"], t["atr_rank"], t["liq_asym"], t["sl_pct"] * 100.0,
            1.0 if t["side"] == "short" else 0.0, 1.0 if t["markov_aligned"] else 0.0,
        ]
        for t in trades
    ], dtype=float)
    exit_ts = [t["entry_ts"] + ex[1] * BAR_SEC for t, ex in zip(trades, base_exits)]
    resolved = [ex[2] in ("TP", "SL", "GAP_STOP") for ex in base_exits]
    labels = np.asarray([1.0 if ex[2] == "TP" else 0.0 for ex in base_exits], dtype=float)

    preds: list[float | None] = []
    last_fit_count = -1
    w_cur = mu_cur = sd_cur = None
    for idx, t in enumerate(trades):
        as_of = t["entry_ts"]
        elig = [j for j in range(idx) if resolved[j] and exit_ts[j] <= as_of]
        if len(elig) < 40:
            preds.append(None)
            continue
        if w_cur is None or (len(elig) - last_fit_count) >= 15:
            y = labels[elig]
            if y.min() == y.max():
                preds.append(None)
                continue
            X = feats[elig]
            mu_cur = np.nanmean(X, axis=0)
            sd_cur = np.maximum(np.nanstd(X, axis=0), 1e-6)
            Xn = np.column_stack([np.ones(len(elig)), np.nan_to_num((X - mu_cur) / sd_cur)])

            def obj(w):
                z = np.clip(Xn @ w, -30.0, 30.0)
                p = expit(z)
                loss = float(np.sum(np.logaddexp(0.0, z) - y * z) + 0.5 * l2 * np.sum(w[1:] ** 2))
                grad = Xn.T @ (p - y)
                grad[1:] += l2 * w[1:]
                return loss, grad

            opt = minimize(obj, np.zeros(Xn.shape[1]), jac=True, method="L-BFGS-B")
            if opt.success:
                w_cur = opt.x
            last_fit_count = len(elig)
        if w_cur is None:
            preds.append(None)
            continue
        x_now = np.r_[1.0, np.nan_to_num((feats[idx] - mu_cur) / sd_cur)]
        preds.append(float(expit(np.clip(x_now @ w_cur, -30.0, 30.0))))
    return preds


def passes_entry_filter(t, cfg, pred, is_bad_syms) -> bool:
    if cfg.get("short_only") and t["side"] != "short":
        return False
    if "max_z" in cfg and t["z"] > float(cfg["max_z"]):
        return False
    if "max_bos_delay" in cfg and t["bos_delay"] > float(cfg["max_bos_delay"]):
        return False
    if "max_bos_range_atr" in cfg and t["bos_range_atr"] > float(cfg["max_bos_range_atr"]):
        return False
    if "max_drift_r" in cfg and t["drift_r"] > float(cfg["max_drift_r"]):
        return False
    if "max_cost_r" in cfg and t["cost_r"] > float(cfg["max_cost_r"]):
        return False
    if "min_sl_pct" in cfg and t["sl_pct"] < float(cfg["min_sl_pct"]):
        return False
    if "max_ema_atr" in cfg and math.isfinite(t["d_ema_atr"]) and t["d_ema_atr"] > float(cfg["max_ema_atr"]):
        return False
    if "min_ema_atr" in cfg and math.isfinite(t["d_ema_atr"]) and t["d_ema_atr"] < float(cfg["min_ema_atr"]):
        return False
    if "max_abs_vwz" in cfg and abs(t["vwz"]) > float(cfg["max_abs_vwz"]):
        return False
    if "min_atr_rank" in cfg and t["atr_rank"] < float(cfg["min_atr_rank"]):
        return False
    if "avoid_session" in cfg and t["session"] == cfg["avoid_session"]:
        return False
    if cfg.get("drop_commodity") and t["cls"] == "COMMODITY":
        return False
    if cfg.get("is_quarantine") and t["sym"] in is_bad_syms:
        return False
    if "meta_cut" in cfg and pred is not None and pred < float(cfg["meta_cut"]):
        return False
    return True


def simulate_portfolio_split(
    trades, exits, preds, returns_map, cfg, is_bad_syms, t_begin: int, t_end: int, cost_mult: float,
    *, max_book_risk: float = 80.0, max_open_pos: int = 0, daily_dd_halt: float = 150.0, per_trade_risk: float = 20.0,
) -> dict[str, Any]:
    n_slots = max(1, (t_end - t_begin) // BAR_SEC)
    n_days = max(1, int(math.ceil((t_end - t_begin) / DAY_SEC)))
    slot_close = np.zeros(n_slots, dtype=float)
    slot_floor = np.zeros(n_slots, dtype=float)
    day_cash = np.zeros(n_days, dtype=float)
    day_exits: list[list[int]] = [[] for _ in range(n_days)]

    open_book = []
    admitted_r = []
    admitted_usd = []
    gross_tails = net_tails = offered = 0
    reasons: Counter[str] = Counter()
    skips: Counter[str] = Counter()

    use_factor_bucket = bool(cfg.get("factor_bucket", True))
    use_fx_ccy_cap = bool(cfg.get("fx_ccy_cap", False))
    corr_rho = float(cfg.get("corr_cap_rho", 0.0))

    for idx, (t, ex) in enumerate(zip(trades, exits)):
        entry_ts = t["entry_ts"]
        if not (t_begin <= entry_ts < t_end):
            continue
        offered += 1
        open_book = [o for o in open_book if o[0] > entry_ts]

        if not passes_entry_filter(t, cfg, preds[idx], is_bad_syms):
            skips["filter"] += 1
            continue

        z_abs = abs(t["z"])
        risk_usd = per_trade_risk if t["risk_mult"] > 1.05 else round(14.0 + max(0.0, min(1.0, (z_abs - 2.0) / 1.5)) * (per_trade_risk - 14.0), 2)

        if any(o[1] == t["sym"] and o[2] == t["side"] for o in open_book):
            skips["dup"] += 1; continue
        if max_open_pos > 0 and len(open_book) >= max_open_pos:
            skips["max_pos"] += 1; continue

        committed = sum(o[5] for o in open_book)
        slot_now = min(n_slots - 1, (entry_ts - t_begin) // BAR_SEC)
        day_start_slot = (slot_now // 48) * 48
        day_drop = max(0.0, -float(slot_close[day_start_slot:slot_now].sum()))
        if committed + risk_usd > max_book_risk + 1e-6:
            skips["book_cap"] += 1; continue
        if day_drop + committed + risk_usd > daily_dd_halt + 1e-6:
            skips["daily_budget"] += 1; continue

        bkt = t["bucket"]
        fam = _FACTOR_FAMILIES.get(bkt)
        if use_factor_bucket:
            if any(o[3] == bkt for o in open_book):
                skips["factor_bucket"] += 1; continue
            if fam and any(o[4] == fam for o in open_book):
                skips["factor_family"] += 1; continue

        my_ccy = fx_currencies(t["sym"], t["side"])
        if use_fx_ccy_cap and my_ccy:
            if any(c_leg in o[6] for o in open_book for c_leg in my_ccy):
                skips["fx_ccy_cap"] += 1; continue

        if corr_rho > 0.0:
            clash = False
            ra = returns_map.get(t["sym"])
            for o in open_book:
                rb = returns_map.get(o[1])
                if ra is None or rb is None:
                    continue
                rho = rolling_corr(ra, rb, entry_ts)
                if rho is not None and ((rho if o[2] == t["side"] else -rho) >= corr_rho):
                    clash = True; break
            if clash:
                skips["corr_cap"] += 1; continue

        gross_r, bars_held, reason, mfe, mae, c_marks, f_marks = ex
        max_slots_left = n_slots - slot_now
        if bars_held > max_slots_left:
            bars_held = max_slots_left
            c_marks = c_marks[:bars_held]; f_marks = f_marks[:bars_held]
            gross_r = float(c_marks[-1]) if bars_held else 0.0
            reason = "BOUNDARY_MTM"

        exit_ts = entry_ts + bars_held * BAR_SEC
        open_book.append((exit_ts, t["sym"], t["side"], bkt, fam, risk_usd, my_ccy))
        cost_r = t["cost_r"] * cost_mult
        net_r = gross_r - cost_r
        net_usd = net_r * risk_usd
        admitted_r.append(net_r); admitted_usd.append(net_usd)
        reasons[reason] += 1
        if gross_r < -1.0 - 1e-9: gross_tails += 1
        if net_r < -1.0 - 1e-9: net_tails += 1

        if bars_held > 0:
            c_usd = (c_marks - cost_r) * risk_usd
            f_usd = (f_marks - cost_r) * risk_usd
            prev = np.r_[0.0, c_usd[:-1]]
            sl = slice(slot_now, slot_now + bars_held)
            slot_close[sl] += c_usd - prev
            slot_floor[sl] += np.minimum(0.0, f_usd - prev)
            ex_day = min(n_days - 1, max(0, (exit_ts - 1 - t_begin) // DAY_SEC))
            if reason != "BOUNDARY_MTM":
                day_cash[ex_day] += net_usd
                day_exits[ex_day].append(-1 if net_r < 0 else 1)

    pad = n_days * 48 - n_slots
    sc = np.pad(slot_close, (0, max(0, pad)))[: n_days * 48].reshape(n_days, 48)
    sf = np.pad(slot_floor, (0, max(0, pad)))[: n_days * 48].reshape(n_days, 48)
    daily_mtm = sc.sum(axis=1)
    opening_flt = np.r_[0.0, (daily_mtm - day_cash).cumsum()[:-1]]
    day_floor = np.minimum(0.0, opening_flt + np.min(sc.cumsum(axis=1) - sc + sf, axis=1))
    max_exits_day = max((len(x) for x in day_exits), default=1)
    outcomes_mat = np.zeros((n_days, max(1, max_exits_day)), dtype=int)
    for d_i, evs in enumerate(day_exits):
        if evs:
            outcomes_mat[d_i, :len(evs)] = evs

    arr_r = np.asarray(admitted_r, dtype=float)
    arr_u = np.asarray(admitted_usd, dtype=float)
    running = np.cumsum(slot_close)
    peaks = np.maximum.accumulate(np.r_[0.0, running])[:-1]
    max_dd_usd = float(np.max(peaks - (np.r_[0.0, running[:-1]] + slot_floor))) if running.size else 0.0

    n = int(arr_r.size)
    wins = int((arr_r > 0).sum()) if n else 0
    loss_sum = float(abs(arr_u[arr_u < 0].sum())) if n else 0.0
    win_sum = float(arr_u[arr_u > 0].sum()) if n else 0.0
    pf = (win_sum / loss_sum) if loss_sum > 1e-9 else (float("inf") if win_sum > 0 else 0.0)
    d_sd = float(daily_mtm.std(ddof=1)) if n_days > 1 else 0.0
    sharpe = (float(daily_mtm.mean()) / d_sd * math.sqrt(252.0)) if d_sd > 1e-12 else 0.0
    down_sd = float(np.sqrt(np.mean(np.minimum(daily_mtm, 0.0) ** 2)))
    sortino = (float(daily_mtm.mean()) / down_sd * math.sqrt(252.0)) if down_sd > 1e-12 else 0.0
    hac_t, _ = mc.newey_west_hac_tstat(daily_mtm) if d_sd > 1e-12 else (0.0, 1.0)

    return {
        "n": n, "offered": offered, "wins": wins, "wr": round(wins / n, 4) if n else 0.0,
        "ev_r": round(float(arr_r.mean()), 4) if n else 0.0, "sum_r": round(float(arr_r.sum()), 2) if n else 0.0,
        "net_usd": round(float(arr_u.sum()), 2) if n else 0.0, "pf": round(pf, 3) if math.isfinite(pf) else None,
        "sharpe_ann": round(sharpe, 2), "sortino_ann": round(sortino, 2), "hac_t": round(float(hac_t), 2),
        "max_dd_usd": round(max_dd_usd, 2), "gross_tails": gross_tails, "net_tails": net_tails,
        "reasons": dict(reasons), "skips": dict(skips), "daily_mtm": daily_mtm,
        "tape": {"close": day_cash, "floor": day_floor, "outcomes": outcomes_mat},
    }


def run_mc_survival(tape, *, start_eq=5000.0, target_usd=200.0, daily_dd=150.0, trail_dd_pct=3.0, horizon_days=60, block_len=3.0, paths=MC_PATHS, seed=SEED):
    days = len(tape["close"])
    if days < 2:
        return {}
    rng = np.random.default_rng(seed)
    idx = rng.integers(days, size=(paths, horizon_days))
    restart = rng.random((paths, horizon_days)) < (1.0 / block_len)
    for col in range(1, horizon_days):
        idx[:, col] = np.where(restart[:, col], idx[:, col], (idx[:, col - 1] + 1) % days)

    cap = np.full(paths, start_eq, dtype=float)
    hwm = np.full(paths, start_eq, dtype=float)
    breached = np.zeros(paths, dtype=bool)
    passed = np.zeros(paths, dtype=bool)
    pass_day = np.zeros(paths, dtype=int)
    pass_trades = np.zeros(paths, dtype=int)
    cur_streak = np.zeros(paths, dtype=int)
    max_streak = np.zeros(paths, dtype=int)
    tot_trades = np.zeros(paths, dtype=int)

    trail_amt = start_eq * (trail_dd_pct / 100.0)
    target_eq = start_eq + target_usd

    for col in range(horizon_days):
        draw = idx[:, col]
        active = (~breached) & (~passed)
        if not active.any():
            break
        trough = tape["floor"][draw]
        hit_dd = active & ((trough <= -daily_dd) | (cap + trough <= hwm - trail_amt))
        breached |= hit_dd
        cap = np.where(hit_dd, cap + trough, np.where(active, cap + tape["close"][draw], cap))
        hwm = np.maximum(hwm, cap)
        for out_col in tape["outcomes"].T:
            ev = out_col[draw]
            taken = active & (ev != 0)
            cur_streak = np.where(taken, np.where(ev < 0, cur_streak + 1, 0), cur_streak)
            max_streak = np.maximum(max_streak, cur_streak)
            tot_trades += taken
        just_passed = active & (~breached) & (cap >= target_eq)
        passed |= just_passed
        pass_day[just_passed] = col + 1
        pass_trades[just_passed] = tot_trades[just_passed]

    losses = start_eq - cap
    return {
        "pass_prob": round(float(passed.mean()), 4), "breach_prob": round(float(breached.mean()), 4),
        "median_days": round(float(np.median(pass_day[passed])), 1) if passed.any() else None,
        "median_trades": round(float(np.median(pass_trades[passed])), 1) if passed.any() else None,
        "p_streak_ge5": round(float((max_streak >= 5).mean()), 4),
        "var95_loss": round(float(np.quantile(losses, 0.95)), 2),
        "cvar99_loss": round(float(np.sort(losses)[-max(1, paths // 100):].mean()), 2),
    }


def main() -> int:
    t0 = time.time()
    cfg_json = json.loads((ROOT / "data" / "macro_narrative.json").read_text(encoding="utf-8"))
    syms = [k.upper() for k, v in (cfg_json.get("assets") or {}).items() if isinstance(v, dict)]
    print(f"[study] building 30m panel across {len(syms)} narrative symbols...", flush=True)
    trades, returns_map, coverage = collect_panel_trades(syms)
    print(f"[study] collected {len(trades)} signals across {sum(1 for c in coverage if c.get('trades',0)>0)} symbols in {time.time()-t0:.1f}s", flush=True)

    ts_all = np.asarray([t["entry_ts"] for t in trades], dtype=np.int64)
    t_start = int(ts_all.min())
    t_is_end = int(np.quantile(ts_all, 0.50))
    t_val_end = int(np.quantile(ts_all, 0.75))
    t_end = int(ts_all.max()) + BAR_SEC
    splits = {"IS": (t_start, t_is_end), "VAL": (t_is_end, t_val_end), "OOS": (t_val_end, t_end)}
    for nm, (a, b) in splits.items():
        cnt = int(((ts_all >= a) & (ts_all < b)).sum())
        print(f"  split {nm}: {pd.Timestamp(a, unit='s', tz='UTC')} -> {pd.Timestamp(b, unit='s', tz='UTC')} ({(b-a)/DAY_SEC:.1f}d, n={cnt})", flush=True)

    base_exits = [simulate_trade_exit(t, {}) for t in trades]
    is_sym_r: dict[str, list[float]] = defaultdict(list)
    for t, ex in zip(trades, base_exits):
        if t_start <= t["entry_ts"] < t_is_end and ex[2] in ("TP", "SL", "GAP_STOP"):
            is_sym_r[t["sym"]].append(ex[0] - 2.0 * t["cost_r"])
    is_bad_syms = {s for s, rs in is_sym_r.items() if len(rs) >= 8 and float(np.mean(rs)) < -0.20}
    print(f"[study] IS-only quarantined symbols: {sorted(is_bad_syms)}", flush=True)

    meta_preds = build_meta_predictions(trades, base_exits, l2=10.0)

    CANDIDATES = {
        "baseline_hold": {},
        "cost_r_le_0.14": {"max_cost_r": 0.14},
        "cost_r_le_0.18": {"max_cost_r": 0.18},
        "sl_pct_ge_0.25": {"min_sl_pct": 0.0025},
        "drift_le_0.50": {"max_drift_r": 0.50},
        "bos_range_le_1.5": {"max_bos_range_atr": 1.5},
        "bos_delay_le_6": {"max_bos_delay": 6},
        "bos_delay_le_8": {"max_bos_delay": 8},
        "z_cap_3.5": {"max_z": 3.5},
        "z_cap_4.0": {"max_z": 4.0},
        "z_cap_4.5": {"max_z": 4.5},
        "ema_ext_le_25": {"max_ema_atr": 25.0},
        "ema_ext_ge_6": {"min_ema_atr": 6.0},
        "vwz_le_2.0": {"max_abs_vwz": 2.0},
        "atr_rank_ge_0.25": {"min_atr_rank": 0.25},
        "short_only": {"short_only": True},
        "drop_commodity": {"drop_commodity": True},
        "is_quarantine": {"is_quarantine": True},
        "avoid_late_utc": {"avoid_session": "Late"},
        "avoid_ny_open": {"avoid_session": "NY_Open"},
        "fx_ccy_cap": {"fx_ccy_cap": True},
        "corr_rho_0.65": {"corr_cap_rho": 0.65},
        "corr_rho_0.75": {"corr_cap_rho": 0.75},
        "fx_ccy+corr_0.70": {"fx_ccy_cap": True, "corr_cap_rho": 0.70},
        "stag_8b_0.5R": {"time_stop_bars": 8, "time_stop_min_mfe_r": 0.5},
        "stag_8b_0.5R_adv": {"time_stop_bars": 8, "time_stop_min_mfe_r": 0.5, "time_stop_only_adverse": True},
        "stag_12b_0.5R": {"time_stop_bars": 12, "time_stop_min_mfe_r": 0.5},
        "stag_16b_0.5R": {"time_stop_bars": 16, "time_stop_min_mfe_r": 0.5},
        "be_1.00_0.05": {"be_trigger_r": 1.0, "be_lock_r": 0.05},
        "be_1.25_0.05": {"be_trigger_r": 1.25, "be_lock_r": 0.05},
        "be_1.50_0.05": {"be_trigger_r": 1.50, "be_lock_r": 0.05},
        "live_trail_2.00": {"be_trigger_r": 2.0, "be_lock_r": 0.35, "runner_trigger_r": 2.75, "runner_floor_r": 1.5},
        "meta_p_0.25": {"meta_cut": 0.25},
        "meta_p_0.30": {"meta_cut": 0.30},
        "meta_p_0.35": {"meta_cut": 0.35},
    }

    PERTURBED = dict(CANDIDATES)
    for name, c in CANDIDATES.items():
        for k, v in c.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                for fac in (0.8, 1.2):
                    nv = max(1, int(round(v * fac))) if isinstance(v, int) else round(v * fac, 4)
                    PERTURBED[f"{name}:{k}*{fac}"] = {**c, k: nv}

    n_trials = len(PERTURBED)
    print(f"[study] evaluating {len(CANDIDATES)} primary ({n_trials} total w/ +-20%)...", flush=True)

    exit_cache = {}
    def get_exits(cfg):
        ek = tuple(sorted((k, cfg[k]) for k in ("be_trigger_r","be_lock_r","runner_trigger_r","runner_floor_r","runner_atr_mult","time_stop_bars","time_stop_min_mfe_r","time_stop_only_adverse") if k in cfg))
        if not ek:
            return base_exits
        if ek not in exit_cache:
            exit_cache[ek] = [simulate_trade_exit(t, cfg) for t in trades]
        return exit_cache[ek]

    results = {}
    for name, cfg in PERTURBED.items():
        exs = get_exits(cfg)
        rec = {"cfg": cfg}
        for sp_nm, (a, b) in splits.items():
            for cm in (1.0, 2.0):
                sim = simulate_portfolio_split(trades, exs, meta_preds, returns_map, cfg, is_bad_syms, a, b, cm)
                dm = sim.pop("daily_mtm")
                tape = sim.pop("tape")
                sim["dsr"] = round(float(mc.deflated_sharpe_ratio(dm, n_trials=n_trials)), 4) if dm.std() > 1e-12 else 0.0
                if sp_nm == "OOS" and cm == 2.0 and (":" not in name):
                    sim["mc_2x"] = run_mc_survival(tape)
                elif sp_nm == "OOS" and cm == 1.0 and (":" not in name):
                    sim["mc_1x"] = run_mc_survival(tape)
                rec[f"{sp_nm}_{int(cm)}x"] = sim
        results[name] = rec

    print(f"\n{'Candidate':20} {'IS2x$':>7} {'VL2x$':>7} {'OO1x$':>7} {'OO2x$':>7} {'OO_n':>4} {'WR%':>5} {'PF2x':>5} {'EV2xR':>6} {'SR':>5} {'DSR':>5} {'HACt':>5} {'DD$':>6} {'MC200':>6} {'MCBr':>5} {'+-20%OO2x':>15}")
    for name in CANDIDATES:
        r = results[name]
        o = r["OOS_2x"]
        pvals = [results[k]["OOS_2x"]["net_usd"] for k in results if k.startswith(name + ":")]
        prng = f"[{min(pvals):.0f},{max(pvals):.0f}]" if pvals else "-"
        mc2 = o.get("mc_2x") or {}
        print(f"{name:20} {r['IS_2x']['net_usd']:7.1f} {r['VAL_2x']['net_usd']:7.1f} {r['OOS_1x']['net_usd']:7.1f} {o['net_usd']:7.1f} {o['n']:4d} {o['wr']*100:5.1f} {(o['pf'] or 0):5.2f} {o['ev_r']:6.3f} {o['sharpe_ann']:5.2f} {o['dsr']:5.3f} {o['hac_t']:5.2f} {o['max_dd_usd']:6.1f} {mc2.get('pass_prob',0)*100:5.1f}% {mc2.get('breach_prob',0)*100:4.1f}% {prng:>15}")

    b_is, b_vl = results["baseline_hold"]["IS_2x"], results["baseline_hold"]["VAL_2x"]
    is_val_winners = [
        nm for nm in CANDIDATES if nm != "baseline_hold"
        and results[nm]["IS_2x"]["ev_r"] > b_is["ev_r"]
        and results[nm]["VAL_2x"]["ev_r"] > b_vl["ev_r"]
        and results[nm]["IS_2x"]["net_usd"] >= b_is["net_usd"] * 0.85
        and results[nm]["VAL_2x"]["net_usd"] >= b_vl["net_usd"] * 0.85
    ]
    print("\n[study] Strictly IS+VAL positive EV & >=85% Net$ winners:", is_val_winners)

    composites = {
        "comp_fxccy+short": {"fx_ccy_cap": True, "short_only": True},
        "comp_fxccy+cost018": {"fx_ccy_cap": True, "max_cost_r": 0.18},
        "comp_fxccy+nocomm": {"fx_ccy_cap": True, "drop_commodity": True},
        "comp_fxccy+nocomm+short": {"fx_ccy_cap": True, "drop_commodity": True, "short_only": True},
        "comp_fxccy+stag8_adv": {"fx_ccy_cap": True, "time_stop_bars": 8, "time_stop_min_mfe_r": 0.5, "time_stop_only_adverse": True},
    }
    print("\n=== COMPOSITES ===")
    for cname, ccfg in composites.items():
        exs = get_exits(ccfg)
        crec = {"cfg": ccfg}
        for sp_nm, (a, b) in splits.items():
            for cm in (1.0, 2.0):
                sim = simulate_portfolio_split(trades, exs, meta_preds, returns_map, ccfg, is_bad_syms, a, b, cm)
                dm = sim.pop("daily_mtm"); tape = sim.pop("tape")
                sim["dsr"] = round(float(mc.deflated_sharpe_ratio(dm, n_trials=n_trials + len(composites))), 4) if dm.std() > 1e-12 else 0.0
                if sp_nm == "OOS" and cm == 2.0: sim["mc_2x"] = run_mc_survival(tape)
                elif sp_nm == "OOS" and cm == 1.0: sim["mc_1x"] = run_mc_survival(tape)
                crec[f"{sp_nm}_{int(cm)}x"] = sim
        results[cname] = crec
        o = crec["OOS_2x"]; mc2 = o.get("mc_2x") or {}
        print(f"{cname:24} IS2x={crec['IS_2x']['net_usd']:7.1f} VL2x={crec['VAL_2x']['net_usd']:7.1f} OO1x={crec['OOS_1x']['net_usd']:7.1f} OO2x={o['net_usd']:7.1f} n={o['n']:3d} WR={o['wr']*100:4.1f}% PF2x={(o['pf'] or 0):4.2f} EV2x={o['ev_r']:6.3f} DSR={o['dsr']:5.3f} DD={o['max_dd_usd']:5.1f} MC200={mc2.get('pass_prob',0)*100:5.1f}% Br={mc2.get('breach_prob',0)*100:4.1f}%")

    print("\n=== PANEL FEATURE FORENSICS (SL vs TP) ===")
    feat_rows = [
        {"win": ex[2] == "TP", "z": t["z"], "bos_delay": t["bos_delay"], "bos_range_atr": t["bos_range_atr"],
         "bos_body_atr": t["bos_body_atr"], "d_ema_atr": t["d_ema_atr"], "vwz": abs(t["vwz"]),
         "atr_rank": t["atr_rank"], "sl_pct": t["sl_pct"] * 100.0, "cost_r": t["cost_r"]}
        for t, ex in zip(trades, base_exits) if ex[2] in ("TP", "SL", "GAP_STOP")
    ]
    fdf = pd.DataFrame(feat_rows)
    for col in ("z","bos_delay","bos_range_atr","bos_body_atr","d_ema_atr","vwz","atr_rank","sl_pct","cost_r"):
        w_med = fdf.loc[fdf["win"], col].median(); l_med = fdf.loc[~fdf["win"], col].median()
        print(f"  {col:16}: TP_med={w_med:7.3f}  SL_med={l_med:7.3f}  diff={l_med-w_med:+7.3f}")

    out_path = ROOT / "liquidation_terminal" / "reports" / "z2_loss_avoidance_2026-12-17.json"
    out_path.write_text(json.dumps({
        "generated_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "n_signals": len(trades), "n_trials": n_trials + len(composites),
        "splits": splits, "is_quarantined_syms": sorted(is_bad_syms),
        "is_val_winners": is_val_winners, "results": results, "coverage": coverage,
    }, indent=1), encoding="utf-8")
    print(f"[study] saved {out_path} in {time.time()-t0:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

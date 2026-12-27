#!/usr/bin/env python3
"""R3 — Portfolio construction, CFT barrier/payout control, and execution-realism engine.

`sim_v2` is a strict superset of `canonical_mtm_simulator.simulate`:
  * identical event order (funding -> admissions at op[gi] -> gap-aware SL-first exits -> marks)
  * identical breach latches via coinglass_live_3058.core9_rules
  * with all new hooks disabled it reproduces `cm.simulate` exactly (asserted in r3_validate).

New hooks
---------
size_mode    : 'heuristic' | 'invvol' | 'rp' | 'voltgt' | 'beta_budget'
cost_tier    : None | 'cft'(6.5bp) | 'bf'(2.4bp) | float bp round-trip override
delay_bars   : 0 = fill at the bar whose open follows the signal (faithful)
               1 = fill one bar later (conservative execution-delay stress)
payout       : None | dict(policy='monthly'|'biweekly'|'threshold'|'partial',
                           threshold_usd=..., leave_buffer_pct=...)
phase_sizing : None | dict(k=..., lo=..., hi=..., kind='cushion'|'flat_near_target')
"""
from __future__ import annotations

import math
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from coinglass_live_3058 import core9_rules as c9r

CFT = dict(start=5000.0, p1=0.08, p2=0.05, dll=0.05, sdd=0.10, split=0.80, fee=50.0,
           reset_fee=50.0, floor=4500.0)


# ───────────────────────────── payout / phase state machine ─────────────────────────────
@dataclass
class PayoutState:
    policy: str = "monthly"
    threshold_usd: float = 250.0
    leave_buffer_pct: float = 0.0
    phase: str = "P1"
    cash: float = 0.0   # gross cash banked; withdrawal fee is charged per payout in net_cash
    payouts: int = 0
    resets: int = 0
    p1_day: str = ""
    p2_day: str = ""
    pay_log: list = field(default_factory=list)
    zero_month_streak_max: int = 0
    zero_streak: int = 0
    month_paid: dict = field(default_factory=dict)
    cur_month: str = ""

    def context(self, eq: float) -> tuple[str, float]:
        """Return (phase, cushion_pct_below_start)."""
        return self.phase, (eq - CFT["floor"]) / CFT["start"]


def _do_payout(st: PayoutState, eq: float, day_key: str) -> float:
    """Bank 80% of profit above $5,000, reset account to $5,000 (+ optional buffer)."""
    if eq <= CFT["start"] + 1e-9:
        st.zero_streak += 1
        st.zero_month_streak_max = max(st.zero_month_streak_max, st.zero_streak)
        st.month_paid[day_key[:7]] = 0.0
        return eq
    profit = eq - CFT["start"] * (1.0 + st.leave_buffer_pct)
    if profit <= 0:
        st.zero_streak += 1
        st.zero_month_streak_max = max(st.zero_month_streak_max, st.zero_streak)
        st.month_paid[day_key[:7]] = 0.0
        return eq
    cash = profit * CFT["split"]
    st.cash += cash
    st.payouts += 1
    st.zero_streak = 0
    st.month_paid[day_key[:7]] = st.month_paid.get(day_key[:7], 0.0) + cash
    st.pay_log.append({"day": day_key, "eq": round(eq, 2), "cash": round(cash, 2)})
    return CFT["start"] * (1.0 + st.leave_buffer_pct)


def payout_step(st: PayoutState, eq: float, day_key: str, prev_day_key: str) -> float:
    """Called once per UTC day close. Returns the (possibly reset) account equity."""
    new_eq = eq
    if st.policy == "monthly":
        if prev_day_key and day_key[:7] != prev_day_key[:7]:
            new_eq = _do_payout(st, eq, prev_day_key)
    elif st.policy == "biweekly":
        if prev_day_key and (day_key[:7] != prev_day_key[:7]
                             or int(day_key[8:10]) in (1, 16)):
            new_eq = _do_payout(st, eq, prev_day_key)
    elif st.policy == "threshold":
        if st.phase == "FUNDED" and eq - CFT["start"] >= st.threshold_usd:
            new_eq = _do_payout(st, eq, day_key)
    elif st.policy == "partial":
        if st.phase == "FUNDED" and eq - CFT["start"] >= st.threshold_usd:
            profit = eq - CFT["start"]
            st.cash += profit * CFT["split"]
            st.payouts += 1
            st.month_paid[day_key[:7]] = st.month_paid.get(day_key[:7], 0.0) + profit * CFT["split"]
            st.pay_log.append({"day": day_key, "eq": round(eq, 2), "cash": round(profit * CFT["split"], 2)})
            new_eq = eq - profit * (1.0 - st.leave_buffer_pct)
            st.zero_streak = 0
    st.cur_month = day_key[:7]
    return new_eq


# ───────────────────────────── volatility / beta pre-computation ─────────────────────────────
def add_risk_features(panel: dict, grid_ts: np.ndarray) -> None:
    """Attach causal 1H ATR% and 60-bar BTC beta to every symbol panel (in place)."""
    btc = panel.get("BTC")
    if btc is None:
        return
    bcl = btc["cl"].astype(float)
    bret = np.zeros(len(bcl))
    bret[1:] = np.where((bcl[:-1] > 0) & np.isfinite(bcl[:-1]) & np.isfinite(bcl[1:]),
                        bcl[1:] / bcl[:-1] - 1.0, 0.0)
    var_b = np.full(len(bcl), np.nan)
    for i in range(60, len(bcl)):
        var_b[i] = float(np.var(bret[i - 60:i]))
    for sym, ps in panel.items():
        cl = ps["cl"].astype(float)
        hi = ps["hi"].astype(float)
        lo = ps["lo"].astype(float)
        tr = np.zeros(len(cl))
        good = np.isfinite(hi) & np.isfinite(lo) & np.isfinite(cl)
        prev_c = np.roll(cl, 1)
        tr = np.where(good, np.maximum(hi - lo, np.maximum(np.abs(hi - prev_c), np.abs(lo - prev_c))), np.nan)
        tr[0] = np.nan
        atr = np.full(len(cl), np.nan)
        a = np.nan
        for i in range(len(cl)):
            if np.isfinite(tr[i]):
                a = tr[i] if not np.isfinite(a) else (a * 13.0 + tr[i]) / 14.0
            atr[i] = a
        ps["atr_pct"] = np.where((cl > 0) & np.isfinite(atr), atr / cl, np.nan)
        if sym == "BTC":
            ps["beta"] = np.ones(len(cl))
            continue
        ret = np.zeros(len(cl))
        ret[1:] = np.where((cl[:-1] > 0) & np.isfinite(cl[:-1]) & np.isfinite(cl[1:]),
                           cl[1:] / cl[:-1] - 1.0, 0.0)
        beta = np.full(len(cl), np.nan)
        for i in range(60, len(cl)):
            vb = var_b[i]
            if not np.isfinite(vb) or vb <= 1e-14:
                beta[i] = np.nan
                continue
            beta[i] = float(np.cov(ret[i - 60:i], bret[i - 60:i])[0, 1] / vb)
        ps["beta"] = np.where(np.isfinite(beta), np.clip(beta, -3.0, 3.0), 1.0)


def rolling_median_nan(x: np.ndarray, win: int = 120) -> np.ndarray:
    out = np.full(len(x), np.nan)
    for i in range(len(x)):
        s = x[max(0, i - win + 1):i + 1]
        s = s[np.isfinite(s)]
        if s.size:
            out[i] = float(np.median(s))
    return out


# ───────────────────────────── the simulator ─────────────────────────────
def sim_v2(grid_ts: np.ndarray, panel: dict, cands: list, cfg: c9r.RulesConfig, *,
           t_start_idx: int = 0, t_end_idx: int | None = None,
           size_mode: str = "heuristic",
           cost_tier: str | float | None = None,
           delay_bars: int = 0,
           payout: dict | None = None,
           phase_sizing: dict | None = None,
           lane_weight_mode: str = "fixed",
           bankroll_floor_stop: float | None = None,
           invvol_clip: tuple[float, float] = (0.4, 1.8),
           risk_scale: float = 1.0) -> dict[str, Any]:
    n_tot = len(grid_ts) if t_end_idx is None else min(len(grid_ts), t_end_idx)
    n_bars = n_tot - t_start_idx
    if n_bars <= 0:
        raise ValueError("empty window")

    # --- optional candidate transforms -----------------------------------------------
    if cost_tier is not None:
        bp = None if isinstance(cost_tier, str) else float(cost_tier)
        tier = {"cft": 6.5, "bf": 2.4, "stress": 14.5}.get(cost_tier, bp) if not isinstance(cost_tier, float) else bp
        cands = [type(c)(**{**c.__dict__, "fee_bp_rt": float(tier)}) for c in cands]
    if delay_bars:
        cands = [type(c)(**{**c.__dict__, "entry_bar": c.entry_bar + delay_bars}) for c in cands]

    by_bar: dict[int, list] = {}
    for c in cands:
        if t_start_idx <= c.entry_bar < n_tot:
            by_bar.setdefault(c.entry_bar, []).append(c)

    bal = float(cfg.start_usd)
    peak_eq = bal
    day_key, _ = c9r.cft_day_key_and_boundary(int(grid_ts[t_start_idx]), offset_sec=300)
    day_open_ref = bal
    daily_breached_day = ""
    static_breached = False
    breach_reason = ""
    daily_breach_days: set[str] = set()
    daily_breach_days_ib: set[str] = set()
    static_breach_ib = False
    static_breach_day = ""

    open_pos: list[dict] = []
    closed: list[dict] = []
    bar_entries_4h: dict[int, int] = {}
    veto_counts: dict[str, int] = {}

    eq_close = np.empty(n_bars)
    eq_worst = np.empty(n_bars)
    eq_strat_c = np.empty(n_bars)   # intrinsic risk path (ignores payout resets)
    eq_strat_w = np.empty(n_bars)
    cum_pnl = 0.0
    days_arr: list[str] = []
    day_open_arr = {day_key: bal}
    day_min_close = {day_key: bal}
    day_min_worst = {day_key: bal}
    day_end_eq: dict[str, float] = {}

    ps_state = PayoutState(**{k: v for k, v in (payout or {}).items()}) if payout else None
    prev_day_key = day_key

    # running lane vol for risk-parity / vol targeting
    lane_r: dict[str, list[float]] = {}
    port_day_rets: list[float] = []

    def lane_vol(venue: str) -> float:
        v = lane_r.get(venue, [])
        if len(v) < 8:
            return math.nan
        return float(np.std(v[-60:], ddof=1))

    for step_i, gi in enumerate(range(t_start_idx, n_tot)):
        ts_now = int(grid_ts[gi])
        off_s = 300 if cfg.daily_ref_mode == "BALANCE" else 0
        cur_dk, _ = c9r.cft_day_key_and_boundary(ts_now, offset_sec=off_s)
        if cur_dk != day_key:
            # ── payout / phase bookkeeping at the first bar of the new UTC day ──
            if ps_state is not None:
                eq_prev = day_end_eq.get(day_key, bal)
                new_eq = payout_step(ps_state, eq_prev, cur_dk, day_key)
                if abs(new_eq - eq_prev) > 1e-9:
                    bal = new_eq
                    peak_eq = bal
                if ps_state.phase == "P1" and eq_prev >= CFT["start"] * (1 + CFT["p1"]):
                    ps_state.phase = "P2"
                    ps_state.p1_day = cur_dk
                    bal = CFT["start"]
                    peak_eq = bal
                elif ps_state.phase == "P2" and eq_prev >= CFT["start"] * (1 + CFT["p2"]):
                    ps_state.phase = "FUNDED"
                    ps_state.p2_day = cur_dk
                    bal = CFT["start"]
                    peak_eq = bal
            prev_day_key = day_key
            day_key = cur_dk
            if cfg.daily_ref_mode == "BALANCE":
                day_open_ref = bal
            else:
                prev_eq = eq_close[step_i - 1] if step_i > 0 else bal
                day_open_ref = max(bal, prev_eq)
            day_open_arr[day_key] = day_open_ref
            day_min_close[day_key] = day_open_ref
            day_min_worst[day_key] = day_open_ref

        # 1) funding at bar open
        if ts_now % 28800 == 0 and open_pos:
            for p in open_pos:
                psd = panel.get(p["sym"])
                if psd is None:
                    continue
                if p["is_crypto"]:
                    fb = float(psd["fb"][gi])
                    if math.isfinite(fb) and fb != 0.0:
                        f_usd = -p["sgn"] * (fb / 10000.0) * p["notional"]
                        p["fund_usd"] += f_usd
                        bal += f_usd
                        cum_pnl += f_usd
                else:
                    f_usd = -(p["swap_8h"] / 10000.0) * p["notional"]
                    p["fund_usd"] += f_usd
                    bal += f_usd
                    cum_pnl += f_usd

        # 2) admissions at bar open
        bar_cands = by_bar.get(gi)
        if bar_cands:
            open_pnl_at_op = 0.0
            for p in open_pos:
                op_m = float(panel[p["sym"]]["op"][gi])
                if math.isfinite(op_m):
                    open_pnl_at_op += ((p["sgn"] * (op_m - p["ep"])) / p["dist"]) * p["risk_usd"]
                else:
                    open_pnl_at_op += float(p["last_pnl"])
            eq_op = bal + open_pnl_at_op
            d_br_o, s_br_o, b_rsn_o, *_ = c9r.evaluate_breaches(
                eq_op, day_open_ref, cur_dk, static_breached, daily_breached_day, breach_reason, cfg)
            if d_br_o:
                daily_breached_day = cur_dk
                daily_breach_days.add(cur_dk)
            if s_br_o and not static_breached:
                static_breach_day = cur_dk
            static_breached = s_br_o
            breach_reason = b_rsn_o

            bar_4h_t0 = (ts_now // 14400) * 14400
            for c in bar_cands:
                # counters recomputed per candidate (identical to canonical simulate())
                active_cnt = active_heat = s_cnt = l_cnt = cs_cnt = cl_cnt = 0
                beta_risk = 0.0
                open_syms: dict[str, str] = {}
                for q in open_pos:
                    open_syms[q["sym"]] = q["venue"]
                    if not c9r.is_stop_risk_free(q["side"], q["ep"], q["sl_cur"]):
                        active_cnt += 1
                        active_heat += q["risk_usd"]
                        beta_risk += abs(q.get("beta", 1.0)) * q["risk_usd"]
                        if q["side"] == "short":
                            s_cnt += 1
                            cs_cnt += int(q["is_crypto"])
                        else:
                            l_cnt += 1
                            cl_cnt += int(q["is_crypto"])
                psd = panel.get(c.sym)
                if psd is None:
                    continue
                ep = float(psd["op"][gi])
                if not math.isfinite(ep) or ep <= 0:
                    continue
                sgn = 1.0 if c.side == "long" else -1.0
                dist = abs(c.raw_entry_px - c.sl_orig)
                if dist <= 1e-12:
                    continue
                sl_px = ep - sgn * dist
                if (sgn > 0 and sl_px >= ep) or (sgn < 0 and sl_px <= ep):
                    continue

                pstate = c9r.PaperState(
                    balance_usd=bal, equity_usd=eq_op, peak_equity_usd=max(peak_eq, eq_op),
                    day_key=cur_dk, day_open_ref_usd=day_open_ref,
                    daily_breached=(daily_breached_day == cur_dk), static_breached=static_breached,
                    breach_reason=breach_reason, open_cnt=len(open_pos), active_risk_cnt=active_cnt,
                    active_heat_usd=active_heat, short_risk_cnt=s_cnt, long_risk_cnt=l_cnt,
                    crypto_short_cnt=cs_cnt, crypto_long_cnt=cl_cnt,
                    bar_entries_4h=bar_entries_4h.get(bar_4h_t0, 0), open_syms=open_syms)
                alloc, tot_mult, veto = c9r.admit(
                    pstate, c9r.AdmitIntent(venue=c.venue, sym=c.sym, side=c.side, is_crypto=c.is_crypto), cfg)
                if veto:
                    vk = veto.split(" (")[0]
                    veto_counts[vk] = veto_counts.get(vk, 0) + 1
                    continue

                # ---- sizing hooks ------------------------------------------------
                mult = 1.0
                if size_mode == "invvol":
                    # strictly causal: use the last CLOSED bar (gi-1); bar gi's ATR needs its own H/L/C
                    j_atr = max(0, gi - 1)
                    ap = float(psd["atr_pct"][j_atr]) if "atr_pct" in psd else np.nan
                    if math.isfinite(ap) and ap > 0:
                        med = float(psd["_med_atr"][j_atr]) if "_med_atr" in psd else np.nan
                        if math.isfinite(med) and med > 0:
                            mult = float(np.clip(med / ap, invvol_clip[0], invvol_clip[1]))
                elif size_mode == "rp":
                    lv = lane_vol(c.venue)
                    if math.isfinite(lv) and lv > 1e-6:
                        typical = 0.6      # ~typical daily R-vol of a lane
                        mult = float(np.clip(typical / lv, 0.4, 1.8))
                elif size_mode == "voltgt":
                    if len(port_day_rets) >= 20:
                        rv = float(np.std(port_day_rets[-60:], ddof=1) * math.sqrt(365))
                        if rv > 1e-6:
                            mult = float(np.clip(0.55 / rv, 0.5, 1.6))
                if risk_scale != 1.0:
                    mult *= risk_scale
                if phase_sizing and ps_state is not None:
                    cushion = (eq_op - CFT["floor"]) / CFT["start"]
                    if phase_sizing.get("kind", "cushion") == "cushion":
                        k = float(phase_sizing.get("k", 1.0))
                        mult *= float(np.clip(k * (cushion - 0.02) / 0.06, phase_sizing.get("lo", 0.5),
                                              phase_sizing.get("hi", 1.6)))
                    else:  # flat_near_target
                        if ps_state.phase == "P1" and eq_op >= 5300:
                            mult *= 0.5
                        elif ps_state.phase == "P2" and eq_op >= 5200:
                            mult *= 0.5
                if abs(mult - 1.0) > 1e-12:
                    alloc = round(alloc * mult, 2)
                    rem_heat = max(0.0, eq_op * cfg.max_heat_pct - active_heat)
                    alloc = min(alloc, rem_heat)
                    if alloc < max(10.0, 0.35 * eq_op * cfg.base_unit_pct):
                        continue
                if alloc <= 0:
                    continue
                if size_mode == "beta_budget":
                    beta = float(psd["beta"][max(0, gi - 1)]) if "beta" in psd else 1.0
                    if math.isfinite(beta):
                        budget = cfg.max_heat_pct * 1.0 * max(bal, 500.0)
                        if beta_risk + abs(beta) * alloc > budget:
                            veto_counts["BTC-beta budget"] = veto_counts.get("BTC-beta budget", 0) + 1
                            continue
                        beta_risk += abs(beta) * alloc

                notional = alloc / max(1e-9, dist / ep)
                entry_fee = (0.5 * c.fee_bp_rt / 10000.0) * notional
                bal -= entry_fee
                eq_op -= entry_fee
                cum_pnl -= entry_fee
                open_pos.append({
                    "venue": c.venue, "sym": c.sym, "side": c.side, "is_crypto": c.is_crypto,
                    "sgn": sgn, "entry_bar": gi, "ep": ep, "dist": dist, "sl_orig": sl_px,
                    "sl_cur": sl_px, "tp_px": ep + sgn * c.tp_r * dist, "tr_atr": c.tr_atr,
                    "tr_at": c.tr_at, "floor_r": c.floor_r, "atr_e": c.atr_e,
                    "ec_bars": c.early_cut_bars, "ec_mfe": c.early_cut_mfe, "max_bars": c.max_bars,
                    "best_px": ep, "mfe_r": 0.0, "risk_usd": alloc, "notional": notional,
                    "fee_bp_rt": c.fee_bp_rt, "sl_slip_r": c.sl_slip_r, "swap_8h": c.swap_bp_8h,
                    "entry_fee_usd": entry_fee, "fund_usd": 0.0, "last_pnl": 0.0, "mult": tot_mult,
                    "phase": (ps_state.phase if ps_state else ""),
                    "beta": float(psd["beta"][max(0, gi - 1)]) if "beta" in psd and math.isfinite(psd["beta"][max(0, gi - 1)]) else 1.0,
                })
                bar_entries_4h[bar_4h_t0] = bar_entries_4h.get(bar_4h_t0, 0) + 1
                active_cnt += 1
                active_heat += alloc

        # 3) exits
        still_open: list[dict] = []
        worst_open_pnl = 0.0
        close_open_pnl = 0.0
        for p in open_pos:
            psd = panel[p["sym"]]
            op_v = float(psd["op"][gi])
            hi_v = float(psd["hi"][gi])
            lo_v = float(psd["lo"][gi])
            cl_v = float(psd["cl"][gi])
            if not (math.isfinite(op_v) and math.isfinite(hi_v) and math.isfinite(lo_v) and math.isfinite(cl_v)):
                still_open.append(p)
                continue
            sgn, ep, dist, risk_usd = p["sgn"], p["ep"], p["dist"], p["risk_usd"]
            sl_c, tp_px = p["sl_cur"], p["tp_px"]
            hb = gi - p["entry_bar"] + 1
            exit_px = None
            reason = ""
            stop_hit = False
            if (sgn > 0 and lo_v <= sl_c) or (sgn < 0 and hi_v >= sl_c):
                exit_px = min(sl_c, op_v) if sgn > 0 else max(sl_c, op_v)
                reason, stop_hit = "SL", True
            elif (sgn > 0 and hi_v >= tp_px) or (sgn < 0 and lo_v <= tp_px):
                exit_px, reason = tp_px, "TP"
            else:
                p["best_px"] = max(p["best_px"], hi_v) if sgn > 0 else min(p["best_px"], lo_v)
                mfe_r = max(p["mfe_r"], ((p["best_px"] - ep) * sgn) / dist)
                p["mfe_r"] = mfe_r
                if p["tr_atr"] > 0.0 and mfe_r >= p["tr_at"]:
                    fl = ep + sgn * p["floor_r"] * dist
                    cand = p["best_px"] - sgn * p["tr_atr"] * p["atr_e"]
                    p["sl_cur"] = max(sl_c, fl, cand) if sgn > 0 else min(sl_c, fl, cand)
                if p["ec_bars"] > 0 and hb >= p["ec_bars"] and mfe_r < p["ec_mfe"]:
                    exit_px, reason = cl_v, "EARLY_CUT"
                elif hb >= p["max_bars"]:
                    exit_px, reason = cl_v, "TIME"
            if exit_px is not None:
                gross_r = (sgn * (exit_px - ep)) / dist
                exit_fee = (0.5 * p["fee_bp_rt"] / 10000.0) * p["notional"]
                slip = (p["sl_slip_r"] * risk_usd) if (stop_hit and gross_r <= 0.0) else 0.0
                pnl_ex_fund = gross_r * risk_usd - exit_fee - slip
                bal += pnl_ex_fund
                cum_pnl += pnl_ex_fund
                tot_pnl = pnl_ex_fund - p["entry_fee_usd"] + p["fund_usd"]
                r_net = tot_pnl / max(1e-9, risk_usd)
                lane_r.setdefault(p["venue"], []).append(r_net)
                closed.append({
                    "venue": p["venue"], "sym": p["sym"], "side": p["side"],
                    "entry_ts": int(grid_ts[p["entry_bar"]]), "exit_ts": ts_now,
                    "risk_usd": risk_usd, "pnl_usd": round(tot_pnl, 4), "r_net": round(r_net, 5),
                    "reason": reason, "hb": hb, "phase": p.get("phase", ""),
                })
            else:
                w_px = lo_v if sgn > 0 else hi_v
                p["last_pnl"] = ((sgn * (cl_v - ep)) / dist) * risk_usd
                worst_open_pnl += ((sgn * (w_px - ep)) / dist) * risk_usd
                close_open_pnl += p["last_pnl"]
                still_open.append(p)
        open_pos = still_open

        # 4) marks & breach latches
        eq_c = bal + close_open_pnl
        eq_w = bal + worst_open_pnl
        peak_eq = max(peak_eq, eq_c)
        eq_close[step_i] = eq_c
        eq_worst[step_i] = eq_w
        eq_strat_c[step_i] = cfg.start_usd + cum_pnl + close_open_pnl
        eq_strat_w[step_i] = cfg.start_usd + cum_pnl + worst_open_pnl
        days_arr.append(cur_dk)
        day_min_close[cur_dk] = min(day_min_close.get(cur_dk, eq_c), eq_c)
        day_min_worst[cur_dk] = min(day_min_worst.get(cur_dk, eq_w), eq_w)
        day_end_eq[cur_dk] = eq_c

        d_br, s_br, b_rsn, *_ = c9r.evaluate_breaches(
            eq_c, day_open_ref, cur_dk, static_breached, daily_breached_day, breach_reason, cfg)
        if d_br:
            daily_breached_day = cur_dk
            daily_breach_days.add(cur_dk)
        if s_br and not static_breached:
            static_breach_day = cur_dk
        static_breached = s_br
        breach_reason = b_rsn
        d_floor = round(day_open_ref * (1.0 - cfg.daily_lim_pct), 2)
        s_floor = round(cfg.start_usd * (1.0 - cfg.static_dd_pct), 2)
        if eq_w <= d_floor + 1e-9:
            daily_breach_days_ib.add(cur_dk)
        if eq_w <= s_floor + 1e-9:
            static_breach_ib = True

    # ---- stats ----
    pk_c = np.maximum.accumulate(eq_strat_c)
    dd_c = (eq_strat_c / pk_c - 1.0) * 100.0
    pk_w = np.maximum.accumulate(np.maximum(cfg.start_usd, eq_strat_w))
    dd_w = (eq_strat_w / pk_w - 1.0) * 100.0
    uniq_days = sorted(day_end_eq.keys())
    daily_rets, da_c, da_w = [], [], []
    prev_e = cfg.start_usd
    # intrinsic (payout-free) daily path
    strat_day_end = {}
    for step_i, gi in enumerate(range(t_start_idx, n_tot)):
        strat_day_end[days_arr[step_i]] = eq_strat_c[step_i]
    prev_s = cfg.start_usd
    for dk in uniq_days:
        end_e = strat_day_end[dk]
        daily_rets.append((end_e - prev_s) / max(1.0, prev_s))
        dref = max(1.0, prev_s)
        da_c.append((end_e - dref) / dref)
        da_w.append((end_e - dref) / dref)
        prev_s = end_e
    dr = np.asarray(daily_rets)
    da_c = np.asarray(da_c)
    da_w = np.asarray(da_w)
    sh = float(dr.mean() / dr.std(ddof=1) * math.sqrt(365)) if len(dr) > 5 and dr.std(ddof=1) > 1e-12 else 0.0
    lane_risk: dict[str, float] = {}
    lane_pnl: dict[str, float] = {}
    for t in closed:
        lane_risk[t["venue"]] = lane_risk.get(t["venue"], 0.0) + t["risk_usd"]
        lane_pnl[t["venue"]] = lane_pnl.get(t["venue"], 0.0) + t["pnl_usd"]
    tot_r = max(1e-9, sum(lane_risk.values()))
    out = {
        "n_days": len(uniq_days), "n_closed": len(closed), "n_open_end": len(open_pos),
        "end_eq": round(float(eq_strat_c[-1]), 2),
        "ret_pct": round(float((eq_strat_c[-1] / cfg.start_usd - 1) * 100), 2),
        "sh": round(sh, 2),
        "mdd_close_pct": round(float(dd_c.min()), 2), "mdd_ib_pct": round(float(dd_w.min()), 2),
        "worst_day_close_pct": round(float(da_c.min() * 100), 2),
        "worst_day_ib_pct": round(float(da_w.min() * 100), 2),
        "br_day_close_cnt": len(daily_breach_days), "br_day_ib_cnt": len(daily_breach_days_ib),
        "static_breached_ib": bool(static_breach_ib), "static_breach_day": static_breach_day,
        "lane_share_pct": {k: round(100 * v / tot_r, 1) for k, v in sorted(lane_risk.items(), key=lambda x: -x[1])},
        "lane_pnl": {k: round(v, 2) for k, v in sorted(lane_pnl.items(), key=lambda x: -x[1])},
        "veto_counts": veto_counts,
        "eq_close": eq_strat_c, "eq_worst": eq_strat_w,
        "eq_account": eq_close,
        "min_eq_account": round(float(np.min(eq_close)), 2),
        "fail_cft_4500": bool(float(np.min(eq_close)) < CFT["floor"]),
        "daily_days": uniq_days, "daily_rets": dr, "daily_adv_ib": da_w,
        "closed_trades": closed,
    }
    if ps_state is not None:
        out["payout"] = {
            "policy": ps_state.policy, "phase": ps_state.phase,
            "p1_day": ps_state.p1_day, "p2_day": ps_state.p2_day,
            "payouts": ps_state.payouts, "resets": ps_state.resets,
            "net_cash_usd": round(ps_state.cash - CFT.get("fee", 0.0) * ps_state.payouts
                                  + (out["end_eq"] - CFT["start"]) * (CFT["split"] if ps_state.phase == "FUNDED" else 0.0), 2),
            "cash_banked_usd": round(ps_state.cash - CFT.get("fee", 0.0) * ps_state.payouts, 2),
            "cash_gross_usd": round(ps_state.cash, 2),
            "zero_month_streak_max": ps_state.zero_month_streak_max,
            "month_paid": {k: round(v, 2) for k, v in sorted(ps_state.month_paid.items())},
            "pay_log": ps_state.pay_log,
        }
    return out

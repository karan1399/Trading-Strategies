"""Read-only Stage F Proactive Critical-Thinking & Loss-Forensic Postmortem for :3058 / Delta / MT5.

Prints hard economic RED_FLAGs on every 4H wake so the operator-host never mistakes
'AUDIT_OK: 0 operational violations' for profitable, healthy trading.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DB_PATH = REPO_ROOT / "coinglass_live_3058" / "data" / "cg3058.db"
BS_PATH = REPO_ROOT / "historical_data" / "coinglass_real_90d" / "backtest_summary.json"


def _load_bt_map() -> dict[str, dict[str, Any]]:
    if not BS_PATH.exists():
        return {}
    try:
        js = json.loads(BS_PATH.read_text(encoding="utf-8"))
        rows = js.get("per_asset_z3") or js.get("per_asset") or []
        return {str(x["sym"]).upper(): x for x in rows if x.get("sym")}
    except Exception:
        return {}


def _mt5_attribution(db_mt5_tickets: set[int]) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "by_src": {}, "naked_pending": []}
    try:
        import MetaTrader5 as mt5  # type: ignore

        if not mt5.initialize():
            return out
        try:
            ords = list(mt5.orders_get() or [])
            for o in ords:
                if float(getattr(o, "sl", 0.0) or 0.0) <= 0.0:
                    out["naked_pending"].append(f"{o.symbol}#{o.ticket}@{o.price_open}")
            deals = list(mt5.history_deals_get(datetime(2026, 12, 1, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc)) or [])
            by_pos: dict[int, list[Any]] = defaultdict(list)
            for d in deals:
                if d.type in (0, 1):
                    by_pos[int(d.position_id)].append(d)
            src_acc: dict[str, dict[str, Any]] = {}
            for pid, ds in by_pos.items():
                ds.sort(key=lambda x: x.time)
                ins = [x for x in ds if x.entry == 0]
                outs = [x for x in ds if x.entry == 1]
                if not ins or not outs:
                    continue
                cmt0 = str(ins[0].comment or "")
                if pid in db_mt5_tickets or cmt0.startswith("CG3058"):
                    src = "3058_GUI_BOT"
                elif cmt0.startswith("z2_bos_30m"):
                    src = "3057_OLD_BOT"
                else:
                    src = "MANUAL_NO_CMT"
                net = sum(float(x.profit) for x in outs) + sum(float(x.commission) + float(x.swap) for x in ds)
                b = src_acc.setdefault(src, {"n": 0, "w": 0, "net": 0.0})
                b["n"] += 1
                b["w"] += 1 if net > 0 else 0
                b["net"] = round(b["net"] + net, 2)
            out["by_src"] = src_acc
            out["ok"] = True
        finally:
            mt5.shutdown()
    except Exception:
        pass
    return out


def main() -> int:
    if not DB_PATH.exists():
        print("STAGE_F_SKIP: cg3058.db missing")
        return 0
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=3.0)
    con.row_factory = sqlite3.Row
    try:
        trades = [dict(r) for r in con.execute("SELECT * FROM trades").fetchall()]
        sigs = {str(r["signal_key"]): dict(r) for r in con.execute("SELECT signal_key, confirm_bar_ts, spike_bar_ts FROM signals").fetchall()}
    finally:
        con.close()

    bt = _load_bt_map()
    flags: list[str] = []
    questions: list[str] = []

    live_all = [t for t in trades if t["mode"] == "LIVE" and not str(t.get("exit_reason") or "").startswith("CANCELLED")]
    delta_t = [t for t in live_all if t["venue"] == "DELTA"]
    mt5_t = [t for t in live_all if t["venue"] == "MT5_GUI"]
    dry_t = [t for t in trades if t["venue"] == "DRY"]
    ct_t = [t for t in trades if t["venue"] == "CT_LONG_DRY"]
    fz_t = [t for t in trades if t["venue"] == "FUND_Z_DRY"]

    db_mt5_tks = {int(t["venue_pos_id"]) for t in mt5_t if str(t.get("venue_pos_id") or "").isdigit()}
    mt5_attr = _mt5_attribution(db_mt5_tks)

    print(f"=== STAGE F PROACTIVE CRITICAL-THINKING & LOSS FORENSIC ({datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}) ===")

    # 1. Venue risk-weight skew (flatR vs USD paradox)
    d_cl = [t for t in delta_t if t["status"] == "CLOSED"]
    m_cl = [t for t in mt5_t if t["status"] == "CLOSED"]
    d_mean_risk = (sum(float(t["risk_usd"]) for t in d_cl) / len(d_cl)) if d_cl else 0.0
    m_mean_risk = (sum(float(t["risk_usd"]) for t in m_cl) / len(m_cl)) if m_cl else 0.0
    d_usd = sum(float(t["realized_usd"]) for t in delta_t)
    m_usd = sum(float(t["realized_usd"]) for t in mt5_t)
    print(f"  SIZING : DELTA n={len(delta_t)} meanRisk=${d_mean_risk:.2f} totUSD=${d_usd:+.2f} | MT5_GUI n={len(mt5_t)} meanRisk=${m_mean_risk:.2f} totUSD=${m_usd:+.2f}")
    if d_mean_risk > 0 and m_mean_risk / d_mean_risk >= 5.0:
        ratio = m_mean_risk / d_mean_risk
        flags.append(f"VENUE_RISK_SKEW({ratio:.1f}x: MT5 ${m_mean_risk:.2f} vs Delta ${d_mean_risk:.2f})")
        questions.append("Should MT5 risk stay 30x+ heavier than Delta, or be paused/capped until live expectancy is proven?")

    # 2. Excl-top-day single-shock macro-beta dependency
    for lbl, sub in [("DELTA", delta_t), ("DRY", dry_t)]:
        by_day: dict[str, float] = defaultdict(float)
        by_day_n: dict[str, int] = defaultdict(int)
        for t in sub:
            dy = datetime.fromtimestamp(int(t["opened_ts"]), tz=timezone.utc).strftime("%m-%d")
            by_day[dy] += float(t["realized_r"])
            by_day_n[dy] += 1
        if by_day:
            top_dy, top_r = max(by_day.items(), key=lambda kv: kv[1])
            tot_r = sum(by_day.values())
            ex_r = tot_r - top_r
            print(f"  CONCENT: {lbl:5s} totR={tot_r:+.2f} | topDay={top_dy}({by_day_n[top_dy]}tr)={top_r:+.2f}R | exclTopDay={ex_r:+.2f}R")
            if tot_r > 0 and ex_r <= 0.0:
                flags.append(f"SINGLE_DAY_DEPENDENT:{lbl}(excl_{top_dy}={ex_r:+.2f}R)")
                questions.append(f"Is {lbl} edge genuine, or just one macro shock ({top_dy})? Test per-wave concurrency cap & regime gate?")

    # 3. Asset losing streaks & unvalidated / negative-OOS symbols trading live
    by_sym_live: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in live_all:
        by_sym_live[str(t["sym"]).upper()].append(t)
    for sym, rows in sorted(by_sym_live.items()):
        cl = [r for r in rows if r["status"] == "CLOSED"]
        w = sum(1 for r in cl if float(r["realized_r"]) > 0)
        tot_r = sum(float(r["realized_r"]) for r in rows)
        if len(cl) >= 2 and w == 0:
            flags.append(f"ASSET_BLEED_0W:{sym}(0/{len(cl)} closed, totR={tot_r:+.2f})")
            questions.append(f"Quarantine {sym} to dry_only after 0/{len(cl)} live losses?")
        meta = bt.get(sym)
        if not meta or meta.get("maker") is None:
            flags.append(f"UNBACKTESTED_LIVE:{sym}(no 90d maker/oos stats)")
        elif float((meta.get("oos") or {}).get("tot_r") or 0.0) <= 0.0 or float((meta.get("maker") or {}).get("tot_r") or 0.0) <= 0.0:
            mk_r = (meta.get("maker") or {}).get("tot_r")
            oos_r = (meta.get("oos") or {}).get("tot_r")
            flags.append(f"NEG_90D_LIVE:{sym}(mk={mk_r}, oos={oos_r})")

    # 4. Gold twin/cluster check (XAU + PAXG combined)
    gold_all = [t for t in live_all if str(t["sym"]).upper() in ("XAU", "PAXG", "XAUT")]
    gold_cl = [t for t in gold_all if t["status"] == "CLOSED"]
    gold_w = sum(1 for t in gold_cl if float(t["realized_r"]) > 0)
    gold_usd = sum(float(t["realized_usd"]) for t in gold_all)
    if len(gold_cl) >= 2:
        print(f"  GOLD   : live n={len(gold_all)} closed={gold_w}/{len(gold_cl)}W totUSD=${gold_usd:+.2f}")
        if gold_w == 0:
            flags.append(f"GOLD_CLUSTER_0W(0/{len(gold_cl)}, ${gold_usd:+.2f})")

    # 5. Open giveback / pre-rung miss check
    op_gb = [t for t in delta_t + mt5_t if t["status"] == "OPEN" and 1.0 <= float(t["max_r"]) < 1.50]
    if len(op_gb) >= 3:
        avg_gb = sum(float(t["max_r"]) - float(t["realized_r"]) for t in op_gb) / len(op_gb)
        print(f"  GIVEBK : {len(op_gb)} open live legs peaked +1.0..1.49R (missed +1.50R pre-rung), avg giveback={avg_gb:.2f}R")
        flags.append(f"OPEN_GIVEBACK_CLUSTER({len(op_gb)} legs, avgGB={avg_gb:.2f}R)")
        questions.append("Backtest an earlier pre-rung (e.g. +1.25R->-0.25R) on 5m-exact exits without clipping runners?")

    # 6. Counter-trend CT_LONG vs core short regime clash
    if ct_t:
        ct_r = sum(float(t["realized_r"]) for t in ct_t)
        ct_w = sum(1 for t in ct_t if float(t["realized_r"]) > 0)
        core_3d = sum(float(t["realized_r"]) for t in delta_t if int(t["opened_ts"]) >= min(int(x["opened_ts"]) for x in ct_t) - 86400)
        print(f"  REGIME : CT_LONG_DRY n={len(ct_t)} W={ct_w}/{len(ct_t)} sumR={ct_r:+.2f} vs recent DELTA shorts={core_3d:+.2f}R")
        if ct_r >= 2.0 and core_3d <= 0.0:
            flags.append(f"REGIME_BOUNCE_CLASH(CT_LONG {ct_r:+.2f}R vs shorts {core_3d:+.2f}R)")
            questions.append("Are macro shorts fighting a bounce? Review 4H narrative override / CT_LONG forward OOS gate.")
    if fz_t:
        fz_r = sum(float(t["realized_r"]) for t in fz_t)
        fz_w = sum(1 for t in fz_t if float(t["realized_r"]) > 0)
        print(f"  FUND_Z : FUND_Z_DRY n={len(fz_t)} W={fz_w}/{len(fz_t)} sumR={fz_r:+.2f} avgR={fz_r/len(fz_t):+.3f} (SHADOW_DRY)")

    # 7. Stop-loss overrun check
    sl_losers = [t for t in d_cl + m_cl if float(t["realized_r"]) <= -0.95]
    if sl_losers:
        avg_sl_r = sum(float(t["realized_r"]) for t in sl_losers) / len(sl_losers)
        print(f"  SL_SLIP: {len(sl_losers)} live stop-outs meanR={avg_sl_r:.4f} (overrun={avg_sl_r+1.0:+.4f}R/stop)")
        if avg_sl_r < -1.05:
            flags.append(f"SL_OVERRUN({avg_sl_r:.3f}R avg across {len(sl_losers)} stops)")

    # 8. 5m vs 30m BOS live sample tracker (honest UNK bucket when neither trades.bos_tf nor signal row exists)
    tf_buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in dry_t:
        btf = str(t.get("bos_tf") or "").lower()
        if btf.startswith("5m"):
            tf_buckets["5m_BOS"].append(t)
        elif btf.startswith("30m"):
            tf_buckets["30m_BOS"].append(t)
        elif str(t["signal_key"]) in sigs:
            cts = int((sigs[str(t["signal_key"])]).get("confirm_bar_ts") or 0)
            tf_buckets["5m_BOS" if (cts % 1800) != 0 else "30m_BOS"].append(t)
        else:
            tf_buckets["UNK_BOS"].append(t)
    for tf_nm in ("5m_BOS", "30m_BOS", "UNK_BOS"):
        sub = tf_buckets.get(tf_nm) or []
        if sub:
            sr = sum(float(t["realized_r"]) for t in sub)
            print(f"  TF_CHK : DRY {tf_nm:7s} n={len(sub):2d} sumR={sr:+.2f} avgR={sr/len(sub):+.3f}")

    # 9. MT5 full attribution + naked SL=0 pending orders
    if mt5_attr["ok"]:
        print(f"  MT5_DEC: {mt5_attr['by_src']} | naked_pending={mt5_attr['naked_pending']}")
        man = mt5_attr["by_src"].get("MANUAL_NO_CMT")
        if man and man["net"] < -50.0:
            flags.append(f"MT5_MANUAL_BLEED(${man['net']:+.2f}, {man['w']}/{man['n']}W)")
        if mt5_attr["naked_pending"]:
            flags.append(f"MT5_NAKED_PENDING({len(mt5_attr['naked_pending'])})")

    # 10. Legend watchdog staleness check (prevents stale green 48/48 badge illusions)
    lh_path = REPO_ROOT / "historical_data" / "coinglass_real_90d" / "legend_health.json"
    if lh_path.exists():
        try:
            lh = json.loads(lh_path.read_text(encoding="utf-8"))
            lh_age = int(time.time()) - int(lh.get("updated_ts") or 0)
            if lh_age > 180:
                flags.append(f"LEGEND_HEALTH_STALE({lh_age}s)")
        except Exception:
            flags.append("LEGEND_HEALTH_UNREADABLE")
    else:
        flags.append("LEGEND_HEALTH_MISSING")

    print(f"  RED_FLAGS ({len(flags)}): {flags}")
    if questions:
        print("  BRAINSTORM_PROMPTS:")
        for q in dict.fromkeys(questions):
            print(f"    ? {q}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

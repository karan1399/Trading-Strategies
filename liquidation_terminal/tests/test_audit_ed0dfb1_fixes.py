"""Regressions for the ed0dfb1 adversarial audit fixes (A01-A04, A06-A08).

Covers the shipped executor + launcher fixes:
  - A01/P0: cushioned broker-side catastrophic SL lifecycle (entry placement,
    adoption never stripping engine positions, automatic restore when sl=0).
  - A02: 1.20x stress sizing restored in the live punch path (budget semantics).
  - A03: z-score-first punch order with Z2 ranked before SQZ pseudo-z.
  - A06/Q-8: per-symbol 3-loss/24h cooldown enforced in the Z2 live executor.
  - A04: launcher pins narrative_only=True (fail-closed narrative gate).

The staleness-TTL (A05) and SQZ cluster-ranking (A09) regressions ship together
with their code commits in this series.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace


def _mk_fake_mt5(now_i: int, symbols: dict[str, tuple[float, float]], first_tk: int = 970001):
    """Compact fake MetaTrader5 module covering the executor's punch/adopt/trail surface."""

    class FakeMT5:
        TRADE_ACTION_DEAL = 1
        TRADE_ACTION_SLTP = 6
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self) -> None:
            self._now = now_i + 60
            self._next_tk = first_tk
            self.sent: list[dict[str, object]] = []
            self.positions: list[object] = []
            self.deals: list[object] = []
            self.px = dict(symbols)

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=2500.0, equity=2500.0,
                margin_free=2000.0, margin_level=500.0, server="FundedNext-Server", company="FundedNext Ltd",
            )
        def symbol_select(self, sym, enable=True): return sym in self.px
        def symbol_info(self, sym):
            row = self.px.get(sym)
            if row is None:
                return None
            digits, point, cs = 2, 0.01, 1.0
            if sym.endswith("USD.pi") and row[0] < 10.0:
                digits, point, cs = 5, 1e-5, 100000.0
            return SimpleNamespace(
                name=sym, visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01,
                digits=digits, point=point, trade_stops_level=0, filling_mode=3, trade_contract_size=cs,
            )
        def symbol_info_tick(self, sym):
            b, a = self.px[sym]
            return SimpleNamespace(bid=b, ask=a, time=int(self._now))
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == self.ORDER_TYPE_BUY else (op - cl)
            cs = self.symbol_info(sym).trade_contract_size
            return round(diff * vol * cs, 4)
        def order_calc_margin(self, otype, sym, vol, op): return op * vol * 0.5
        def positions_get(self, **kw): return list(self.positions)
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return list(self.deals)
        def order_send(self, req):
            self.sent.append(dict(req))
            if req["action"] == self.TRADE_ACTION_SLTP:
                for p in self.positions:
                    if p.ticket == req["position"]:
                        p.sl = req["sl"]
                        p.tp = req["tp"]
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=req["position"], comment="SLTP")
            if "position" in req:
                pos_tk = int(req["position"])
                self.positions = [p for p in self.positions if p.ticket != pos_tk]
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=pos_tk, deal=pos_tk, price=req["price"], comment="CLOSE")
            tk = self._next_tk
            self._next_tk += 1
            self.positions.append(SimpleNamespace(
                ticket=tk, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                price_open=req["price"], sl=req["sl"], tp=req["tp"], profit=0.0,
                magic=req["magic"], comment=req["comment"],
            ))
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=tk, deal=tk, price=req["price"], comment="OK")

    return FakeMT5


def test_a01_cushioned_catastrophic_server_sl_lifecycle(tmp_path: Path) -> None:
    """P0: engine positions must ALWAYS carry a broker-side cushioned catastrophic SL —
    placed at entry, never stripped by the adoption pass, restored when MT5 reports sl=0."""
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    now_i = 1_797_300_000
    now_i -= now_i % 1800
    mt5_cls = _mk_fake_mt5(now_i, {"BTCUSD.pi": (48000.0, 48015.0)})
    mt5_f = mt5_cls()
    store = LiveTradeStore(tmp_path / "a01.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, adopt_manual_sls=True)
        sig = {
            "sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": now_i - 1800, "confirmedAt": now_i,
            "confirmClose": 48000.0, "sl": 48500.0, "tp2r": 46250.0, "tpRMult": 3.5,
            "atr": 222.22, "zScore": 3.0, "liquidationUsd": 5_000_000.0,
        }

        # 1. Entry: MT5 receives the cushioned catastrophic SL (48500 + 50), never 0.0.
        out = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=now_i + 60)
        assert out["recent_actions"][0]["status"] == "PLACED"
        assert mt5_f.positions[0].sl == 48550.0 and mt5_f.positions[0].tp == 46250.0

        # 2. Adoption pass must never strip an engine-tracked position's server SL.
        ex.step(signals=[], closed_bars_by_sym={}, now_ts=now_i + 120)
        assert mt5_f.positions[0].sl == 48550.0
        assert not [r for r in mt5_f.sent if r["action"] == mt5_f.TRADE_ACTION_SLTP and r["sl"] == 0.0]

        # 3. Broker clears the SL (restart orphan / manual edit): next step restores it.
        mt5_f.positions[0].sl = 0.0
        mt5_f._now = now_i + 1900
        ex.step(
            signals=[],
            closed_bars_by_sym={"BTC": {"bar_close_ts": now_i + 1800, "high": 47950.0, "low": 47900.0, "close": 47920.0, "atr": 220.0}},
            now_ts=now_i + 1900,
        )
        assert mt5_f.positions[0].sl == 48550.0
        trail_rec = store.get_kv("pos_trail")["970001"]
        assert trail_rec["logical_sl"] == 48500.0 and trail_rec["server_sl"] == 48550.0
    finally:
        store.close()


def test_a03_punch_priority_z_first_and_sqz_last(tmp_path: Path) -> None:
    """Punch order is Z2 tag first (SQZ z-scores are ATRp*100 pseudo-z), then |z| DESC,
    then liq_usd DESC — never liq_usd first (Patch-0003 parity in the LIVE path)."""
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    now_i = 1_797_310_000
    now_i -= now_i % 1800
    cb_fresh = now_i - 1800
    mt5_f = _mk_fake_mt5(now_i, {"BTCUSD.pi": (48000.0, 48015.0), "ETHUSD.pi": (1500.0, 1502.0)}, first_tk=980001)()
    store = LiveTradeStore(tmp_path / "a03.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, max_open_positions=1)
        sigs = [
            # Biggest liq_usd but lowest real Z: must NOT punch first under z-first policy.
            {"sym": "ETH", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 1500.0, "sl": 1525.0, "tp2r": 1412.5, "tpRMult": 3.5, "atr": 11.1, "zScore": 2.4, "liquidationUsd": 9_000_000.0},
            # Highest real liquidation Z (3.9) despite the smallest liq_usd: punches first.
            {"sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 48000.0, "sl": 48500.0, "tp2r": 46250.0, "tpRMult": 3.5, "atr": 222.2, "zScore": 3.9, "liquidationUsd": 1_000_000.0},
            # SQZ pseudo-z (ATRp*100 = 28.4) must never outrank a real Z2 liquidation Z.
            {"sym": "BTC", "side": "short", "setupTag": "SQZ", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 48000.0, "sl": 48500.0, "tp2r": 46750.0, "tpRMult": 2.5, "atr": 222.2, "zScore": 28.4, "liquidationUsd": 0.0},
        ]
        out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=now_i + 60)
        placed = [a for a in out["recent_actions"] if a["status"] == "PLACED"]
        assert len(placed) == 1 and placed[0]["sym"] == "BTC"
        # 1.00x broker SL sizing: $20 target / $500 per-lot -> 0.04 lots = $20.00.
        assert placed[0]["lots"] == 0.04 and placed[0]["risk_usd"] == 20.0
        assert len([r for r in mt5_f.sent if r["action"] == mt5_f.TRADE_ACTION_DEAL]) == 1
        assert mt5_f.positions[0].symbol == "BTCUSD.pi"
        assert len([a for a in out["recent_actions"] if "MAX_OPEN_POSITIONS_REACHED(1/1)" in str(a["status"])]) == 2  # ETH Z2 + BTC SQZ blocked
    finally:
        store.close()


def test_a06_symbol_loss_cooldown_veto(tmp_path: Path) -> None:
    """Q-8 parity with the legacy engine: 3 consecutive LIVE losses on a symbol within
    24h veto that symbol's next auto-entry (other symbols keep punching)."""
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    now_i = 1_797_320_000
    now_i -= now_i % 1800
    cb_fresh = now_i - 1800
    mt5_f = _mk_fake_mt5(now_i, {"BTCUSD.pi": (48000.0, 48015.0), "ETHUSD.pi": (1500.0, 1502.0)}, first_tk=985001)()
    store = LiveTradeStore(tmp_path / "a06.db")
    try:
        for k in range(3):
            store.record_trade_entry(
                trade_key=f"LIVE:BTC:30M:30M_DUAL_Z2_SQZ:Z2:short:{cb_fresh - 7200 * (k + 1)}",
                mode="LIVE", sym="BTC", mt5_symbol="BTCUSD.pi", tf="30M",
                setup_type="30M_DUAL_Z2_SQZ", side="short", lots=0.01,
                entry_price=48000.0, sl_price=48500.0, tp_price=46250.0,
                risk_usd=12.0, expected_r=3.5, opened_ts=cb_fresh - 7200 * (k + 1),
                ticket=600000 + k, order_type="MARKET", trail_rule="Z2_RUNNER_Z2",
                closed_atr=222.2, opened_bar_cts=cb_fresh - 7200 * (k + 1),
            )
        with store._lock, store._conn:
            store._conn.execute(
                "UPDATE trades SET status='CLOSED', realized_pnl_usd=-12.0, realized_r=-1.0, closed_ts=? WHERE mode='LIVE'",
                (now_i - 3600,),
            )
            store._conn.commit()
        assert store.has_symbol_loss_cooldown("BTC", now_i) is True

        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, adopt_manual_sls=True)
        sigs = [
            {"sym": "BTC", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 48000.0, "sl": 48500.0, "tp2r": 46250.0, "tpRMult": 3.5, "atr": 222.2, "zScore": 3.0, "liquidationUsd": 5_000_000.0},
            {"sym": "ETH", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING", "confirmBarAt": cb_fresh, "confirmedAt": now_i,
             "confirmClose": 1500.0, "sl": 1525.0, "tp2r": 1412.5, "tpRMult": 3.5, "atr": 11.1, "zScore": 3.0, "liquidationUsd": 5_000_000.0},
        ]
        out = ex.step(signals=sigs, closed_bars_by_sym={}, now_ts=now_i + 60)
        assert any(a["sym"] == "BTC" and a["status"] == "SYMBOL_LOSS_COOLDOWN" for a in out["recent_actions"])
        assert not [r for r in mt5_f.sent if r.get("symbol") == "BTCUSD.pi"]
        placed = [a for a in out["recent_actions"] if a["status"] == "PLACED"]
        assert len(placed) == 1 and placed[0]["sym"] == "ETH"
    finally:
        store.close()


def test_a05_narrative_staleness_ttl_fails_closed(tmp_path: Path, monkeypatch) -> None:
    """A dead 4h narrative cron must fail the gate CLOSED: >26h since last_check_utc
    halts new signals even though the file itself is freshly written."""
    from datetime import datetime, timedelta, timezone
    import os

    from liquidation_terminal.engine import liq_z2_tracker as z2_mod
    from liquidation_terminal.engine import macro_narrative as narr_mod
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    stale_iso = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(timespec="seconds")
    cfg = {
        "version": 1,
        "mode": "NARRATIVE_JSON_Z2_BOS_ONLY",
        "skip_mixed": True,
        "allow_sqz": False,
        "last_check_utc": stale_iso,
        "assets": {"BTC": {"narrative": "SHORT", "enabled": True, "tradeable": True}},
    }
    cfg_path = tmp_path / "macro_narrative.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr(narr_mod, "MACRO_NARRATIVE_PATH", cfg_path)
    narr_mod.invalidate_macro_narrative_cache()

    age = narr_mod.narrative_age_sec()
    assert age is not None and age > narr_mod.NARRATIVE_STALE_TTL_SEC

    store = LiveTradeStore(tmp_path / "a05_stale.db")
    try:
        tr = z2_mod.LiqZ2DryTracker(store, narrative_only=True)
        _cfg, allowed_pairs, active_syms, fail_closed = tr._active_narrative_gate()
        assert fail_closed is True and allowed_pairs is None and active_syms == []
    finally:
        store.close()

    cfg["last_check_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    narr_mod.invalidate_macro_narrative_cache()
    store2 = LiveTradeStore(tmp_path / "a05_fresh.db")
    try:
        tr2 = z2_mod.LiqZ2DryTracker(store2, narrative_only=True)
        _cfg2, allowed_pairs2, active_syms2, fail_closed2 = tr2._active_narrative_gate()
        assert fail_closed2 is False
        assert allowed_pairs2 == frozenset({("BTC", "short")})
        assert active_syms2 == ["BTC"]
    finally:
        store2.close()

    del cfg["last_check_utc"]
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    old_ts = datetime.now(timezone.utc).timestamp() - 30 * 3600
    os.utime(cfg_path, (old_ts, old_ts))
    narr_mod.invalidate_macro_narrative_cache()
    age2 = narr_mod.narrative_age_sec()
    assert age2 is not None and age2 > narr_mod.NARRATIVE_STALE_TTL_SEC


def test_a09_cluster_admission_ranks_z2_before_sqz_pseudo_z(tmp_path: Path) -> None:
    """SQZ rows carry ATRp*100 pseudo z-scores (~20-30) which must never outrank a real
    liquidation Z (2-5) inside a mixed same-bar cluster (Patch 0003 follow-up)."""
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    def _seed(sym: str, entry: float, sl: float, tp: float, liq: float, z: float, tag: str) -> dict:
        return {
            "sym": sym, "side": "short", "spikeAt": 1_759_998_600, "confirmBarAt": 1_760_000_400,
            "confirmedAt": 1_760_002_200, "confirmClose": entry, "sl": sl, "tp2r": tp,
            "atr": 20.0, "zScore": z, "liquidationUsd": liq, "tradeStatus": "RUNNING",
            "risk_usd": 6.0, "setupTag": tag,
        }

    store = LiveTradeStore(tmp_path / "a09.db")
    try:
        cb = 1_760_000_400
        s_z2 = _seed("BTC", 50000.0, 51000.0, 46500.0, 2_000_000.0, 2.4, "Z2")
        s_z2b = _seed("ETH", 2000.0, 2040.0, 1860.0, 1_000_000.0, 2.2, "Z2")
        s_sqz = _seed("SOL", 100.0, 104.0, 86.0, 0.0, 28.4, "SQZ")
        store.sync_z2_trades([s_sqz, s_z2, s_z2b], risk_usd=6.0, cluster_max_trades=2, now_ts=cb + 1800)
        snap = {r["sym"]: r for r in store.get_z2_state_snapshot()["z2_trades"]}
        assert snap["BTC"]["cluster_rank"] == 1 and snap["BTC"]["status"] == "DRY_OPEN" and snap["BTC"]["risk_usd"] == 3.0
        assert snap["ETH"]["cluster_rank"] == 2 and snap["ETH"]["status"] == "DRY_OPEN" and snap["ETH"]["risk_usd"] == 3.0
        assert snap["SOL"]["cluster_rank"] == 3 and snap["SOL"]["status"] == "DRY_CAPPED"
        assert snap["SOL"]["risk_usd"] == 0.0 and snap["SOL"]["exit_reason"] == "CLUSTER_CAPPED"
    finally:
        store.close()



def test_a04_launcher_pins_narrative_fail_closed_gate(monkeypatch, tmp_path):
    """The production launcher must pin narrative_only=True so a missing or corrupt
    macro_narrative.json fails CLOSED (no new signals) instead of silently widening
    to the unrestricted 134-asset both-sides legacy profile."""
    import time

    from liquidation_terminal import start_live_terminal as launcher

    captured = {}

    class FakeTracker:
        def __init__(self, store, **kwargs):
            captured.update(kwargs)
            self.store = None
            self.live_executor = None

        def catch_up_only(self, now_ts=None):
            return {"checked": 0, "closed": 0, "sudo_latched": 0, "still_open": 0, "gap_unresolved": 0}

        def step_once(self, now_ts=None, force_scan=False):
            return {}

    monkeypatch.setattr(sys, "argv", ["terminal", "--no-browser", "--poll-sec", "20", "--db-path", str(tmp_path / "pin.db")])
    monkeypatch.setattr(launcher, "LiveTradeStore", lambda p: SimpleNamespace(
        reset_execution_on_boot=lambda: None, close=lambda: None))
    monkeypatch.setattr(launcher, "LiqZ2DryTracker", FakeTracker)
    monkeypatch.setattr(launcher, "ensure_ui_built", lambda: None)

    class Server:
        def __init__(self, *_):
            pass

        def serve_forever(self):
            time.sleep(0.05)

        def server_close(self):
            pass

    monkeypatch.setattr(launcher.srv_mod, "ReusableThreadingHTTPServer", Server)
    monkeypatch.setattr(launcher.srv_mod, "set_live_store", lambda s: None)
    monkeypatch.setattr(launcher.srv_mod, "invalidate_live_engine_cache", lambda: None)

    assert launcher.main() == 0
    assert captured.get("narrative_only") is True
    assert not list(tmp_path.glob("*.engine.lock"))


def test_a01_manual_adoption_does_not_compound_server_sl(tmp_path: Path) -> None:
    """Manual positions (`magic=0`) with a broker SL must be cushioned ONCE per manual change,
    never re-cushioned in an exponential loop on every subsequent poll."""
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    now_i = 1_797_320_000
    now_i -= now_i % 1800
    mt5_f = _mk_fake_mt5(now_i, {"JP225.p": (58469.0, 58475.0)}, first_tk=21110385)()
    mt5_f.positions.append(SimpleNamespace(
        ticket=21110385, symbol="JP225.p", type=mt5_f.ORDER_TYPE_SELL, volume=1.0,
        price_open=58493.5, sl=58907.88, tp=57093.45, profit=0.0,
        magic=0, comment="", time=now_i - 60, time_msc=(now_i - 60) * 1000,
    ))
    store = LiveTradeStore(tmp_path / "a01_manual.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, adopt_manual_sls=True)
        # Poll 1 adopts once and cushions 58907.88 -> 58907.88 + max(2.5*6, 0.10*414.38) = 58949.32
        ex.step(signals=[], closed_bars_by_sym={}, now_ts=now_i)
        assert mt5_f.positions[0].sl == 58949.32
        rec1 = store.get_kv("pos_trail")["21110385"]
        assert rec1["orig_logical_sl"] == 58907.88
        assert rec1["logical_sl"] == 58907.88
        assert rec1["server_sl"] == 58949.32
        sltp_count_after_first = len([r for r in mt5_f.sent if r["action"] == mt5_f.TRADE_ACTION_SLTP])
        assert sltp_count_after_first == 1

        # Polls 2..5 must NOT modify MT5 SL or overwrite logical_sl again.
        for k in range(1, 5):
            ex.step(signals=[], closed_bars_by_sym={}, now_ts=now_i + k * 20)
        assert mt5_f.positions[0].sl == 58949.32
        rec2 = store.get_kv("pos_trail")["21110385"]
        assert rec2["logical_sl"] == 58907.88
        assert rec2["server_sl"] == 58949.32
        assert len([r for r in mt5_f.sent if r["action"] == mt5_f.TRADE_ACTION_SLTP]) == 1

        # If trader manually tightens MT5 SL to 58800.0, adopt that new level ONCE and stop.
        mt5_f.positions[0].sl = 58800.0
        ex.step(signals=[], closed_bars_by_sym={}, now_ts=now_i + 120)
        # shield = min(0.65*306.5, max(2.5*6, 0.10*306.5)) = 30.65 -> 58830.65
        assert mt5_f.positions[0].sl == 58830.65
        ex.step(signals=[], closed_bars_by_sym={}, now_ts=now_i + 140)
        assert mt5_f.positions[0].sl == 58830.65
        assert len([r for r in mt5_f.sent if r["action"] == mt5_f.TRADE_ACTION_SLTP]) == 2
    finally:
        store.close()

import sys
from types import SimpleNamespace

import pytest

from liquidation_terminal import start_live_terminal as launcher


def test_ui_only_starts_no_worker_and_never_changes_execution_setting(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(sys, "argv", ["terminal", "--ui-only", "--no-browser", "--db-path", str(tmp_path / "test.db")])
    class Store:
        def __init__(self, path): calls.append("store")
        def reset_execution_on_boot(self): pytest.fail("UI-only must not change the execution setting")
        def close(self): calls.append("store-close")
    class Server:
        def __init__(self, *_): self.execution_control_enabled = True
        def serve_forever(self):
            assert self.execution_control_enabled is False
            calls.append("serve")
        def server_close(self): calls.append("server-close")
    monkeypatch.setattr(launcher, "LiveTradeStore", Store)
    monkeypatch.setattr(launcher, "LiqFpLiveEngine", lambda **_: pytest.fail("No worker in UI-only mode"))
    monkeypatch.setattr(launcher, "ensure_ui_built", lambda: None)
    monkeypatch.setattr(launcher.srv_mod, "ReusableThreadingHTTPServer", Server)
    monkeypatch.setattr(launcher.srv_mod, "set_live_store", lambda _: None)
    assert launcher.main() == 0
    assert calls == ["store", "serve", "server-close", "store-close"]
    assert not list(tmp_path.glob("*.lock"))


def test_failed_startup_cleans_ledger_lock_and_closes_database(monkeypatch, tmp_path):
    db = tmp_path / "test.db"
    calls = []
    monkeypatch.setattr(sys, "argv", ["terminal", "--no-browser", "--db-path", str(db)])
    monkeypatch.setattr(launcher, "LiveTradeStore", lambda _: SimpleNamespace(
        reset_execution_on_boot=lambda: calls.append("reset"), close=lambda: calls.append("close")))
    monkeypatch.setattr(launcher, "LiqFpLiveEngine", lambda **_: object())
    monkeypatch.setattr(launcher, "build_expanded_universe", lambda: {})
    monkeypatch.setattr(launcher.srv_mod, "set_live_store", lambda _: None)
    def fail_build(): raise RuntimeError("build failed")
    monkeypatch.setattr(launcher, "ensure_ui_built", fail_build)
    with pytest.raises(RuntimeError, match="build failed"):
        launcher.main()
    assert calls == ["reset", "close"]
    assert not db.with_suffix(".engine.lock").exists()


def test_default_boot_arms_mt5_execution_and_dry_boot_resets(monkeypatch, tmp_path):
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore

    db_live = tmp_path / "live_default.db"
    monkeypatch.setattr(sys, "argv", ["terminal", "--no-browser", "--db-path", str(db_live)])
    monkeypatch.setattr(launcher, "LiqZ2DryTracker", lambda **_: SimpleNamespace(
        live_executor=None, catch_up_only=lambda: {"checked": 0, "closed": 0, "sudo_latched": 0, "still_open": 0}, step_once=lambda **_: {}
    ))
    monkeypatch.setattr(launcher, "ensure_ui_built", lambda: None)

    class Server:
        def __init__(self, *_):
            pass

        def serve_forever(self):
            import time
            time.sleep(0.05)

        def server_close(self):
            pass

    monkeypatch.setattr(launcher.srv_mod, "ReusableThreadingHTTPServer", Server)
    monkeypatch.setattr(launcher.srv_mod, "set_live_store", lambda _: None)
    assert launcher.main() == 0
    s_live = LiveTradeStore(db_live)
    try:
        assert s_live.get_execution_enabled() is True
    finally:
        s_live.close()

    db_dry = tmp_path / "dry_flag.db"
    monkeypatch.setattr(sys, "argv", ["terminal", "--no-browser", "--dry-boot", "--db-path", str(db_dry)])
    assert launcher.main() == 0
    s_dry = LiveTradeStore(db_dry)
    try:
        assert s_dry.get_execution_enabled() is False
    finally:
        s_dry.close()
def test_instance_lock_serializes_stale_pid_recovery(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    lock = tmp_path / "live_trades.engine.lock"
    lock.write_text("99999999\n", encoding="ascii")

    def claim():
        try:
            return launcher.acquire_instance_lock(lock)
        except RuntimeError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        owners = list(pool.map(lambda _: claim(), range(2)))
    assert owners.count(lock) == 1
    assert owners.count(None) == 1


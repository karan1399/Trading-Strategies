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

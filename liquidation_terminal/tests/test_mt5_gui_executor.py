"""Tests for MT5 F9 GUI order automation and Z2LiveExecutor GUI fallback integration."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from liquidation_terminal.engine.mt5_gui_executor import (
    CTRL_BUY_BTN,
    CTRL_COMMENT_EDIT,
    CTRL_FILL_TABS,
    CTRL_LIMIT_BUY_BTN,
    CTRL_LIMIT_EXEC,
    CTRL_LIMIT_OK_BTN,
    CTRL_LIMIT_PRICE_EDIT,
    CTRL_LIMIT_SELL_BTN,
    CTRL_OK_BTN,
    CTRL_SELL_BTN,
    CTRL_SL_EDIT,
    CTRL_SYM_EDIT,
    CTRL_TP_EDIT,
    CTRL_VOLUME_EDIT,
    Win32GuiDriver,
    place_limit_order_via_gui,
    place_market_order_via_gui,
)


class _FakeGuiDriver:
    TAB_RING = [
        CTRL_SYM_EDIT,
        CTRL_VOLUME_EDIT,
        CTRL_SL_EDIT,
        CTRL_TP_EDIT,
        CTRL_FILL_TABS,
        CTRL_COMMENT_EDIT,
        CTRL_SELL_BTN,
        CTRL_BUY_BTN,
    ]

    def __init__(self, *, symbol_override: str | None = None, break_sl_readback: bool = False, extra_tab: bool = False, mt5_stub: object | None = None, trade_side: str = "sell", fill_lots: float = 0.05, prev_hwnd: int = 7777, drop_first_f9: bool = False, disable_limit_btn: bool = False) -> None:
        self.mt5_hwnd = 1001
        self.mt5_pid = 4242
        self.dlg_hwnd = 2001
        self.dlg_open = False
        self.ok_visible = False
        self.limit_mode = False
        self.drop_first_f9 = drop_first_f9
        self.f9_calls = 0
        self.disable_limit_btn = disable_limit_btn
        self.prev_hwnd = prev_hwnd
        self.front_hwnd = prev_hwnd
        self.focus_idx = 0
        self.active_title = "Order: EURUSD - Euro vs US Dollar"
        self.values: dict[int, str] = {
            CTRL_SYM_EDIT: "EURUSD, Euro",
            CTRL_VOLUME_EDIT: "0.01",
            CTRL_LIMIT_PRICE_EDIT: "0.00000",
            CTRL_SL_EDIT: "0.00",
            CTRL_TP_EDIT: "0.00",
            CTRL_COMMENT_EDIT: "",
        }
        self.selected_all = False
        self.keys: list[str] = []
        self.symbol_override = symbol_override
        self.break_sl_readback = break_sl_readback
        self.extra_tab = extra_tab
        self.mt5_stub = mt5_stub
        self.trade_side = trade_side
        self.fill_lots = fill_lots
        self.submitted = False

    def get_foreground_window(self) -> int:
        return self.front_hwnd

    def find_mt5_window(self, expected_login: int | None = None) -> tuple[int, int]:
        return (self.mt5_hwnd, self.mt5_pid)

    def bring_to_front(self, hwnd: int) -> bool:
        self.front_hwnd = hwnd
        return True

    def find_order_dialog(self, pid: int) -> int:
        return self.dlg_hwnd if self.dlg_open else 0

    def get_window_text(self, hwnd: int) -> str:
        return self.active_title if hwnd == self.dlg_hwnd else "12198074 - FundedNext"

    def is_window(self, hwnd: int) -> bool:
        return hwnd == self.dlg_hwnd and self.dlg_open

    def is_visible(self, hwnd: int) -> bool:
        if hwnd in (CTRL_OK_BTN, CTRL_LIMIT_OK_BTN):
            return self.ok_visible
        return True

    def is_enabled(self, hwnd: int) -> bool:
        if self.disable_limit_btn and hwnd in (CTRL_LIMIT_BUY_BTN, CTRL_LIMIT_SELL_BTN):
            return False
        return True

    def find_child(self, parent_hwnd: int, ctrl_id: int) -> int:
        return ctrl_id

    def get_ctrl_id(self, hwnd: int) -> int:
        return int(hwnd)

    def get_focus(self, dlg_hwnd: int) -> int:
        if hasattr(self, "focused_ctrl"):
            return self.focused_ctrl
        return self.TAB_RING[self.focus_idx % len(self.TAB_RING)]

    def wm_get_text(self, hwnd: int) -> str:
        if hwnd == CTRL_SL_EDIT and self.break_sl_readback:
            return "99999.99"
        return self.values.get(hwnd, "")

    def click_center(self, hwnd: int) -> None:
        self.selected_all = False
        if hwnd == CTRL_SYM_EDIT:
            self.focus_idx = 0
            self.focused_ctrl = CTRL_SYM_EDIT
        elif hwnd == CTRL_LIMIT_EXEC:
            self.limit_mode = True
        elif hwnd in (CTRL_VOLUME_EDIT, CTRL_LIMIT_PRICE_EDIT, CTRL_SL_EDIT, CTRL_TP_EDIT, CTRL_COMMENT_EDIT):
            self.focused_ctrl = hwnd
        elif hwnd in (CTRL_LIMIT_BUY_BTN, CTRL_LIMIT_SELL_BTN):
            self.submitted = True
            self.ok_visible = True
            if self.mt5_stub is not None:
                sym_tok = self.values[CTRL_SYM_EDIT].split(",", 1)[0].strip()
                is_sell_l = hwnd == CTRL_LIMIT_SELL_BTN
                self.mt5_stub.orders.append(
                    SimpleNamespace(
                        ticket=8800999 if not is_sell_l else 8801000,
                        symbol=sym_tok,
                        type=3 if is_sell_l else 2,
                        volume_initial=float(self.values[CTRL_VOLUME_EDIT] or 0.01),
                        volume_current=float(self.values[CTRL_VOLUME_EDIT] or 0.01),
                        price_open=float(self.values[CTRL_LIMIT_PRICE_EDIT] or 0.0),
                        sl=float(self.values[CTRL_SL_EDIT] or 0.0),
                        tp=float(self.values[CTRL_TP_EDIT] or 0.0),
                        magic=0,
                        comment=self.values[CTRL_COMMENT_EDIT],
                    )
                )
        elif hwnd in (CTRL_OK_BTN, CTRL_LIMIT_OK_BTN):
            self.dlg_open = False

    def hotkey(self, *keys: str) -> None:
        self.keys.append("+".join(keys))
        if keys == ("ctrl", "a"):
            self.selected_all = True
        elif keys == ("alt", "tab") and self.prev_hwnd:
            self.front_hwnd = self.prev_hwnd

    def press_key(self, key: str) -> None:
        self.keys.append(key)
        if key == "f9":
            self.f9_calls += 1
            if self.drop_first_f9 and self.f9_calls == 1:
                return None
            self.dlg_open = True
            self.focus_idx = 0
            if hasattr(self, "focused_ctrl"):
                delattr(self, "focused_ctrl")
        elif key == "esc":
            self.dlg_open = False
        elif key == "backspace":
            if self.selected_all:
                cid = self.get_focus(self.dlg_hwnd)
                self.values[cid] = ""
                self.selected_all = False
        elif key == "down":
            pass
        elif key == "enter":
            if self.get_focus(self.dlg_hwnd) == CTRL_SYM_EDIT:
                raw = self.symbol_override or self.values[CTRL_SYM_EDIT].strip().upper()
                self.active_title = f"Order: {raw} - Instrument"
                self.values[CTRL_SYM_EDIT] = f"{raw}, Instrument"
        elif key == "tab":
            if hasattr(self, "focused_ctrl"):
                delattr(self, "focused_ctrl")
            step = 2 if (self.extra_tab and self.get_focus(self.dlg_hwnd) == CTRL_COMMENT_EDIT) else 1
            self.focus_idx = (self.focus_idx + step) % len(self.TAB_RING)
        elif key == "space":
            cid = self.get_focus(self.dlg_hwnd)
            if cid in (CTRL_SELL_BTN, CTRL_BUY_BTN):
                self.submitted = True
                self.ok_visible = True
                if self.mt5_stub is not None:
                    sym_tok = self.values[CTRL_SYM_EDIT].split(",", 1)[0].strip()
                    self.mt5_stub.positions.append(
                        SimpleNamespace(
                            ticket=8800123,
                            identifier=8800123,
                            symbol=sym_tok,
                            type=1 if cid == CTRL_SELL_BTN else 0,
                            volume=self.fill_lots,
                            price_open=22000.0 if cid == CTRL_SELL_BTN else 6900.0,
                            sl=float(self.values[CTRL_SL_EDIT] or 0.0),
                            tp=float(self.values[CTRL_TP_EDIT] or 0.0),
                            profit=0.0,
                            swap=0.0,
                            commission=0.0,
                            magic=0,
                            comment=self.values[CTRL_COMMENT_EDIT],
                            time=1_797_405_000,
                        )
                    )

    def write_text(self, text: str) -> None:
        cid = self.get_focus(self.dlg_hwnd)
        if self.selected_all:
            self.values[cid] = text
            self.selected_all = False
        else:
            self.values[cid] = self.values.get(cid, "") + text

    def sleep(self, sec: float) -> None:
        return None


def test_gui_executor_sell_and_buy_exact_tab_sequence() -> None:
    mt5_sell = SimpleNamespace(positions=[])
    mt5_sell.positions_get = lambda **kw: list(mt5_sell.positions)
    drv_sell = _FakeGuiDriver(mt5_stub=mt5_sell, trade_side="sell", fill_lots=0.05)

    res_s = place_market_order_via_gui(
        symbol="HK50", side="sell", lots=0.05, sl=22450.0, tp=21200.0,
        comment="z2_bos_30m", digits=2, expected_login=12198074, mt5_mod=mt5_sell, driver=drv_sell,
    )
    assert res_s.retcode == 10009
    assert res_s.order == 8800123
    assert res_s.method == "GUI_F9"
    assert drv_sell.submitted is True
    assert drv_sell.keys.count("tab") == 6  # Vol(1) + SL(1) + TP(1) + 3 tabs to Sell
    assert drv_sell.values[CTRL_COMMENT_EDIT] == "z2_bos_30m"
    assert drv_sell.dlg_open is False
    assert "alt+tab" in drv_sell.keys and drv_sell.front_hwnd == 7777

    mt5_buy = SimpleNamespace(positions=[])
    mt5_buy.positions_get = lambda **kw: list(mt5_buy.positions)
    drv_buy = _FakeGuiDriver(mt5_stub=mt5_buy, trade_side="buy", fill_lots=0.02)

    res_b = place_market_order_via_gui(
        symbol="SPX500", side="buy", lots=0.02, sl=6850.0, tp=7200.0,
        comment="z2_bos_30m", digits=2, expected_login=12198074, mt5_mod=mt5_buy, driver=drv_buy,
    )
    assert res_b.retcode == 10009
    assert drv_buy.submitted is True
    assert drv_buy.keys.count("tab") == 7  # Vol(1) + SL(1) + TP(1) + 4 tabs to Buy
    assert drv_buy.dlg_open is False
    assert "alt+tab" in drv_buy.keys and drv_buy.front_hwnd == 7777


def test_gui_window_selection_requires_exact_unique_account() -> None:
    driver = object.__new__(Win32GuiDriver)
    titles = {1: "912198074 - FundedNext", 2: "123456 - Other"}
    driver._wgui = SimpleNamespace(
        EnumWindows=lambda callback, _: [callback(hwnd, None) for hwnd in titles],
        IsWindowVisible=lambda _: True,
        GetClassName=lambda _: "MetaQuotes::MetaTrader::5.00",
        GetWindowText=titles.get,
    )
    driver._wproc = SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (0, 4000 + hwnd))
    assert driver.find_mt5_window(12198074) == (0, 0)
    titles[2] = "12198074 - FundedNext-Server"
    assert driver.find_mt5_window(12198074) == (2, 4002)
    titles[3] = "12198074 - Another instance"
    assert driver.find_mt5_window(12198074) == (0, 0)


def test_gui_stops_when_foreground_is_lost_before_submit() -> None:
    driver = _FakeGuiDriver()

    def lose_foreground():
        driver.front_hwnd = 7777
        return ()

    result = place_market_order_via_gui(
        symbol="HK50", side="sell", lots=0.05, sl=22450, tp=21200,
        driver=driver, mt5_mod=SimpleNamespace(positions_get=lose_foreground),
    )
    assert result.comment == "GUI_SUBMIT_CONTEXT_CHANGED"
    assert not driver.submitted


def test_gui_symbol_edit_cannot_override_a_different_dialog_title() -> None:
    class AmbiguousSymbol(_FakeGuiDriver):
        def get_window_text(self, hwnd):
            if hwnd == self.dlg_hwnd:
                return "Order: BTCUSD - Instrument"
            return super().get_window_text(hwnd)

    driver = AmbiguousSymbol()
    result = place_market_order_via_gui(
        symbol="BTCUSD.pi", side="sell", lots=0.05, sl=22450, tp=21200,
        driver=driver, dry_run=True,
    )
    assert result.comment.startswith("GUI_SYMBOL_MISMATCH")
    assert not driver.submitted


def test_gui_executor_aborts_fail_closed_on_mismatches_or_dry_run() -> None:
    drv_sym = _FakeGuiDriver(symbol_override="WRONG")
    r_sym = place_market_order_via_gui(symbol="HK50", side="sell", lots=0.05, sl=22450.0, tp=21200.0, driver=drv_sym)
    assert r_sym.retcode == -1 and "GUI_SYMBOL_MISMATCH" in r_sym.comment and not drv_sym.submitted
    assert "alt+tab" in drv_sym.keys and drv_sym.front_hwnd == 7777

    drv_sl = _FakeGuiDriver(break_sl_readback=True)
    r_sl = place_market_order_via_gui(symbol="HK50", side="sell", lots=0.05, sl=22450.0, tp=21200.0, driver=drv_sl)
    assert r_sl.retcode == -1 and "GUI_READBACK_MISMATCH" in r_sl.comment and not drv_sl.submitted
    assert "alt+tab" in drv_sl.keys and drv_sl.front_hwnd == 7777

    drv_tab = _FakeGuiDriver(extra_tab=True)
    r_tab = place_market_order_via_gui(symbol="HK50", side="sell", lots=0.05, sl=22450.0, tp=21200.0, driver=drv_tab)
    assert r_tab.retcode == -1 and "GUI_FOCUS_MISMATCH" in r_tab.comment and not drv_tab.submitted
    assert "alt+tab" in drv_tab.keys and drv_tab.front_hwnd == 7777

    drv_dry = _FakeGuiDriver()
    r_dry = place_market_order_via_gui(symbol="HK50", side="sell", lots=0.05, sl=22450.0, tp=21200.0, dry_run=True, driver=drv_dry)
    assert r_dry.retcode == 10009 and r_dry.comment == "GUI_F9_DRY_OK" and not drv_dry.submitted and not drv_dry.dlg_open
    assert "alt+tab" in drv_dry.keys and drv_dry.front_hwnd == 7777


def test_z2_live_executor_routes_via_gui_when_algo_trading_off(tmp_path: Path) -> None:
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    now_i = 1_797_405_000
    now_i -= now_i % 1800

    class FakeAlgoOffMT5:
        TRADE_ACTION_DEAL = 1
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self) -> None:
            self.sent: list[dict] = []
            # Pre-existing manual trade untouched
            self.positions = [
                SimpleNamespace(
                    ticket=216629095, identifier=216629095, symbol="BTCUSD", type=1, volume=0.02,
                    price_open=45702.40, sl=46453.00, tp=42220.00, profit=25.00, swap=0.0, commission=0.0,
                    magic=0, comment="", time=now_i - 50000,
                )
            ]

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=False)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=5213.80, equity=5238.80,
                profit=25.0, margin_free=4200.0, margin_level=500.0,
                server="FundedNext-Server", company="FundedNext Ltd",
            )
        def symbol_select(self, sym, enable=True): return sym == "HK50"
        def symbol_info(self, sym):
            if sym == "HK50":
                return SimpleNamespace(name="HK50", visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=1.0)
            if sym == "BTCUSD":
                return SimpleNamespace(name="BTCUSD", visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=1.0)
            return None
        def symbol_info_tick(self, sym):
            if sym == "HK50":
                return SimpleNamespace(bid=22000.0, ask=22002.0, time=now_i + 60, time_msc=(now_i + 60) * 1000)
            return SimpleNamespace(bid=44450.0, ask=44470.0, time=now_i + 60, time_msc=(now_i + 60) * 1000)
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == 0 else (op - cl)
            return round(diff * vol * 1.0, 4)
        def order_calc_margin(self, otype, sym, vol, op): return op * vol * 0.05
        def positions_get(self, **kw):
            sym_f = kw.get("symbol")
            return [p for p in self.positions if not sym_f or p.symbol == sym_f]
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req):
            self.sent.append(dict(req))
            return SimpleNamespace(retcode=10027, comment="AutoTrading disabled")

    mt5_f = FakeAlgoOffMT5()
    gui_calls: list[dict] = []

    def fake_gui_exec(**kw):
        gui_calls.append(dict(kw))
        tk = 9901122
        mt5_f.positions.append(
            SimpleNamespace(
                ticket=tk, identifier=tk, symbol=kw["symbol"], type=1, volume=kw["lots"],
                price_open=22000.0, sl=kw["sl"], tp=kw["tp"], profit=1.50, swap=0.0, commission=0.0,
                magic=0, comment="", time=now_i + 60,
            )
        )
        return SimpleNamespace(retcode=10009, order=tk, deal=tk, position=tk, price=22000.0, volume=kw["lots"], comment="GUI_F9", method="GUI_F9")

    store = LiveTradeStore(tmp_path / "gui_fallback.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, gui_fallback=True, gui_executor=fake_gui_exec)
        cb_fresh = now_i - 1800
        sig = {
            "sym": "HK50", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb_fresh, "confirmedAt": now_i,
            "confirmClose": 22000.0, "sl": 22250.0, "tp2r": 21125.0, "tpRMult": 3.5,
            "atr": 111.11, "zScore": 2.9, "liquidationUsd": 2_000_000.0,
        }
        out = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=now_i + 60)
        assert out["mt5_status"]["trade_allowed"] is False
        assert out["mt5_status"]["gui_fallback"] is True
        assert out["mt5_status"]["reason"] == "GUI_F9_READY"
        assert len(mt5_f.sent) == 0
        assert len(gui_calls) == 1
        assert gui_calls[0]["symbol"] == "HK50" and gui_calls[0]["side"] == "short"
        assert gui_calls[0]["sl"] == 22250.0 and gui_calls[0]["tp"] == 21125.0
        assert len(out["open_positions"]) == 2
        hk_pos = next(p for p in out["open_positions"] if p["symbol"] == "HK50")
        btc_pos = next(p for p in out["open_positions"] if p["symbol"] == "BTCUSD")
        assert hk_pos["is_engine"] is True
        assert btc_pos["is_engine"] is False  # pre-existing manual untouched

        dash = store.get_dashboard_snapshot()["pnl_summary"]
        assert abs(dash["mt5_engine_floating_pnl_usd"] - 1.50) < 1e-6
        assert abs(dash["mt5_manual_floating_pnl_usd"] - 25.00) < 1e-6
    finally:
        store.close()


def test_gui_executor_limit_order_and_f9_retry() -> None:
    """Verify F9 retry recovers from single dropped F9 keystroke and Limit Order Buy/Sell path works."""
    mt5_stub = SimpleNamespace(positions=[], orders=[])
    mt5_stub.positions_get = lambda **kw: list(mt5_stub.positions)
    mt5_stub.orders_get = lambda **kw: list(mt5_stub.orders)

    # 1. Market F9 retries automatically after a single missed F9 dialog open.
    drv_retry = _FakeGuiDriver(mt5_stub=mt5_stub, trade_side="sell", fill_lots=0.05, drop_first_f9=True)
    res_mkt = place_market_order_via_gui(
        symbol="NVDA", side="sell", lots=0.05, sl=124.5, tp=113.0,
        comment="z2_bos_30m", digits=2, expected_login=12198074, mt5_mod=mt5_stub, driver=drv_retry,
    )
    assert res_mkt.retcode == 10009 and drv_retry.f9_calls == 2

    # 2. Buy Limit via GUI places pending order cleanly (retcode=10008).
    drv_buy_lim = _FakeGuiDriver(mt5_stub=mt5_stub)
    res_buy = place_limit_order_via_gui(
        symbol="NZDCHF", side="buy", limit_price=0.46456, lots=0.12,
        sl=0.46344, tp=0.46850, comment="z2_bos_30m", digits=5,
        expected_login=12198074, mt5_mod=mt5_stub, driver=drv_buy_lim,
    )
    assert res_buy.retcode == 10008 and res_buy.order == 8800999
    assert drv_buy_lim.limit_mode is True and drv_buy_lim.submitted is True
    assert drv_buy_lim.values[CTRL_LIMIT_PRICE_EDIT] == "0.46456"
    assert "alt+tab" in drv_buy_lim.keys and drv_buy_lim.front_hwnd == 7777

    # 3. Fail-closed aborts on disabled Buy/Sell Limit button or SL readback mismatch.
    drv_dis = _FakeGuiDriver(mt5_stub=mt5_stub, disable_limit_btn=True)
    res_dis = place_limit_order_via_gui(
        symbol="NZDCHF", side="buy", limit_price=0.46456, lots=0.12,
        sl=0.46344, tp=0.46850, digits=5, mt5_mod=mt5_stub, driver=drv_dis,
    )
    assert res_dis.retcode == -1 and res_dis.comment == "GUI_LIMIT_BUTTON_DISABLED"
    drv_bad = _FakeGuiDriver(mt5_stub=mt5_stub, break_sl_readback=True)
    res_bad = place_limit_order_via_gui(
        symbol="NZDCHF", side="sell", limit_price=0.46800, lots=0.12,
        sl=0.46950, tp=0.46200, digits=5, mt5_mod=mt5_stub, driver=drv_bad,
    )
    assert res_bad.retcode == -1 and "GUI_LIMIT_READBACK_MISMATCH" in res_bad.comment


def test_z2_live_executor_spx_proxy_scaling_and_quiet_bar_lag(tmp_path: Path) -> None:
    """SPY/SPX (~694) maps cleanly to MT5 SPX500 (~6938, 10x, cs=10) even with 1-bar quiet lag."""
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    now_i = 1_797_411_600
    cb_fresh = now_i - 1800

    class FakeSpxMT5:
        TRADE_ACTION_DEAL = 1
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self) -> None:
            self.positions: list = []

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=False)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=5200.0, equity=5200.0,
                profit=0.0, margin_free=4000.0, margin_level=500.0,
                server="FundedNext-Server", company="FundedNext Ltd",
            )
        def symbol_select(self, sym, enable=True): return sym == "SPX500"
        def symbol_info(self, sym):
            if sym == "SPX500":
                return SimpleNamespace(name="SPX500", visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=10.0)
            return None
        def symbol_info_tick(self, sym):
            return SimpleNamespace(bid=6938.20, ask=6938.80, time=now_i + 60, time_msc=(now_i + 60) * 1000)
        def copy_rates_from_pos(self, sym, tf, start, count):
            # 1-bar quiet-tick lag: latest closed bar on SPX500 is cb_fresh - 1800
            return [
                {"time": cb_fresh - 3600, "close": 6930.0},
                {"time": cb_fresh - 1800, "close": 6941.0},
            ]
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == 0 else (op - cl)
            return round(diff * vol * 10.0, 4)
        def order_calc_margin(self, otype, sym, vol, op): return op * vol * 0.01
        def positions_get(self, **kw):
            sym_f = kw.get("symbol")
            return [p for p in self.positions if not sym_f or p.symbol == sym_f]
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req): return SimpleNamespace(retcode=10027, comment="AutoTrading disabled")

    mt5_f = FakeSpxMT5()
    gui_calls: list[dict] = []

    def fake_gui(**kw):
        gui_calls.append(dict(kw))
        mt5_f.positions.append(
            SimpleNamespace(
                ticket=9902001, identifier=9902001, symbol="SPX500", type=1, volume=kw["lots"],
                price_open=6938.20, sl=kw["sl"], tp=kw["tp"], profit=0.0, swap=0.0, commission=0.0,
                magic=0, comment="z2_bos_30m", time=now_i + 60,
            )
        )
        return SimpleNamespace(retcode=10009, order=9902001, deal=9902001, position=9902001, price=6938.20, volume=kw["lots"], comment="GUI_F9", method="GUI_F9")

    store = LiveTradeStore(tmp_path / "spx_proxy.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, per_trade_risk_usd=20.0, gui_fallback=True, gui_executor=fake_gui)
        sig = {
            "sym": "SPX", "side": "short", "setupTag": "Z2", "tradeStatus": "RUNNING",
            "confirmBarAt": cb_fresh, "confirmedAt": now_i,
            "confirmClose": 694.19, "sl": 697.486, "tp2r": 682.654, "tpRMult": 3.5,
            "atr": 1.465, "zScore": 2.6, "liquidationUsd": 5_000_000.0,
        }
        out = ex.step(signals=[sig], closed_bars_by_sym={}, now_ts=now_i + 60)
        assert not any(a.get("status") == "PROXY_DRIFT_UNKNOWN" for a in out["recent_actions"])
        assert len(gui_calls) == 1
        call = gui_calls[0]
        assert call["symbol"] == "SPX500" and call["side"] == "short"
        assert 0.05 <= call["lots"] <= 0.08  # ~$20-$25 risk on 32.94 SPX500 SL distance * 10
        assert 6970.0 < call["sl"] < 6995.0  # scaled ~10x + spread shield
        assert 6815.0 < call["tp"] < 6835.0  # scaled ~10x 3.5R target
    finally:
        store.close()


def test_gui_executor_limit_order_and_f9_retry() -> None:
    """Verify F9 retry recovers from single dropped F9 keystroke and Limit Order Buy/Sell path works."""
    mt5_stub = SimpleNamespace(positions=[], orders=[])
    mt5_stub.positions_get = lambda **kw: list(mt5_stub.positions)
    mt5_stub.orders_get = lambda **kw: list(mt5_stub.orders)

    # 1. Market F9 retries automatically after a single missed F9 dialog open.
    drv_retry = _FakeGuiDriver(mt5_stub=mt5_stub, trade_side="sell", fill_lots=0.05, drop_first_f9=True)
    res_mkt = place_market_order_via_gui(
        symbol="NVDA", side="sell", lots=0.05, sl=124.5, tp=113.0,
        comment="z2_bos_30m", digits=2, expected_login=12198074, mt5_mod=mt5_stub, driver=drv_retry,
    )
    assert res_mkt.retcode == 10009 and drv_retry.f9_calls == 2

    # 2. Buy Limit via GUI places pending order cleanly (retcode=10008).
    drv_buy_lim = _FakeGuiDriver(mt5_stub=mt5_stub)
    res_buy = place_limit_order_via_gui(
        symbol="NZDCHF", side="buy", limit_price=0.46456, lots=0.12,
        sl=0.46344, tp=0.46850, comment="z2_bos_30m", digits=5,
        expected_login=12198074, mt5_mod=mt5_stub, driver=drv_buy_lim,
    )
    assert res_buy.retcode == 10008 and res_buy.order == 8800999
    assert drv_buy_lim.limit_mode is True and drv_buy_lim.submitted is True
    assert drv_buy_lim.values[CTRL_LIMIT_PRICE_EDIT] == "0.46456"
    assert "alt+tab" in drv_buy_lim.keys and drv_buy_lim.front_hwnd == 7777

    # 3. Fail-closed aborts on disabled Buy/Sell Limit button or SL readback mismatch.
    drv_dis = _FakeGuiDriver(mt5_stub=mt5_stub, disable_limit_btn=True)
    res_dis = place_limit_order_via_gui(
        symbol="NZDCHF", side="buy", limit_price=0.46456, lots=0.12,
        sl=0.46344, tp=0.46850, digits=5, mt5_mod=mt5_stub, driver=drv_dis,
    )
    assert res_dis.retcode == -1 and res_dis.comment == "GUI_LIMIT_BUTTON_DISABLED"
    drv_bad = _FakeGuiDriver(mt5_stub=mt5_stub, break_sl_readback=True)
    res_bad = place_limit_order_via_gui(
        symbol="NZDCHF", side="sell", limit_price=0.46800, lots=0.12,
        sl=0.46950, tp=0.46200, digits=5, mt5_mod=mt5_stub, driver=drv_bad,
    )
    assert res_bad.retcode == -1 and "GUI_LIMIT_READBACK_MISMATCH" in res_bad.comment


def test_z2_live_executor_long_and_short_e2e_and_runtime_10027_fallback(tmp_path: Path) -> None:
    """Both LONG and SHORT signals flow end-to-end from scan_candles_z2_state through runtime 10027 -> F9 GUI + Alt+Tab."""
    from liquidation_terminal.engine.liq_z2_tracker import scan_candles_z2_state
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    t0 = 1_797_321_600  # 00:00 UTC aligned day
    day_bars = []
    # Build 65 closed 30m bars (62 bars -> spike at 61, BOS at 62, confirm at 64)
    for i in range(65):
        ts = t0 + i * 1800
        close_v = 0.8000
        high_v = 0.8010
        low_v = 0.7990
        qv = 1_000_000.0 + (i % 5) * 100_000.0
        l_liq = 1000.0 + (i % 5) * 100.0
        s_liq = 1000.0 + (i % 5) * 100.0
        if i == 62:  # Spike bar below Day VWAP (~0.8000) with Long Liq Z > 3 & VolZ > 0.5
            close_v, high_v, low_v = 0.7920, 0.7945, 0.7910
            qv = 4_000_000.0
            l_liq = 900_000.0
        elif i == 63:  # BOS bar closes above spike high (0.7945) & still below VWAP (~0.799)
            close_v, high_v, low_v = 0.7955, 0.7960, 0.7915
            qv = 4_000_000.0
        day_bars.append({
            "time": ts, "open": 0.8000, "high": high_v, "low": low_v, "close": close_v,
            "qvol": qv, "synthLongLiqUsd": l_liq, "synthShortLiqUsd": s_liq,
            "liqSource": "fx_swept_pools", "isClosed": True,
        })
    cutoff_ts = day_bars[-1]["time"] + 1800
    long_trend = [{"time": (t0 - 250 * 14400) + k * 14400, "close": 0.7000 + 0.0003 * k} for k in range(260)]
    sc_long = scan_candles_z2_state(
        "USDCHF", day_bars, long_trend, cutoff_ts,
        scan_sides=("long",), tail_is_forming=False, narrative_bias="LONG",
    )
    assert len(sc_long["signals"]) >= 1
    long_sig = sc_long["signals"][-1]
    assert long_sig["side"] == "long" and long_sig["setupTag"] == "Z2"

    # Build paired SHORT signal via Z2 scanner
    short_bars = []
    for i in range(65):
        ts = t0 + i * 1800
        close_v, high_v, low_v = 22000.0, 22020.0, 21980.0
        qv = 1_000_000.0 + (i % 5) * 100_000.0
        l_liq = 1000.0 + (i % 5) * 100.0
        s_liq = 1000.0 + (i % 5) * 100.0
        if i == 62:  # Spike bar above Day VWAP (~22000) with Short Liq Z > 2 & VolZ > 0.5
            close_v, high_v, low_v = 22250.0, 22300.0, 22180.0
            qv = 4_000_000.0
            s_liq = 2_000_000.0
        elif i == 63:  # BOS bar closes below spike low (22180) & still above VWAP (~22008)
            close_v, high_v, low_v = 22120.0, 22240.0, 22100.0
            qv = 4_000_000.0
        short_bars.append({
            "time": ts, "open": 22000.0, "high": high_v, "low": low_v, "close": close_v,
            "qvol": qv, "synthLongLiqUsd": l_liq, "synthShortLiqUsd": s_liq,
            "liqSource": "legend", "isClosed": True,
        })
    short_trend = [{"time": (t0 - 250 * 14400) + k * 14400, "close": 22800.0 - 2.0 * k} for k in range(260)]
    sc_short = scan_candles_z2_state(
        "HK50", short_bars, short_trend, cutoff_ts,
        scan_sides=("short",), tail_is_forming=False, narrative_bias="SHORT",
    )
    assert len(sc_short["signals"]) >= 1
    short_sig = sc_short["signals"][-1]
    assert short_sig["side"] == "short" and short_sig["setupTag"] == "Z2"

    now_i = int(long_sig["confirmedAt"])

    class FakeRuntime10027MT5:
        TRADE_ACTION_DEAL = 1
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self) -> None:
            self.positions: list = []
            self.api_attempts = 0
            self.gui_drivers: list[_FakeGuiDriver] = []

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)  # reports True, then rejects 10027 at runtime!
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=5200.0, equity=5200.0,
                profit=0.0, margin_free=4000.0, margin_level=500.0,
                server="FundedNext-Server", company="FundedNext Ltd",
            )
        def symbol_select(self, sym, enable=True): return sym in ("USDCHF", "HK50")
        def symbol_info(self, sym):
            if sym == "USDCHF":
                return SimpleNamespace(name="USDCHF", visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=5, point=0.00001, trade_stops_level=0, filling_mode=3, trade_contract_size=100000.0)
            if sym == "HK50":
                return SimpleNamespace(name="HK50", visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=1.0)
            return None
        def symbol_info_tick(self, sym):
            if sym == "USDCHF":
                return SimpleNamespace(bid=0.79545, ask=0.79555, time=now_i + 60, time_msc=(now_i + 60) * 1000)
            return SimpleNamespace(bid=22119.5, ask=22120.5, time=now_i + 60, time_msc=(now_i + 60) * 1000)
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == 0 else (op - cl)
            cs = 100000.0 if sym == "USDCHF" else 1.0
            return round(diff * vol * cs, 4)
        def order_calc_margin(self, otype, sym, vol, op): return op * vol * 0.02
        def positions_get(self, **kw):
            sym_f = kw.get("symbol")
            return [p for p in self.positions if not sym_f or p.symbol == sym_f]
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req):
            self.api_attempts += 1
            return SimpleNamespace(retcode=10027, comment="AutoTrading disabled")

    mt5_f = FakeRuntime10027MT5()

    def gui_through_real_driver(**kw):
        drv = _FakeGuiDriver(mt5_stub=mt5_f, trade_side="buy" if kw["side"] == "long" else "sell", fill_lots=kw["lots"])
        mt5_f.gui_drivers.append(drv)
        return place_market_order_via_gui(**{**kw, "driver": drv})

    store = LiveTradeStore(tmp_path / "e2e_both.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, gui_fallback=True, gui_executor=gui_through_real_driver)
        out = ex.step(signals=[long_sig, short_sig], closed_bars_by_sym={}, now_ts=now_i + 60)
        assert mt5_f.api_attempts == 2  # both tried API first and did not get stuck in loop-state!
        assert len(mt5_f.gui_drivers) == 2
        sides_open = {(p["symbol"], p["side"]) for p in out["open_positions"]}
        assert ("HK50", "short") in sides_open
        assert ("USDCHF", "long") in sides_open
        for position in mt5_f.positions:
            quote = mt5_f.symbol_info_tick(position.symbol)
            entry = quote.ask if position.type == 0 else quote.bid
            risk = -mt5_f.order_calc_profit(position.type, position.symbol, position.volume, entry, position.sl)
            assert 0 < risk <= ex.per_trade_risk_usd
        tab_counts = [d.keys.count("tab") for d in mt5_f.gui_drivers]
        assert 6 in tab_counts and 7 in tab_counts  # Sell=6 tabs, Buy=7 tabs
        assert all("alt+tab" in d.keys and d.front_hwnd == 7777 for d in mt5_f.gui_drivers)
    finally:
        store.close()


def test_gui_executor_limit_order_and_f9_retry() -> None:
    """Verify F9 retry recovers from single dropped F9 keystroke and Limit Order Buy/Sell path works."""
    mt5_stub = SimpleNamespace(positions=[], orders=[])
    mt5_stub.positions_get = lambda **kw: list(mt5_stub.positions)
    mt5_stub.orders_get = lambda **kw: list(mt5_stub.orders)

    # 1. Market F9 retries automatically after a single missed F9 dialog open.
    drv_retry = _FakeGuiDriver(mt5_stub=mt5_stub, trade_side="sell", fill_lots=0.05, drop_first_f9=True)
    res_mkt = place_market_order_via_gui(
        symbol="NVDA", side="sell", lots=0.05, sl=124.5, tp=113.0,
        comment="z2_bos_30m", digits=2, expected_login=12198074, mt5_mod=mt5_stub, driver=drv_retry,
    )
    assert res_mkt.retcode == 10009 and drv_retry.f9_calls == 2

    # 2. Buy Limit via GUI places pending order cleanly (retcode=10008).
    drv_buy_lim = _FakeGuiDriver(mt5_stub=mt5_stub)
    res_buy = place_limit_order_via_gui(
        symbol="NZDCHF", side="buy", limit_price=0.46456, lots=0.12,
        sl=0.46344, tp=0.46850, comment="z2_bos_30m", digits=5,
        expected_login=12198074, mt5_mod=mt5_stub, driver=drv_buy_lim,
    )
    assert res_buy.retcode == 10008 and res_buy.order == 8800999
    assert drv_buy_lim.limit_mode is True and drv_buy_lim.submitted is True
    assert drv_buy_lim.values[CTRL_LIMIT_PRICE_EDIT] == "0.46456"
    assert "alt+tab" in drv_buy_lim.keys and drv_buy_lim.front_hwnd == 7777

    # 3. Fail-closed aborts on disabled Buy/Sell Limit button or SL readback mismatch.
    drv_dis = _FakeGuiDriver(mt5_stub=mt5_stub, disable_limit_btn=True)
    res_dis = place_limit_order_via_gui(
        symbol="NZDCHF", side="buy", limit_price=0.46456, lots=0.12,
        sl=0.46344, tp=0.46850, digits=5, mt5_mod=mt5_stub, driver=drv_dis,
    )
    assert res_dis.retcode == -1 and res_dis.comment == "GUI_LIMIT_BUTTON_DISABLED"
    drv_bad = _FakeGuiDriver(mt5_stub=mt5_stub, break_sl_readback=True)
    res_bad = place_limit_order_via_gui(
        symbol="NZDCHF", side="sell", limit_price=0.46800, lots=0.12,
        sl=0.46950, tp=0.46200, digits=5, mt5_mod=mt5_stub, driver=drv_bad,
    )
    assert res_bad.retcode == -1 and "GUI_LIMIT_READBACK_MISMATCH" in res_bad.comment


def test_runtime_10026_server_disabled_falls_back_to_gui(tmp_path: Path) -> None:
    """FundedNext returns retcode=10026 even when terminal_info.trade_allowed=True; SWISS20 -> SWI20 must fall back to F9 GUI."""
    from types import SimpleNamespace
    from liquidation_terminal.engine.liq_z2_tracker import scan_candles_z2_state
    from liquidation_terminal.engine.live_trade_store import LiveTradeStore
    from liquidation_terminal.engine.z2_live_executor import Z2LiveExecutor

    t0 = 1_797_321_600  # 00:00 UTC aligned day
    short_bars = []
    for i in range(65):
        ts = t0 + i * 1800
        close_v, high_v, low_v = 14600.0, 14615.0, 14585.0
        qv = 1_000_000.0 + (i % 5) * 100_000.0
        l_liq = 1000.0 + (i % 5) * 100.0
        s_liq = 1000.0 + (i % 5) * 100.0
        if i == 62:  # Spike bar above Day VWAP (~14600) with Short Liq Z > 2 & VolZ > 0.5
            close_v, high_v, low_v = 14660.0, 14688.2, 14619.7
            qv = 4_000_000.0
            s_liq = 2_000_000.0
        elif i == 63:  # BOS bar closes below spike low (14619.7) & still above VWAP (~14602)
            close_v, high_v, low_v = 14605.9, 14645.0, 14600.0
            qv = 4_000_000.0
        short_bars.append({
            "time": ts, "open": 14600.0, "high": high_v, "low": low_v, "close": close_v,
            "qvol": qv, "synthLongLiqUsd": l_liq, "synthShortLiqUsd": s_liq,
            "liqSource": "legend", "isClosed": True,
        })
    cutoff_ts = short_bars[-1]["time"] + 1800
    swiss_trend = [{"time": (t0 - 250 * 14400) + k * 14400, "close": 15200.0 - 2.0 * k} for k in range(260)]
    sc_short = scan_candles_z2_state(
        "SWISS20", short_bars, swiss_trend, cutoff_ts,
        scan_sides=("short",), tail_is_forming=False, narrative_bias="SHORT",
    )
    assert len(sc_short["signals"]) >= 1
    swiss_sig = sc_short["signals"][-1]
    now_i = int(swiss_sig["confirmedAt"])

    class FakeServer10026MT5:
        TRADE_ACTION_DEAL = 1
        ORDER_TYPE_BUY = 0
        ORDER_TYPE_SELL = 1
        ORDER_TIME_GTC = 0
        ORDER_FILLING_FOK = 0
        ORDER_FILLING_IOC = 1
        TRADE_RETCODE_DONE = 10009
        TRADE_RETCODE_PLACED = 10008

        def __init__(self) -> None:
            self.positions: list = []
            self.api_attempts = 0
            self.gui_drivers: list[_FakeGuiDriver] = []

        def initialize(self, **kw): return True
        def last_error(self): return (1, "OK")
        def terminal_info(self): return SimpleNamespace(trade_allowed=True)
        def account_info(self):
            return SimpleNamespace(
                login=12198074, currency="USD", balance=5459.76, equity=5459.76,
                profit=0.0, margin_free=4000.0, margin_level=500.0,
                server="FundedNext-Server", company="FundedNext Ltd",
            )
        def symbol_select(self, sym, enable=True): return sym == "SWI20"
        def symbol_info(self, sym):
            if sym == "SWI20":
                return SimpleNamespace(name="SWI20", visible=True, trade_mode=4, volume_min=0.01, volume_max=100.0, volume_step=0.01, digits=2, point=0.01, trade_stops_level=0, filling_mode=3, trade_contract_size=10.0)
            return None
        def symbol_info_tick(self, sym):
            return SimpleNamespace(bid=14605.0, ask=14608.0, time=now_i + 60, time_msc=(now_i + 60) * 1000)
        def order_calc_profit(self, otype, sym, vol, op, cl):
            diff = (cl - op) if otype == 0 else (op - cl)
            return round(diff * vol * 10.0, 4)
        def order_calc_margin(self, otype, sym, vol, op): return op * vol * 0.2
        def positions_get(self, **kw):
            sym_f = kw.get("symbol")
            return [p for p in self.positions if not sym_f or p.symbol == sym_f]
        def orders_get(self, **kw): return []
        def history_deals_get(self, d0, d1, **kw): return []
        def order_send(self, req):
            self.api_attempts += 1
            return SimpleNamespace(retcode=10026, comment="AutoTrading disabled by server")

    mt5_f = FakeServer10026MT5()

    def gui_through_real_driver(**kw):
        drv = _FakeGuiDriver(mt5_stub=mt5_f, trade_side="sell", fill_lots=kw["lots"])
        mt5_f.gui_drivers.append(drv)
        return place_market_order_via_gui(**{**kw, "driver": drv})

    store = LiveTradeStore(tmp_path / "e2e_10026.db")
    try:
        store.set_execution_enabled(True, actor="test", now_ts=now_i)
        ex = Z2LiveExecutor(store, mt5_mod=mt5_f, gui_fallback=True, gui_executor=gui_through_real_driver)
        out = ex.step(signals=[swiss_sig], closed_bars_by_sym={}, now_ts=now_i + 60)
        assert mt5_f.api_attempts == 1
        assert len(mt5_f.gui_drivers) == 1
        assert any(p["symbol"] == "SWI20" and p["side"] == "short" for p in out["open_positions"])
        assert mt5_f.gui_drivers[0].keys.count("tab") == 6
        assert "alt+tab" in mt5_f.gui_drivers[0].keys
    finally:
        store.close()


def test_gui_executor_limit_order_and_f9_retry() -> None:
    """Verify F9 retry recovers from single dropped F9 keystroke and Limit Order Buy/Sell path works."""
    mt5_stub = SimpleNamespace(positions=[], orders=[])
    mt5_stub.positions_get = lambda **kw: list(mt5_stub.positions)
    mt5_stub.orders_get = lambda **kw: list(mt5_stub.orders)

    # 1. Market F9 retries automatically after a single missed F9 dialog open.
    drv_retry = _FakeGuiDriver(mt5_stub=mt5_stub, trade_side="sell", fill_lots=0.05, drop_first_f9=True)
    res_mkt = place_market_order_via_gui(
        symbol="NVDA", side="sell", lots=0.05, sl=124.5, tp=113.0,
        comment="z2_bos_30m", digits=2, expected_login=12198074, mt5_mod=mt5_stub, driver=drv_retry,
    )
    assert res_mkt.retcode == 10009 and drv_retry.f9_calls == 2

    # 2. Buy Limit via GUI places pending order cleanly (retcode=10008).
    drv_buy_lim = _FakeGuiDriver(mt5_stub=mt5_stub)
    res_buy = place_limit_order_via_gui(
        symbol="NZDCHF", side="buy", limit_price=0.46456, lots=0.12,
        sl=0.46344, tp=0.46850, comment="z2_bos_30m", digits=5,
        expected_login=12198074, mt5_mod=mt5_stub, driver=drv_buy_lim,
    )
    assert res_buy.retcode == 10008 and res_buy.order == 8800999
    assert drv_buy_lim.limit_mode is True and drv_buy_lim.submitted is True
    assert drv_buy_lim.values[CTRL_LIMIT_PRICE_EDIT] == "0.46456"
    assert "alt+tab" in drv_buy_lim.keys and drv_buy_lim.front_hwnd == 7777

    # 3. Fail-closed aborts on disabled Buy/Sell Limit button or SL readback mismatch.
    drv_dis = _FakeGuiDriver(mt5_stub=mt5_stub, disable_limit_btn=True)
    res_dis = place_limit_order_via_gui(
        symbol="NZDCHF", side="buy", limit_price=0.46456, lots=0.12,
        sl=0.46344, tp=0.46850, digits=5, mt5_mod=mt5_stub, driver=drv_dis,
    )
    assert res_dis.retcode == -1 and res_dis.comment == "GUI_LIMIT_BUTTON_DISABLED"
    drv_bad = _FakeGuiDriver(mt5_stub=mt5_stub, break_sl_readback=True)
    res_bad = place_limit_order_via_gui(
        symbol="NZDCHF", side="sell", limit_price=0.46800, lots=0.12,
        sl=0.46950, tp=0.46200, digits=5, mt5_mod=mt5_stub, driver=drv_bad,
    )
    assert res_bad.retcode == -1 and "GUI_LIMIT_READBACK_MISMATCH" in res_bad.comment

    # 4. _open_order_dialog retries attempt #2 if foreground check misses once on attempt #1.
    from liquidation_terminal.engine.mt5_gui_executor import _open_order_dialog
    drv_fg = _FakeGuiDriver(mt5_stub=mt5_stub)
    orig_fg = drv_fg.get_foreground_window
    calls = {"n": 0}
    def flaky_fg():
        calls["n"] += 1
        return 9999 if calls["n"] == 1 else orig_fg()
    drv_fg.get_foreground_window = flaky_fg  # type: ignore[method-assign]
    assert _open_order_dialog(drv_fg, 1001, 2002) > 0

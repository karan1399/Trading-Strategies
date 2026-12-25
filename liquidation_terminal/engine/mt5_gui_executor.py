"""Win32/UIA desktop automation for MT5 New Order (F9) execution.

Fallback execution path when MT5 Algo Trading (`terminal_info().trade_allowed`)
is disabled on prop/broker accounts while manual New Order (F9) is allowed.
Follows the operator's exact tab sequence and validates every control ID and
`WM_GETTEXT` readback before triggering Market Sell/Buy.
"""
from __future__ import annotations

import argparse
import ctypes
import re
import threading
import time
from types import SimpleNamespace
from typing import Any, Protocol


MT5_WINDOW_CLASS = "MetaQuotes::MetaTrader::5.00"
ORDER_DIALOG_CLASS = "#32770"

# Verified control IDs inside MT5's Market Execution & Limit Order New Order dialogs (#32770).
CTRL_MARKET_EXEC = 0x2B6C     # 11116: 'Market Execution' mode button
CTRL_LIMIT_EXEC = 0x2B6D      # 11117: 'Limit Order' mode button
CTRL_SYM_COMBO = 0x285B       # 10331: 'Symbol:' ComboBox
CTRL_SYM_EDIT = 0x2855        # 10325: 'Symbol:' inner Edit
CTRL_VOLUME_EDIT = 0x285D     # 10333: 'Volume:' Edit
CTRL_LIMIT_PRICE_EDIT = 0x28B8  # 10424: 'Price:' Edit in Limit Order mode
CTRL_SL_EDIT = 0x285E         # 10334: 'Stop Loss:' Edit
CTRL_TP_EDIT = 0x2860         # 10336: 'Take Profit:' Edit
CTRL_FILL_TABS = 0x285C       # 10332: 'Fill policy:' SysTabControl32
CTRL_COMMENT_EDIT = 0x03E9    # 1001:  'Comment:' inner Edit
CTRL_SELL_BTN = 0x28A9        # 10409: 'Sell by Market' Button
CTRL_BUY_BTN = 0x28A8         # 10408: 'Buy by Market' Button
CTRL_OK_BTN = 0x28AB          # 10411: 'OK' Button after Market order completes
CTRL_LIMIT_SELL_BTN = 0x2B7E  # 11134: 'Sell' Limit Button
CTRL_LIMIT_BUY_BTN = 0x2B7F   # 11135: 'Buy' Limit Button
CTRL_LIMIT_OK_BTN = 0x289A    # 10394: 'OK' Button after Limit order completes
CTRL_TRADE_LISTVIEW = 0x2858  # 10328: Toolbox 'Trade' SysListView32
CTRL_MODIFY_MODE_BTN = 0x2B70 # 11120: 'Modify Position' mode button
CTRL_MODIFY_SUBMIT_BTN = 0x286F  # 10351: 'Modify #<ticket> ...' submit button
CTRL_CLOSE_POS_BTN = 0x28AA   # 10410: 'Close #<ticket> ... by Market' button

_GUI_EXEC_LOCK = threading.RLock()


class GuiDriver(Protocol):
    def get_foreground_window(self) -> int: ...
    def find_mt5_window(self, expected_login: int | None = None) -> tuple[int, int]: ...
    def bring_to_front(self, hwnd: int) -> bool: ...
    def find_order_dialog(self, pid: int) -> int: ...
    def get_window_text(self, hwnd: int) -> str: ...
    def is_window(self, hwnd: int) -> bool: ...
    def is_visible(self, hwnd: int) -> bool: ...
    def is_enabled(self, hwnd: int) -> bool: ...
    def find_child(self, parent_hwnd: int, ctrl_id: int) -> int: ...
    def get_ctrl_id(self, hwnd: int) -> int: ...
    def get_focus(self, dlg_hwnd: int) -> int: ...
    def wm_get_text(self, hwnd: int) -> str: ...
    def click_center(self, hwnd: int) -> None: ...
    def press_key(self, key: str) -> None: ...
    def hotkey(self, *keys: str) -> None: ...
    def write_text(self, text: str) -> None: ...
    def sleep(self, sec: float) -> None: ...


class Win32GuiDriver:
    """Real Windows Win32 + pyautogui driver for desktop MT5."""

    def __init__(self) -> None:
        import pyautogui  # type: ignore
        import win32api  # type: ignore
        import win32con  # type: ignore
        import win32gui  # type: ignore
        import win32process  # type: ignore

        pyautogui.FAILSAFE = False
        self._pag = pyautogui
        self._wapi = win32api
        self._wcon = win32con
        self._wgui = win32gui
        self._wproc = win32process

    def get_foreground_window(self) -> int:
        return int(self._wgui.GetForegroundWindow() or 0)

    def find_mt5_window(self, expected_login: int | None = None) -> tuple[int, int]:
        matches: list[tuple[int, int, str]] = []

        def cb(hwnd: int, _extra: Any) -> None:
            if not self._wgui.IsWindowVisible(hwnd):
                return
            if self._wgui.GetClassName(hwnd) != MT5_WINDOW_CLASS:
                return
            title = self._wgui.GetWindowText(hwnd) or ""
            _, pid = self._wproc.GetWindowThreadProcessId(hwnd)
            matches.append((hwnd, pid, title))

        self._wgui.EnumWindows(cb, None)
        if not matches:
            return (0, 0)
        if expected_login is not None:
            account = re.compile(rf"^\s*{int(expected_login)}\s*(?:[-–—:]|$)")
            matches = [match for match in matches if account.match(match[2])]
        return (matches[0][0], matches[0][1]) if len(matches) == 1 else (0, 0)

    def bring_to_front(self, hwnd: int) -> bool:
        if not hwnd or not self._wgui.IsWindow(hwnd):
            return False
        if self._wgui.IsIconic(hwnd):
            self._wgui.ShowWindow(hwnd, self._wcon.SW_RESTORE)
        fg = self._wgui.GetForegroundWindow()
        fg_tid = self._wproc.GetWindowThreadProcessId(fg)[0] if fg else 0
        tgt_tid = self._wproc.GetWindowThreadProcessId(hwnd)[0]
        cur_tid = self._wapi.GetCurrentThreadId()
        attached: list[int] = []
        for tid in {fg_tid, tgt_tid}:
            if tid and tid != cur_tid:
                if ctypes.windll.user32.AttachThreadInput(cur_tid, tid, True):
                    attached.append(tid)
        try:
            self._wgui.SetForegroundWindow(hwnd)
            self._wgui.BringWindowToTop(hwnd)
        finally:
            for tid in attached:
                ctypes.windll.user32.AttachThreadInput(cur_tid, tid, False)
        return self._wgui.GetForegroundWindow() == hwnd

    def find_order_dialog(self, pid: int) -> int:
        found: list[int] = []

        def cb(hwnd: int, _extra: Any) -> None:
            if not self._wgui.IsWindowVisible(hwnd):
                return
            if self._wgui.GetClassName(hwnd) != ORDER_DIALOG_CLASS:
                return
            _, wpid = self._wproc.GetWindowThreadProcessId(hwnd)
            if pid and wpid != pid:
                return
            if (self._wgui.GetWindowText(hwnd) or "").startswith("Order"):
                found.append(hwnd)

        self._wgui.EnumWindows(cb, None)
        return found[0] if found else 0

    def get_window_text(self, hwnd: int) -> str:
        return self._wgui.GetWindowText(hwnd) or ""

    def is_window(self, hwnd: int) -> bool:
        return bool(hwnd and self._wgui.IsWindow(hwnd))

    def is_visible(self, hwnd: int) -> bool:
        return bool(hwnd and self._wgui.IsWindowVisible(hwnd))

    def is_enabled(self, hwnd: int) -> bool:
        return bool(hwnd and self._wgui.IsWindowEnabled(hwnd))

    def find_child(self, parent_hwnd: int, ctrl_id: int) -> int:
        found: list[int] = []

        def cb(hwnd: int, _extra: Any) -> None:
            if self._wgui.GetDlgCtrlID(hwnd) == ctrl_id:
                found.append(hwnd)

        self._wgui.EnumChildWindows(parent_hwnd, cb, None)
        for hwnd in found:
            if self._wgui.IsWindowVisible(hwnd):
                return hwnd
        return found[0] if found else 0

    def get_ctrl_id(self, hwnd: int) -> int:
        return int(self._wgui.GetDlgCtrlID(hwnd)) if hwnd else 0

    def get_focus(self, dlg_hwnd: int) -> int:
        if not dlg_hwnd or not self._wgui.IsWindow(dlg_hwnd):
            return 0
        tid = self._wproc.GetWindowThreadProcessId(dlg_hwnd)[0]
        cur_tid = self._wapi.GetCurrentThreadId()
        attached = bool(tid != cur_tid and ctypes.windll.user32.AttachThreadInput(cur_tid, tid, True))
        try:
            return int(self._wgui.GetFocus() or 0)
        finally:
            if attached:
                ctypes.windll.user32.AttachThreadInput(cur_tid, tid, False)

    def wm_get_text(self, hwnd: int) -> str:
        if not hwnd:
            return ""
        n = int(ctypes.windll.user32.SendMessageW(hwnd, self._wcon.WM_GETTEXTLENGTH, 0, 0))
        buf = ctypes.create_unicode_buffer(max(1, n) + 2)
        ctypes.windll.user32.SendMessageW(hwnd, self._wcon.WM_GETTEXT, n + 1, buf)
        return str(buf.value or "")

    def wm_set_edit_text(self, hwnd: int, text: str) -> bool:
        """Atomically replace a Win32 Edit control's text via EM_SETSEL(0,-1)+EM_REPLACESEL and notify parent EN_CHANGE."""
        if not hwnd:
            return False
        u32 = ctypes.windll.user32
        s_val = str(text)
        u32.SendMessageW(hwnd, 0x00B1, 0, -1)  # EM_SETSEL
        u32.SendMessageW(hwnd, 0x00C2, 1, ctypes.c_wchar_p(s_val))  # EM_REPLACESEL
        parent = u32.GetParent(hwnd)
        if parent:
            cid = u32.GetDlgCtrlID(hwnd) & 0xFFFF
            u32.SendMessageW(parent, 0x0111, (0x0400 << 16) | cid, hwnd)  # WM_COMMAND EN_UPDATE
            u32.SendMessageW(parent, 0x0111, (0x0300 << 16) | cid, hwnd)  # WM_COMMAND EN_CHANGE
        return True

    def click_center(self, hwnd: int) -> None:
        l, t, r, b = self._wgui.GetWindowRect(hwnd)
        self._pag.click((l + r) // 2, (t + b) // 2)

    def press_key(self, key: str) -> None:
        self._pag.press(key)

    def hotkey(self, *keys: str) -> None:
        self._pag.hotkey(*keys)

    def write_text(self, text: str) -> None:
        self._pag.write(text, interval=0.015)

    def sleep(self, sec: float) -> None:
        time.sleep(sec)


def _norm_num_str(val: float, decimals: int) -> str:
    if val <= 0.0:
        return f"{0.0:.{max(1, decimals)}f}"
    return f"{float(val):.{max(0, decimals)}f}"


def _title_symbol_token(title: str) -> str:
    if ":" not in title:
        return ""
    after = title.split(":", 1)[1].strip()
    return after.split(" - ", 1)[0].strip().upper()


def _edit_symbol_token(text: str) -> str:
    return text.split(",", 1)[0].strip().upper()


def _parse_float(text: str) -> float | None:
    try:
        return float(str(text or "").replace(" ", "").replace(",", "").strip())
    except ValueError:
        return None


def _nums_close(actual_text: str, expected_val: float, tol: float = 1e-3) -> bool:
    parsed = _parse_float(actual_text)
    if parsed is None:
        return False
    return abs(parsed - float(expected_val)) <= max(tol, abs(float(expected_val)) * 1e-5)


def _prices_match(actual_text: str, expected_val: float, digits: int) -> bool:
    """Broker prices must read back to the exact point: a stop that is 10 points off is a different risk."""
    parsed = _parse_float(actual_text)
    return parsed is not None and abs(parsed - float(expected_val)) <= 0.51 * 10 ** (-max(0, int(digits)))


def _clear_and_type(drv: GuiDriver, value_str: str, hwnd: int = 0) -> None:
    if hwnd and hasattr(drv, "wm_set_edit_text"):
        try:
            if drv.wm_set_edit_text(hwnd, value_str):
                drv.sleep(0.06)
                if drv.wm_get_text(hwnd).strip() == str(value_str).strip():
                    return
        except Exception:
            pass
    drv.hotkey("ctrl", "a")
    drv.press_key("backspace")
    drv.write_text(value_str)
    drv.sleep(0.06)


def _close_order_dialog(drv: GuiDriver, pid: int, dlg_hwnd: int) -> None:
    if dlg_hwnd and drv.is_window(dlg_hwnd) and drv.bring_to_front(dlg_hwnd):
        drv.press_key("esc")
        drv.sleep(0.15)
    leftover = drv.find_order_dialog(pid)
    if leftover and drv.bring_to_front(leftover):
        drv.press_key("esc")
        drv.sleep(0.15)


def _switch_back_after_order(drv: GuiDriver, mt5_hwnd: int, prev_fg: int) -> None:
    if prev_fg and prev_fg == mt5_hwnd:
        return
    drv.hotkey("alt", "tab")
    drv.sleep(0.08)
    if prev_fg and drv.is_window(prev_fg) and drv.get_foreground_window() != prev_fg:
        drv.bring_to_front(prev_fg)


def _open_order_dialog(drv: GuiDriver, mt5_hwnd: int, pid: int) -> int:
    """Bring MT5 to front and open F9 New Order dialog with a second-attempt retry."""
    for attempt in range(2):
        stale = drv.find_order_dialog(pid)
        if stale:
            _close_order_dialog(drv, pid, stale)
        if not drv.bring_to_front(mt5_hwnd):
            drv.sleep(0.10)
            continue
        drv.sleep(0.14 if attempt == 0 else 0.22)
        if drv.get_foreground_window() != mt5_hwnd:
            continue
        if drv.find_order_dialog(pid):
            continue
        drv.press_key("f9")
        deadline_open = time.monotonic() + (2.0 if attempt == 0 else 1.8)
        while time.monotonic() < deadline_open:
            dlg = drv.find_order_dialog(pid)
            if dlg and drv.bring_to_front(dlg):
                return dlg
            drv.sleep(0.08)
    return 0


def _select_symbol_in_dialog(drv: GuiDriver, pid: int, dlg: int, sym_edit: int, sym_u: str) -> str | None:
    """Focus Symbol field, choose `sym_u`, and verify dialog title/edit match."""
    drv.click_center(sym_edit)
    drv.sleep(0.08)
    _clear_and_type(drv, sym_u)
    drv.sleep(0.16)
    drv.press_key("down")
    drv.sleep(0.12)
    drv.press_key("enter")
    drv.sleep(0.25)

    if not drv.is_window(dlg):
        return "GUI_DIALOG_CLOSED_AT_SYMBOL"

    for _attempt in range(5):
        cur_title_sym = _title_symbol_token(drv.get_window_text(dlg))
        cur_edit_sym = _edit_symbol_token(drv.wm_get_text(sym_edit))
        if cur_title_sym == sym_u and cur_edit_sym == sym_u:
            return None
        drv.click_center(sym_edit)
        drv.sleep(0.06)
        drv.press_key("down")
        drv.sleep(0.10)
        drv.press_key("enter")
        drv.sleep(0.20)
    got_sym = _title_symbol_token(drv.get_window_text(dlg)) or _edit_symbol_token(drv.wm_get_text(sym_edit))
    _close_order_dialog(drv, pid, dlg)
    return f"GUI_SYMBOL_MISMATCH:{got_sym}!={sym_u}"


def _resolve_px_digits(digits: int | None, mt5_mod: Any, symbol: str) -> int:
    if digits is None and mt5_mod is not None and hasattr(mt5_mod, "symbol_info"):
        try:
            sinfo = mt5_mod.symbol_info(symbol)
            if sinfo is not None and getattr(sinfo, "digits", None) is not None:
                digits = int(sinfo.digits)
        except Exception:
            digits = None
    return int(digits if digits is not None else 2)


def _submit_context_matches(
    drv: GuiDriver, dlg: int, symbol_edit: int, symbol: str,
    mt5_mod: Any, expected_login: int | None,
) -> bool:
    if expected_login is not None and hasattr(mt5_mod, "account_info"):
        account = mt5_mod.account_info()
        if account is None or int(getattr(account, "login", 0)) != expected_login:
            return False
    return (
        drv.is_window(dlg)
        and drv.get_foreground_window() == dlg
        and _title_symbol_token(drv.get_window_text(dlg)) == symbol
        and _edit_symbol_token(drv.wm_get_text(symbol_edit)) == symbol
    )


def place_market_order_via_gui(
    *,
    symbol: str,
    side: str,
    lots: float,
    sl: float = 0.0,
    tp: float = 0.0,
    comment: str = "",
    digits: int | None = None,
    vol_decimals: int = 2,
    expected_login: int | None = None,
    mt5_mod: Any = None,
    pre_pos_tks: set[int] | None = None,
    dry_run: bool = False,
    switch_back: bool = True,
    timeout_sec: float = 6.0,
    driver: GuiDriver | None = None,
) -> SimpleNamespace:
    """Place a Market Execution order via MT5's F9 New Order dialog.

    Sequence:
    1. Bring MT5 window to foreground and press F9 to open New Order dialog.
    2. Focus Symbol field, search `symbol` + Down + Enter; verify title matches.
    3. Tab 1 -> Volume (`lots`); Tab 1 -> Stop Loss (`sl`); Tab 1 -> Take Profit (`tp`).
    4. From TP, Tab 3x -> Sell by Market (or Tab 4x -> Buy by Market), optionally
       populating Comment on Tab #2. Verify focused button & field readbacks before firing.
    5. Unless `dry_run=True`, trigger the button with Space, confirm the new position
       in `mt5_mod.positions_get()` (if provided), and dismiss the Order dialog.
    """
    side_n = str(side or "").strip().lower()
    if side_n not in ("long", "short", "buy", "sell"):
        return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment=f"GUI_BAD_SIDE:{side}", method="GUI_F9")
    is_sell = side_n in ("short", "sell")
    sym_u = str(symbol or "").strip().upper()
    if not sym_u or float(lots) <= 0.0:
        return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment="GUI_BAD_INPUT", method="GUI_F9")

    px_digits = _resolve_px_digits(digits, mt5_mod, symbol)
    vol_str = _norm_num_str(float(lots), max(0, int(vol_decimals)))
    sl_str = _norm_num_str(float(sl), px_digits)
    tp_str = _norm_num_str(float(tp), px_digits)

    drv: GuiDriver = driver if driver is not None else Win32GuiDriver()

    with _GUI_EXEC_LOCK:
        mt5_hwnd, pid = drv.find_mt5_window(expected_login=expected_login)
        if not mt5_hwnd:
            return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment="GUI_MT5_WINDOW_NOT_FOUND", method="GUI_F9")

        prev_fg = drv.get_foreground_window()
        switched_to_mt5 = False
        try:
            # Clean up any stale open Order dialog before launching a fresh F9 modal.
            stale_dlg = drv.find_order_dialog(pid)
            if stale_dlg:
                _close_order_dialog(drv, pid, stale_dlg)

            switched_to_mt5 = True
            dlg = _open_order_dialog(drv, mt5_hwnd, pid)
            if not dlg:
                return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment="GUI_F9_DIALOG_TIMEOUT", method="GUI_F9")

            # Ensure Market Execution mode is active so Sell/Buy by Market buttons are visible.
            sell_btn = drv.find_child(dlg, CTRL_SELL_BTN)
            buy_btn = drv.find_child(dlg, CTRL_BUY_BTN)
            if not (drv.is_visible(sell_btn) and drv.is_visible(buy_btn)):
                mkt_btn = drv.find_child(dlg, CTRL_MARKET_EXEC)
                if mkt_btn:
                    drv.click_center(mkt_btn)
                    drv.sleep(0.15)
                    sell_btn = drv.find_child(dlg, CTRL_SELL_BTN)
                    buy_btn = drv.find_child(dlg, CTRL_BUY_BTN)

            sym_edit = drv.find_child(dlg, CTRL_SYM_EDIT)
            vol_edit = drv.find_child(dlg, CTRL_VOLUME_EDIT)
            sl_edit = drv.find_child(dlg, CTRL_SL_EDIT)
            tp_edit = drv.find_child(dlg, CTRL_TP_EDIT)
            if not all((sym_edit, vol_edit, sl_edit, tp_edit, sell_btn, buy_btn)):
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment="GUI_MISSING_CONTROLS", method="GUI_F9")

            sym_err = _select_symbol_in_dialog(drv, pid, dlg, sym_edit, sym_u)
            if sym_err:
                return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment=sym_err, method="GUI_F9")

            # Step 2: Single Tab -> Volume (Lot) field.
            drv.press_key("tab")
            drv.sleep(0.06)
            if drv.get_ctrl_id(drv.get_focus(dlg)) != CTRL_VOLUME_EDIT:
                drv.click_center(vol_edit)
                drv.sleep(0.06)
            _clear_and_type(drv, vol_str, vol_edit)

            # Step 3: One more Tab -> Stop Loss field.
            drv.press_key("tab")
            drv.sleep(0.06)
            if drv.get_ctrl_id(drv.get_focus(dlg)) != CTRL_SL_EDIT:
                drv.click_center(sl_edit)
                drv.sleep(0.06)
            _clear_and_type(drv, sl_str, sl_edit)

            # Step 4: One more Tab -> Take Profit field.
            drv.press_key("tab")
            drv.sleep(0.06)
            if drv.get_ctrl_id(drv.get_focus(dlg)) != CTRL_TP_EDIT:
                drv.click_center(tp_edit)
                drv.sleep(0.06)
            _clear_and_type(drv, tp_str, tp_edit)

            # Step 5: Verify field readbacks BEFORE tabbing to Sell/Buy.
            rb_vol = drv.wm_get_text(vol_edit)
            rb_sl = drv.wm_get_text(sl_edit)
            rb_tp = drv.wm_get_text(tp_edit)
            if (
                not _nums_close(rb_vol, float(vol_str), tol=1e-4)
                or not _prices_match(rb_sl, float(sl_str), px_digits)
                or not _prices_match(rb_tp, float(tp_str), px_digits)
            ):
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(
                    retcode=-1, order=0, deal=0, price=0.0,
                    comment=f"GUI_READBACK_MISMATCH:vol={rb_vol!r},sl={rb_sl!r},tp={rb_tp!r}",
                    method="GUI_F9",
                )

            # Step 6: From TP, 3 Tabs for Sell (0x28A9) and 4 Tabs for Buy (0x28A8).
            # Tab #1 -> Fill policy, Tab #2 -> Comment (optional text), Tab #3 -> Sell, Tab #4 -> Buy.
            tabs_needed = 3 if is_sell else 4
            target_ctrl = CTRL_SELL_BTN if is_sell else CTRL_BUY_BTN
            target_hwnd = sell_btn if is_sell else buy_btn
            comment_txt = str(comment or "").strip()

            for tab_idx in range(1, tabs_needed + 1):
                drv.press_key("tab")
                drv.sleep(0.06)
                if tab_idx == 2 and comment_txt and drv.get_ctrl_id(drv.get_focus(dlg)) == CTRL_COMMENT_EDIT:
                    _clear_and_type(drv, comment_txt)

            if comment_txt:
                # The comment carries the idempotency token used to confirm and reconcile the fill:
                # submitting without it would create a position the engine cannot recognize.
                comment_edit = drv.find_child(dlg, CTRL_COMMENT_EDIT)
                rb_comment = str(drv.wm_get_text(comment_edit) or "").strip() if comment_edit else ""
                if rb_comment != comment_txt:
                    _close_order_dialog(drv, pid, dlg)
                    return SimpleNamespace(
                        retcode=-1, order=0, deal=0, price=0.0,
                        comment=f"GUI_COMMENT_READBACK_MISMATCH:{rb_comment!r}", method="GUI_F9",
                    )

            focused_hwnd = drv.get_focus(dlg)
            if drv.get_ctrl_id(focused_hwnd) != target_ctrl:
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(
                    retcode=-1, order=0, deal=0, price=0.0,
                    comment=f"GUI_FOCUS_MISMATCH:expected_{hex(target_ctrl)}_got_{hex(drv.get_ctrl_id(focused_hwnd))}",
                    method="GUI_F9",
                )
            check_hwnd = focused_hwnd if focused_hwnd else target_hwnd
            if not (drv.is_visible(check_hwnd) and drv.is_enabled(check_hwnd)):
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment="GUI_ACTION_BUTTON_DISABLED", method="GUI_F9")

            verification = {
                "symbol": sym_u,
                "side": "sell" if is_sell else "buy",
                "volume": rb_vol,
                "sl": rb_sl,
                "tp": rb_tp,
                "target_ctrl": hex(target_ctrl),
            }

            if dry_run:
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(
                    retcode=10009,
                    order=0,
                    deal=0,
                    position=0,
                    price=0.0,
                    volume=float(vol_str),
                    comment="GUI_F9_DRY_OK",
                    method="GUI_F9_DRY",
                    verification=verification,
                )

            positions = mt5_mod.positions_get() if hasattr(mt5_mod, "positions_get") else None
            if positions is None or not _submit_context_matches(drv, dlg, sym_edit, sym_u, mt5_mod, expected_login) or drv.get_focus(dlg) != check_hwnd:
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, order=0, deal=0, comment="GUI_SUBMIT_CONTEXT_CHANGED", method="GUI_F9")
            pre_tks = set(pre_pos_tks or ()) | {int(p.ticket) for p in positions}

            # Activate focused Sell/Buy by Market button cleanly via Space.
            submit_ts_ms = int(time.time() * 1000)
            drv.press_key("space")

            want_type = 1 if is_sell else 0
            pos_tk = 0
            fill_px = 0.0
            ack_ts_ms = 0
            deadline = time.monotonic() + max(1.0, float(timeout_sec))
            while time.monotonic() < deadline:
                if mt5_mod is not None and hasattr(mt5_mod, "positions_get"):
                    try:
                        for p in (mt5_mod.positions_get(symbol=symbol) or mt5_mod.positions_get() or []):
                            p_tk = int(getattr(p, "ticket", 0) or 0)
                            if p_tk > 0 and p_tk not in pre_tks:
                                if str(getattr(p, "symbol", "")).upper() == sym_u and int(getattr(p, "type", -1)) == want_type and (not comment or getattr(p, "comment", "") == comment):
                                    pos_tk = p_tk
                                    fill_px = float(getattr(p, "price_open", 0.0) or 0.0)
                                    ack_ts_ms = int(time.time() * 1000)
                                    break
                    except Exception:
                        pass
                ok_btn = drv.find_child(dlg, CTRL_OK_BTN) if drv.is_window(dlg) else 0
                ok_ready = bool(ok_btn and drv.is_visible(ok_btn) and drv.is_enabled(ok_btn))
                if pos_tk > 0 or not drv.is_window(dlg) or ok_ready:
                    if ok_ready:
                        drv.click_center(ok_btn)
                        drv.sleep(0.12)
                    elif drv.is_window(dlg):
                        drv.press_key("esc")
                        drv.sleep(0.12)
                    if pos_tk > 0:
                        break
                drv.sleep(0.12)

            if drv.is_window(dlg):
                _close_order_dialog(drv, pid, dlg)

            if mt5_mod is not None and pos_tk <= 0:
                # Final quick re-check after dialog closes
                try:
                    for p in (mt5_mod.positions_get(symbol=symbol) or mt5_mod.positions_get() or []):
                        p_tk = int(getattr(p, "ticket", 0) or 0)
                        if p_tk > 0 and p_tk not in pre_tks and str(getattr(p, "symbol", "")).upper() == sym_u and int(getattr(p, "type", -1)) == want_type and (not comment or getattr(p, "comment", "") == comment):
                            pos_tk = p_tk
                            fill_px = float(getattr(p, "price_open", 0.0) or 0.0)
                            ack_ts_ms = int(time.time() * 1000)
                            break
                except Exception:
                    pass

            if pos_tk <= 0:
                return SimpleNamespace(
                    retcode=-1, order=0, deal=0, position=0, price=0.0,
                    comment="GUI_F9_NO_POSITION_CONFIRMED",
                    submission_uncertain=True,
                    method="GUI_F9",
                    submit_ts_ms=submit_ts_ms,
                    ack_ts_ms=int(time.time() * 1000),
                    verification=verification,
                )

            return SimpleNamespace(
                retcode=10009,
                order=pos_tk,
                deal=pos_tk,
                position=pos_tk,
                price=fill_px,
                volume=float(vol_str),
                comment="GUI_F9",
                method="GUI_F9",
                submit_ts_ms=submit_ts_ms,
                ack_ts_ms=ack_ts_ms or int(time.time() * 1000),
                verification=verification,
            )
        finally:
            if switch_back and switched_to_mt5:
                _switch_back_after_order(drv, mt5_hwnd, prev_fg)


def place_limit_order_via_gui(
    *,
    symbol: str,
    side: str,
    limit_price: float,
    lots: float,
    sl: float = 0.0,
    tp: float = 0.0,
    comment: str = "",
    digits: int | None = None,
    vol_decimals: int = 2,
    expected_login: int | None = None,
    mt5_mod: Any = None,
    pre_ord_tks: set[int] | None = None,
    pre_pos_tks: set[int] | None = None,
    dry_run: bool = False,
    switch_back: bool = True,
    timeout_sec: float = 6.0,
    driver: GuiDriver | None = None,
) -> SimpleNamespace:
    """Place a Buy Limit or Sell Limit pending order via MT5's F9 Limit Order tab."""
    side_n = str(side or "").strip().lower()
    if side_n not in ("long", "short", "buy", "sell"):
        return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment=f"GUI_BAD_SIDE:{side}", method="GUI_F9_LIMIT")
    is_sell = side_n in ("short", "sell")
    sym_u = str(symbol or "").strip().upper()
    if not sym_u or float(lots) <= 0.0 or float(limit_price) <= 0.0:
        return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment="GUI_BAD_INPUT", method="GUI_F9_LIMIT")

    px_digits = _resolve_px_digits(digits, mt5_mod, symbol)
    vol_str = _norm_num_str(float(lots), max(0, int(vol_decimals)))
    px_str = _norm_num_str(float(limit_price), px_digits)
    sl_str = _norm_num_str(float(sl), px_digits)
    tp_str = _norm_num_str(float(tp), px_digits)

    drv: GuiDriver = driver if driver is not None else Win32GuiDriver()

    with _GUI_EXEC_LOCK:
        mt5_hwnd, pid = drv.find_mt5_window(expected_login=expected_login)
        if not mt5_hwnd:
            return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment="GUI_MT5_WINDOW_NOT_FOUND", method="GUI_F9_LIMIT")

        prev_fg = drv.get_foreground_window()
        switched_to_mt5 = False
        try:
            stale_dlg = drv.find_order_dialog(pid)
            if stale_dlg:
                _close_order_dialog(drv, pid, stale_dlg)

            switched_to_mt5 = True
            dlg = _open_order_dialog(drv, mt5_hwnd, pid)
            if not dlg:
                return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment="GUI_F9_DIALOG_TIMEOUT", method="GUI_F9_LIMIT")

            sym_edit = drv.find_child(dlg, CTRL_SYM_EDIT)
            if not sym_edit:
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment="GUI_MISSING_CONTROLS", method="GUI_F9_LIMIT")

            sym_err = _select_symbol_in_dialog(drv, pid, dlg, sym_edit, sym_u)
            if sym_err:
                return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment=sym_err, method="GUI_F9_LIMIT")

            lim_tab = drv.find_child(dlg, CTRL_LIMIT_EXEC)
            if not lim_tab:
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment="GUI_LIMIT_TAB_MISSING", method="GUI_F9_LIMIT")
            drv.click_center(lim_tab)
            drv.sleep(0.20)

            vol_edit = drv.find_child(dlg, CTRL_VOLUME_EDIT)
            price_edit = drv.find_child(dlg, CTRL_LIMIT_PRICE_EDIT)
            sl_edit = drv.find_child(dlg, CTRL_SL_EDIT)
            tp_edit = drv.find_child(dlg, CTRL_TP_EDIT)
            comment_edit = drv.find_child(dlg, CTRL_COMMENT_EDIT)
            sell_btn = drv.find_child(dlg, CTRL_LIMIT_SELL_BTN)
            buy_btn = drv.find_child(dlg, CTRL_LIMIT_BUY_BTN)
            if not all((vol_edit, price_edit, sl_edit, tp_edit, sell_btn, buy_btn)):
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, order=0, deal=0, price=0.0, comment="GUI_LIMIT_MISSING_CONTROLS", method="GUI_F9_LIMIT")

            for edit_hwnd, val_str in (
                (vol_edit, vol_str),
                (price_edit, px_str),
                (sl_edit, sl_str),
                (tp_edit, tp_str),
            ):
                drv.click_center(edit_hwnd)
                drv.sleep(0.06)
                _clear_and_type(drv, val_str)

            comment_txt = str(comment or "").strip()
            if comment_txt and comment_edit and drv.is_visible(comment_edit) and drv.is_enabled(comment_edit):
                drv.click_center(comment_edit)
                drv.sleep(0.06)
                _clear_and_type(drv, comment_txt)

            rb_vol = drv.wm_get_text(vol_edit)
            rb_px = drv.wm_get_text(price_edit)
            rb_sl = drv.wm_get_text(sl_edit)
            rb_tp = drv.wm_get_text(tp_edit)
            if (
                not _nums_close(rb_vol, float(vol_str), tol=1e-4)
                or not _prices_match(rb_px, float(px_str), px_digits)
                or not _prices_match(rb_sl, float(sl_str), px_digits)
                or not _prices_match(rb_tp, float(tp_str), px_digits)
            ):
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(
                    retcode=-1, order=0, deal=0, price=0.0,
                    comment=f"GUI_LIMIT_READBACK_MISMATCH:vol={rb_vol!r},px={rb_px!r},sl={rb_sl!r},tp={rb_tp!r}",
                    method="GUI_F9_LIMIT",
                )

            target_btn = sell_btn if is_sell else buy_btn
            target_ctrl = CTRL_LIMIT_SELL_BTN if is_sell else CTRL_LIMIT_BUY_BTN
            verification = {
                "symbol": sym_u,
                "side": "sell_limit" if is_sell else "buy_limit",
                "volume": rb_vol,
                "price": rb_px,
                "sl": rb_sl,
                "tp": rb_tp,
                "target_ctrl": hex(target_ctrl),
            }

            if dry_run:
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(
                    retcode=10008, order=0, deal=0, position=0, price=float(px_str),
                    volume=float(vol_str), comment="GUI_F9_LIMIT_DRY_OK",
                    method="GUI_F9_LIMIT_DRY", verification=verification,
                )

            if not (drv.is_visible(target_btn) and drv.is_enabled(target_btn)):
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(
                    retcode=-1, order=0, deal=0, price=0.0,
                    comment="GUI_LIMIT_BUTTON_DISABLED",
                    method="GUI_F9_LIMIT",
                    verification=verification,
                )

            orders = mt5_mod.orders_get() if hasattr(mt5_mod, "orders_get") else None
            positions = mt5_mod.positions_get() if hasattr(mt5_mod, "positions_get") else None
            if orders is None or positions is None or not _submit_context_matches(drv, dlg, sym_edit, sym_u, mt5_mod, expected_login):
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, order=0, deal=0, comment="GUI_SUBMIT_CONTEXT_CHANGED", method="GUI_F9_LIMIT")
            pre_ords = set(pre_ord_tks or ()) | {int(o.ticket) for o in orders}
            pre_pos = set(pre_pos_tks or ()) | {int(p.ticket) for p in positions}

            drv.click_center(target_btn)

            want_ord_type = 3 if is_sell else 2  # ORDER_TYPE_SELL_LIMIT / ORDER_TYPE_BUY_LIMIT
            want_pos_type = 1 if is_sell else 0
            ord_tk = 0
            pos_tk = 0
            confirmed_px = float(px_str)
            deadline = time.monotonic() + max(1.0, float(timeout_sec))
            while time.monotonic() < deadline:
                if mt5_mod is not None and hasattr(mt5_mod, "orders_get"):
                    try:
                        for o in (mt5_mod.orders_get(symbol=symbol) or mt5_mod.orders_get() or []):
                            o_tk = int(getattr(o, "ticket", 0) or 0)
                            if o_tk > 0 and o_tk not in pre_ords and str(getattr(o, "symbol", "")).upper() == sym_u and int(getattr(o, "type", -1)) == want_ord_type and (not comment or getattr(o, "comment", "") == comment):
                                ord_tk = o_tk
                                confirmed_px = float(getattr(o, "price_open", 0.0) or confirmed_px)
                                break
                    except Exception:
                        pass
                if ord_tk <= 0 and mt5_mod is not None and hasattr(mt5_mod, "positions_get"):
                    try:
                        for p in (mt5_mod.positions_get(symbol=symbol) or mt5_mod.positions_get() or []):
                            p_tk = int(getattr(p, "ticket", 0) or 0)
                            if p_tk > 0 and p_tk not in pre_pos and str(getattr(p, "symbol", "")).upper() == sym_u and int(getattr(p, "type", -1)) == want_pos_type and (not comment or getattr(p, "comment", "") == comment):
                                pos_tk = p_tk
                                confirmed_px = float(getattr(p, "price_open", 0.0) or confirmed_px)
                                break
                    except Exception:
                        pass
                ok_btn = drv.find_child(dlg, CTRL_LIMIT_OK_BTN) if drv.is_window(dlg) else 0
                ok_ready = bool(ok_btn and drv.is_visible(ok_btn) and drv.is_enabled(ok_btn))
                if ord_tk > 0 or pos_tk > 0 or not drv.is_window(dlg) or ok_ready:
                    if ok_ready:
                        drv.click_center(ok_btn)
                        drv.sleep(0.12)
                    elif drv.is_window(dlg):
                        drv.press_key("esc")
                        drv.sleep(0.12)
                    if ord_tk > 0 or pos_tk > 0:
                        break
                drv.sleep(0.12)

            if drv.is_window(dlg):
                _close_order_dialog(drv, pid, dlg)

            if ord_tk <= 0 and pos_tk <= 0:
                return SimpleNamespace(
                    retcode=-1, order=0, deal=0, position=0, price=0.0,
                    comment="GUI_F9_LIMIT_NO_ORDER_CONFIRMED",
                    submission_uncertain=True,
                    method="GUI_F9_LIMIT",
                    verification=verification,
                )

            if pos_tk > 0 and ord_tk <= 0:
                return SimpleNamespace(
                    retcode=10009, order=pos_tk, deal=pos_tk, position=pos_tk,
                    price=confirmed_px, volume=float(vol_str),
                    comment="GUI_F9_LIMIT_FILLED", method="GUI_F9_LIMIT",
                    verification=verification,
                )

            return SimpleNamespace(
                retcode=10008, order=ord_tk, deal=0, position=0,
                price=confirmed_px, volume=float(vol_str),
                comment="GUI_F9_LIMIT", method="GUI_F9_LIMIT",
                verification=verification,
            )
        finally:
            if switch_back and switched_to_mt5:
                _switch_back_after_order(drv, mt5_hwnd, prev_fg)


def _find_trade_listview(wgui: Any, mt5_hwnd: int) -> int:
    found: list[int] = []

    def cb(ch: int, _extra: Any) -> None:
        if wgui.IsWindowVisible(ch) and wgui.GetClassName(ch) == "SysListView32" and wgui.GetDlgCtrlID(ch) == CTRL_TRADE_LISTVIEW:
            found.append(ch)

    wgui.EnumChildWindows(mt5_hwnd, cb, None)
    return found[0] if found else 0


def _open_position_dialog_by_ticket(drv: GuiDriver, mt5_hwnd: int, pid: int, ticket: int, max_rows: int = 30) -> tuple[int, str]:
    """Double-click Trade-tab rows until the opened '#32770' dialog title exactly matches `Position: #<ticket>`."""
    import ctypes as _ct
    from ctypes import wintypes as _wt
    import win32gui as _wgui  # type: ignore
    import win32process as _wproc  # type: ignore
    import pyautogui as _pag  # type: ignore

    lv = _find_trade_listview(drv._wgui if hasattr(drv, "_wgui") else _wgui, mt5_hwnd)
    if not lv:
        return 0, "GUI_TRADE_LISTVIEW_NOT_FOUND"

    class _RECT(_ct.Structure):
        _fields_ = [("left", _ct.c_long), ("top", _ct.c_long), ("right", _ct.c_long), ("bottom", _ct.c_long)]

    k32 = _ct.windll.kernel32
    u32 = _ct.windll.user32
    k32.OpenProcess.restype = _wt.HANDLE
    k32.OpenProcess.argtypes = [_wt.DWORD, _wt.BOOL, _wt.DWORD]
    k32.VirtualAllocEx.restype = _ct.c_void_p
    k32.VirtualAllocEx.argtypes = [_wt.HANDLE, _ct.c_void_p, _ct.c_size_t, _wt.DWORD, _wt.DWORD]
    k32.VirtualFreeEx.argtypes = [_wt.HANDLE, _ct.c_void_p, _ct.c_size_t, _wt.DWORD]
    k32.WriteProcessMemory.argtypes = [_wt.HANDLE, _ct.c_void_p, _ct.c_void_p, _ct.c_size_t, _ct.POINTER(_ct.c_size_t)]
    k32.ReadProcessMemory.argtypes = [_wt.HANDLE, _ct.c_void_p, _ct.c_void_p, _ct.c_size_t, _ct.POINTER(_ct.c_size_t)]
    u32.SendMessageW.argtypes = [_wt.HWND, _wt.UINT, _wt.WPARAM, _ct.c_void_p]

    hproc = k32.OpenProcess(0x0038, False, pid)
    if not hproc:
        return 0, "GUI_OPENPROCESS_FAILED"
    rc_rem = k32.VirtualAllocEx(hproc, None, 128, 0x1000, 0x04)
    if not rc_rem:
        k32.CloseHandle(hproc)
        return 0, "GUI_ALLOC_FAILED"
    pat = re.compile(rf"^Position:\s*#{int(ticket)}\b", re.IGNORECASE)
    try:
        stale = _find_position_dialog(pid, _wgui, _wproc)
        if stale:
            _close_order_dialog(drv, pid, stale)
        cnt = int(u32.SendMessageW(lv, 0x1004, 0, None))  # LVM_GETITEMCOUNT
        if cnt <= 0:
            return 0, "GUI_TRADE_TAB_EMPTY"
        lr, tr, _rr, _br = _wgui.GetWindowRect(lv)
        for row in range(min(cnt, max_rows)):
            if not drv.bring_to_front(mt5_hwnd):
                continue
            drv.sleep(0.10)
            u32.SendMessageW(lv, 0x1013, row, None)  # LVM_ENSUREVISIBLE
            rc = _RECT()
            bw = _ct.c_size_t(0)
            k32.WriteProcessMemory(hproc, rc_rem, _ct.byref(rc), _ct.sizeof(rc), _ct.byref(bw))
            u32.SendMessageW(lv, 0x100E, row, rc_rem)  # LVM_GETITEMRECT
            k32.ReadProcessMemory(hproc, rc_rem, _ct.byref(rc), _ct.sizeof(rc), _ct.byref(bw))
            if rc.bottom <= rc.top:
                continue
            _pag.doubleClick(lr + 70, tr + (rc.top + rc.bottom) // 2)
            deadline = time.monotonic() + 1.5
            dlg = 0
            while time.monotonic() < deadline:
                dlg = _find_position_dialog(pid, _wgui, _wproc)
                if dlg:
                    break
                drv.sleep(0.06)
            if not dlg:
                continue
            title = drv.get_window_text(dlg)
            if pat.match(title.strip()):
                drv.bring_to_front(dlg)
                return dlg, title
            _close_order_dialog(drv, pid, dlg)
        return 0, f"GUI_TICKET_NOT_FOUND:{ticket}"
    finally:
        k32.VirtualFreeEx(hproc, rc_rem, 0, 0x8000)
        k32.CloseHandle(hproc)


def _find_position_dialog(pid: int, wgui: Any, wproc: Any) -> int:
    found: list[int] = []

    def cb(h: int, _extra: Any) -> None:
        if not wgui.IsWindowVisible(h) or wgui.GetClassName(h) != ORDER_DIALOG_CLASS:
            return
        _, wp = wproc.GetWindowThreadProcessId(h)
        if pid and wp != pid:
            return
        t = wgui.GetWindowText(h) or ""
        if t.startswith("Position:") or t.startswith("Order"):
            found.append(h)

    wgui.EnumWindows(cb, None)
    return found[0] if found else 0


def modify_position_sltp_via_gui(
    *,
    ticket: int,
    symbol: str,
    sl: float,
    tp: float = 0.0,
    digits: int | None = None,
    expected_login: int | None = None,
    mt5_mod: Any = None,
    dry_run: bool = False,
    switch_back: bool = True,
    timeout_sec: float = 5.0,
    driver: GuiDriver | None = None,
) -> SimpleNamespace:
    """Modify SL/TP on an exact MT5 position ticket via Toolbox Trade tab -> Modify Position (#32770)."""
    tk_i = int(ticket)
    sym_u = str(symbol or "").strip().upper()
    if tk_i <= 0 or not sym_u:
        return SimpleNamespace(retcode=-1, comment="GUI_BAD_INPUT", method="GUI_MOD_SLTP")
    px_digits = _resolve_px_digits(digits, mt5_mod, symbol)
    sl_str = _norm_num_str(float(sl), px_digits)
    tp_str = _norm_num_str(float(tp), px_digits)
    # Never pop up a dialog if broker already holds the exact requested SL and TP
    if not dry_run and mt5_mod is not None and hasattr(mt5_mod, "positions_get"):
        try:
            _ps = list(mt5_mod.positions_get(ticket=tk_i) or [])
            if _ps and _prices_match(str(getattr(_ps[0], "sl", 0.0) or 0.0), float(sl_str), px_digits) and _prices_match(str(getattr(_ps[0], "tp", 0.0) or 0.0), float(tp_str), px_digits):
                return SimpleNamespace(retcode=10009, comment="GUI_MOD_ALREADY_SET", method="GUI_MOD_NOOP")
        except Exception:
            pass
    drv: GuiDriver = driver if driver is not None else Win32GuiDriver()

    with _GUI_EXEC_LOCK:
        mt5_hwnd, pid = drv.find_mt5_window(expected_login=expected_login)
        if not mt5_hwnd:
            return SimpleNamespace(retcode=-1, comment="GUI_MT5_WINDOW_NOT_FOUND", method="GUI_MOD_SLTP")
        prev_fg = drv.get_foreground_window()
        try:
            dlg, info = _open_position_dialog_by_ticket(drv, mt5_hwnd, pid, tk_i)
            if not dlg:
                return SimpleNamespace(retcode=-1, comment=info, method="GUI_MOD_SLTP")
            mod_tab = drv.find_child(dlg, CTRL_MODIFY_MODE_BTN)
            if not mod_tab:
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, comment="GUI_MOD_TAB_MISSING", method="GUI_MOD_SLTP")
            drv.click_center(mod_tab)
            drv.sleep(0.22)
            sl_edit = drv.find_child(dlg, CTRL_SL_EDIT)
            tp_edit = drv.find_child(dlg, CTRL_TP_EDIT)
            sub_btn = drv.find_child(dlg, CTRL_MODIFY_SUBMIT_BTN)
            if not all((sl_edit, tp_edit, sub_btn)):
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, comment="GUI_MOD_CONTROLS_MISSING", method="GUI_MOD_SLTP")
            btn_txt = drv.get_window_text(sub_btn)
            if not re.match(rf"^Modify\s+#{tk_i}\b", btn_txt.strip(), re.IGNORECASE):
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, comment=f"GUI_MOD_BTN_MISMATCH:{btn_txt!r}", method="GUI_MOD_SLTP")
            if dry_run:
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(
                    retcode=10009, comment="GUI_MOD_SLTP_DRY_OK", method="GUI_MOD_SLTP_DRY",
                    verification={"ticket": tk_i, "symbol": sym_u, "title": info, "btn": btn_txt, "sl_target": sl_str, "tp_target": tp_str},
                )
            drv.click_center(sl_edit)
            drv.sleep(0.06)
            _clear_and_type(drv, sl_str, sl_edit)
            drv.click_center(tp_edit)
            drv.sleep(0.06)
            _clear_and_type(drv, tp_str, tp_edit)
            rb_sl = drv.wm_get_text(sl_edit)
            rb_tp = drv.wm_get_text(tp_edit)
            if not _prices_match(rb_sl, float(sl_str), px_digits) or not _prices_match(rb_tp, float(tp_str), px_digits):
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, comment=f"GUI_MOD_READBACK_MISMATCH:sl={rb_sl!r},tp={rb_tp!r}", method="GUI_MOD_SLTP")
            if not (drv.is_visible(sub_btn) and drv.is_enabled(sub_btn)):
                # Fallback nudge: real keystroke on last char wakes MT5 dialog price-delta validator.
                if sl_str:
                    drv.click_center(sl_edit)
                    drv.sleep(0.05)
                    drv.press_key("end")
                    drv.press_key("backspace")
                    drv.write_text(sl_str[-1])
                    drv.sleep(0.12)
                    rb_sl = drv.wm_get_text(sl_edit)
                    if not _prices_match(rb_sl, float(sl_str), px_digits):
                        _close_order_dialog(drv, pid, dlg)
                        return SimpleNamespace(retcode=-1, comment=f"GUI_MOD_READBACK_MISMATCH:sl={rb_sl!r},tp={rb_tp!r}", method="GUI_MOD_SLTP")
            if not (drv.is_visible(sub_btn) and drv.is_enabled(sub_btn)):
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, comment="GUI_MOD_SUBMIT_DISABLED", method="GUI_MOD_SLTP")
            drv.click_center(sub_btn)
            confirmed = False
            deadline = time.monotonic() + max(1.0, float(timeout_sec))
            while time.monotonic() < deadline:
                if mt5_mod is not None and hasattr(mt5_mod, "positions_get"):
                    try:
                        ps = mt5_mod.positions_get(ticket=tk_i) or []
                        if ps and abs(float(getattr(ps[0], "sl", 0.0) or 0.0) - float(sl_str)) <= max(10.0 ** (-px_digits), abs(float(sl_str)) * 1e-6):
                            confirmed = True
                            break
                    except Exception:
                        pass
                ok_btn = drv.find_child(dlg, CTRL_OK_BTN) if drv.is_window(dlg) else 0
                if ok_btn and drv.is_visible(ok_btn) and drv.is_enabled(ok_btn):
                    drv.click_center(ok_btn)
                    drv.sleep(0.12)
                elif not drv.is_window(dlg) and confirmed:
                    break
                drv.sleep(0.12)
            if drv.is_window(dlg):
                _close_order_dialog(drv, pid, dlg)
            if not confirmed:
                return SimpleNamespace(retcode=-1, comment="GUI_MOD_SLTP_UNCONFIRMED", method="GUI_MOD_SLTP")
            return SimpleNamespace(retcode=10009, comment="GUI_MOD_SLTP", method="GUI_MOD_SLTP", sl=float(sl_str), tp=float(tp_str))
        finally:
            if switch_back:
                _switch_back_after_order(drv, mt5_hwnd, prev_fg)


def close_position_via_gui(
    *,
    ticket: int,
    symbol: str,
    expected_login: int | None = None,
    mt5_mod: Any = None,
    dry_run: bool = False,
    switch_back: bool = True,
    timeout_sec: float = 6.0,
    driver: GuiDriver | None = None,
) -> SimpleNamespace:
    """Close an exact MT5 position ticket at market via Toolbox Trade tab -> Close #<ticket> by Market."""
    tk_i = int(ticket)
    sym_u = str(symbol or "").strip().upper()
    if tk_i <= 0 or not sym_u:
        return SimpleNamespace(retcode=-1, comment="GUI_BAD_INPUT", method="GUI_CLOSE")
    drv: GuiDriver = driver if driver is not None else Win32GuiDriver()

    with _GUI_EXEC_LOCK:
        mt5_hwnd, pid = drv.find_mt5_window(expected_login=expected_login)
        if not mt5_hwnd:
            return SimpleNamespace(retcode=-1, comment="GUI_MT5_WINDOW_NOT_FOUND", method="GUI_CLOSE")
        prev_fg = drv.get_foreground_window()
        try:
            dlg, info = _open_position_dialog_by_ticket(drv, mt5_hwnd, pid, tk_i)
            if not dlg:
                return SimpleNamespace(retcode=-1, comment=info, method="GUI_CLOSE")
            cls_btn = drv.find_child(dlg, CTRL_CLOSE_POS_BTN)
            if not cls_btn:
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, comment="GUI_CLOSE_BTN_MISSING", method="GUI_CLOSE")
            btn_txt = drv.get_window_text(cls_btn)
            if not re.match(rf"^Close\s+#{tk_i}\b", btn_txt.strip(), re.IGNORECASE):
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, comment=f"GUI_CLOSE_BTN_MISMATCH:{btn_txt!r}", method="GUI_CLOSE")
            if dry_run:
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(
                    retcode=10009, comment="GUI_CLOSE_DRY_OK", method="GUI_CLOSE_DRY",
                    verification={"ticket": tk_i, "symbol": sym_u, "title": info, "btn": btn_txt},
                )
            if not (drv.is_visible(cls_btn) and drv.is_enabled(cls_btn)):
                _close_order_dialog(drv, pid, dlg)
                return SimpleNamespace(retcode=-1, comment="GUI_CLOSE_BTN_DISABLED", method="GUI_CLOSE")
            drv.click_center(cls_btn)
            closed_ok = False
            deadline = time.monotonic() + max(1.0, float(timeout_sec))
            while time.monotonic() < deadline:
                if mt5_mod is not None and hasattr(mt5_mod, "positions_get"):
                    try:
                        if not (mt5_mod.positions_get(ticket=tk_i) or []):
                            closed_ok = True
                            break
                    except Exception:
                        pass
                ok_btn = drv.find_child(dlg, CTRL_OK_BTN) if drv.is_window(dlg) else 0
                if ok_btn and drv.is_visible(ok_btn) and drv.is_enabled(ok_btn):
                    drv.click_center(ok_btn)
                    drv.sleep(0.12)
                drv.sleep(0.12)
            if drv.is_window(dlg):
                _close_order_dialog(drv, pid, dlg)
            if not closed_ok:
                return SimpleNamespace(retcode=-1, comment="GUI_CLOSE_UNCONFIRMED", method="GUI_CLOSE")
            return SimpleNamespace(retcode=10009, comment="GUI_CLOSE", method="GUI_CLOSE", price=0.0)
        finally:
            if switch_back:
                _switch_back_after_order(drv, mt5_hwnd, prev_fg)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Place a market or limit order in MT5 desktop via F9 GUI automation.")
    ap.add_argument("--symbol", required=True, help="Exact MT5 Market Watch symbol, e.g. HK50, BTCUSD, XAUUSD, SPX500")
    ap.add_argument("--side", required=True, choices=["buy", "sell", "long", "short"])
    ap.add_argument("--lots", required=True, type=float)
    ap.add_argument("--limit", type=float, default=0.0, help="Limit price (>0 places Buy/Sell Limit instead of Market)")
    ap.add_argument("--sl", type=float, default=0.0)
    ap.add_argument("--tp", type=float, default=0.0)
    ap.add_argument("--digits", type=int, default=None)
    ap.add_argument("--comment", default="")
    ap.add_argument("--login", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true", help="Populate and verify all F9 fields, then press Esc instead of placing a live trade")
    args = ap.parse_args(argv)

    mt5_mod = None
    try:
        import MetaTrader5 as mt5  # type: ignore
        if mt5.initialize():
            mt5_mod = mt5
    except Exception:
        mt5_mod = None

    if float(args.limit or 0.0) > 0.0:
        res = place_limit_order_via_gui(
            symbol=args.symbol,
            side=args.side,
            limit_price=float(args.limit),
            lots=args.lots,
            sl=args.sl,
            tp=args.tp,
            comment=args.comment,
            digits=args.digits,
            expected_login=args.login,
            mt5_mod=mt5_mod,
            dry_run=args.dry_run,
        )
    else:
        res = place_market_order_via_gui(
            symbol=args.symbol,
            side=args.side,
            lots=args.lots,
            sl=args.sl,
            tp=args.tp,
            comment=args.comment,
            digits=args.digits,
            expected_login=args.login,
            mt5_mod=mt5_mod,
            dry_run=args.dry_run,
        )
    print(res)
    return 0 if int(getattr(res, "retcode", -1)) in (10008, 10009) else 1


if __name__ == "__main__":
    raise SystemExit(main())

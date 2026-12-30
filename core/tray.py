"""Zero-dependency native Windows system tray icon via Win32 Shell_NotifyIconW."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import sys
import threading
from typing import Callable, Optional


LOGGER = logging.getLogger("wechat_ai_summary")

_WM_USER = 0x0400
_WM_TRAYICON = _WM_USER + 20
_WM_COMMAND = 0x0111
_WM_DESTROY = 0x0002
_WM_CLOSE = 0x0010
_WM_LBUTTONDBLCLK = 0x0203
_WM_LBUTTONUP = 0x0202
_WM_RBUTTONUP = 0x0205
_WM_CONTEXTMENU = 0x007B

_NIM_ADD = 0x00000000
_NIM_DELETE = 0x00000002
_NIF_MESSAGE = 0x00000001
_NIF_ICON = 0x00000002
_NIF_TIP = 0x00000004

_MF_STRING = 0x00000000
_MF_SEPARATOR = 0x00000800
_TPM_RIGHTBUTTON = 0x0002
_TPM_LEFTALIGN = 0x0000

_ID_OPEN = 1001
_ID_LOGS = 1002
_ID_EXIT = 1003

_WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
    ]


def _load_app_icon(shell32, user32) -> tuple[Optional[int], bool]:
    """Load the embedded EXE icon when frozen, returning (hicon, owns_handle)."""
    if getattr(sys, "frozen", False):
        small_icon = wintypes.HICON()
        try:
            count = shell32.ExtractIconExW(sys.executable, 0, None, ctypes.byref(small_icon), 1)
            if count > 0 and small_icon.value:
                return small_icon.value, True
        except Exception:
            pass
    return user32.LoadIconW(None, ctypes.c_void_p(32512)), False  # IDI_APPLICATION (shared)


class WindowsTrayIcon:
    """Background Win32 notification-area icon for reopening the dashboard or exiting cleanly."""

    def __init__(
        self,
        tooltip: str,
        *,
        on_open: Callable[[], None],
        on_logs: Optional[Callable[[], None]] = None,
        on_exit: Callable[[], None],
        cleanup_done: Optional[threading.Event] = None,
    ):
        self.tooltip = str(tooltip or "微信群聊 AI 总结助手")[:120]
        self._on_open = on_open
        self._on_logs = on_logs
        self._on_exit = on_exit
        self._cleanup_done = cleanup_done
        self._ending_session = False
        self._hwnd: Optional[int] = None
        self._thread: Optional[threading.Thread] = None
        self._stopped = threading.Event()

    @property
    def ending_session(self) -> bool:
        return bool(self._ending_session)

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stopped.clear()
        self._thread = threading.Thread(target=self._run_loop, name="wx-tray-icon", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stopped.set()
        hwnd = self._hwnd
        if hwnd and sys.platform == "win32":
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                user32.PostMessageW.restype = wintypes.BOOL
                user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run_loop(self) -> None:
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wintypes.HMODULE
            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.DefWindowProcW.restype = ctypes.c_ssize_t
            user32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
            user32.RegisterClassW.restype = wintypes.ATOM
            user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
            user32.UnregisterClassW.restype = wintypes.BOOL
            user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
            user32.RegisterWindowMessageW.restype = wintypes.UINT
            user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.PostMessageW.restype = wintypes.BOOL
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
            ]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.DestroyWindow.argtypes = [wintypes.HWND]
            user32.DestroyWindow.restype = wintypes.BOOL
            user32.DestroyIcon.argtypes = [wintypes.HICON]
            user32.DestroyIcon.restype = wintypes.BOOL
            user32.PostQuitMessage.argtypes = [ctypes.c_int]
            user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
            user32.LoadIconW.restype = wintypes.HICON
            user32.CreatePopupMenu.restype = wintypes.HMENU
            user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
            user32.AppendMenuW.restype = wintypes.BOOL
            user32.DestroyMenu.argtypes = [wintypes.HMENU]
            user32.DestroyMenu.restype = wintypes.BOOL
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            user32.GetCursorPos.restype = wintypes.BOOL
            user32.TrackPopupMenu.argtypes = [
                wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
            ]
            user32.TrackPopupMenu.restype = wintypes.BOOL
            user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
            user32.GetMessageW.restype = wintypes.BOOL
            user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
            user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
            shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
            shell32.Shell_NotifyIconW.restype = wintypes.BOOL
            shell32.ExtractIconExW.argtypes = [
                wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(wintypes.HICON), wintypes.UINT
            ]
            shell32.ExtractIconExW.restype = wintypes.UINT

            hinst = kernel32.GetModuleHandleW(None)
            class_name = f"WeChatAISummaryTray_{threading.get_ident()}"
            wm_taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
            nid_holder = [None]

            def _show_menu(hwnd: int) -> None:
                menu = user32.CreatePopupMenu()
                if not menu:
                    return
                try:
                    user32.AppendMenuW(menu, _MF_STRING, _ID_OPEN, "打开看板")
                    if self._on_logs is not None:
                        user32.AppendMenuW(menu, _MF_STRING, _ID_LOGS, "打开诊断日志目录")
                    user32.AppendMenuW(menu, _MF_SEPARATOR, 0, None)
                    user32.AppendMenuW(menu, _MF_STRING, _ID_EXIT, "安全退出")
                    pt = wintypes.POINT()
                    user32.GetCursorPos(ctypes.byref(pt))
                    user32.SetForegroundWindow(hwnd)
                    user32.TrackPopupMenu(menu, _TPM_LEFTALIGN | _TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, None)
                    # Required by Win32 docs so clicking outside reliably dismisses future popup menus.
                    user32.PostMessageW(hwnd, 0, 0, 0)
                finally:
                    user32.DestroyMenu(menu)

            def _wnd_proc(hwnd, msg, wparam, lparam):
                if wm_taskbar_created and msg == wm_taskbar_created:
                    if nid_holder[0] is not None and not self._stopped.is_set():
                        shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid_holder[0]))
                    return 0
                if msg == _WM_TRAYICON:
                    event = lparam & 0xFFFF
                    if event == _WM_LBUTTONDBLCLK:
                        threading.Thread(target=self._on_open, daemon=True).start()
                    elif event in (_WM_RBUTTONUP, _WM_CONTEXTMENU):
                        _show_menu(hwnd)
                    return 0
                if msg == _WM_COMMAND:
                    cmd = wparam & 0xFFFF
                    if cmd == _ID_OPEN:
                        threading.Thread(target=self._on_open, daemon=True).start()
                    elif cmd == _ID_LOGS and self._on_logs is not None:
                        threading.Thread(target=self._on_logs, daemon=True).start()
                    elif cmd == _ID_EXIT:
                        threading.Thread(target=self._on_exit, daemon=True).start()
                    return 0
                if msg == 0x0016:  # WM_ENDSESSION: wait for decrypted temp cleanup before returning to Windows
                    if wparam:
                        self._ending_session = True
                        if nid_holder[0] is not None:
                            try:
                                shell32.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(nid_holder[0]))
                                nid_holder[0] = None
                            except Exception:
                                pass
                        try:
                            self._on_exit()
                        except Exception:
                            pass
                        if self._cleanup_done is not None:
                            self._cleanup_done.wait(timeout=3.5)
                        user32.PostQuitMessage(0)
                    return 0
                if msg == _WM_CLOSE:
                    # Exit message loop first so finally: runs _NIM_DELETE while hwnd is still valid (no ghost icon).
                    user32.PostQuitMessage(0)
                    return 0
                if msg == _WM_DESTROY:
                    user32.PostQuitMessage(0)
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            wnd_proc = _WNDPROC(_wnd_proc)
            wc = _WNDCLASSW()
            wc.lpfnWndProc = wnd_proc
            wc.hInstance = hinst
            wc.lpszClassName = class_name
            registered = bool(user32.RegisterClassW(ctypes.byref(wc)))

            if self._stopped.is_set():
                if registered:
                    user32.UnregisterClassW(class_name, hinst)
                return
            hwnd = user32.CreateWindowExW(0, class_name, class_name, 0, 0, 0, 0, 0, None, None, hinst, None)
            if not hwnd:
                if registered:
                    user32.UnregisterClassW(class_name, hinst)
                return
            if self._stopped.is_set():
                user32.DestroyWindow(hwnd)
                if registered:
                    user32.UnregisterClassW(class_name, hinst)
                return
            self._hwnd = hwnd

            icon_handle, owns_icon = _load_app_icon(shell32, user32)
            nid = _NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = _NIF_MESSAGE | _NIF_ICON | _NIF_TIP
            nid.uCallbackMessage = _WM_TRAYICON
            nid.hIcon = icon_handle
            nid.szTip = self.tooltip
            nid_holder[0] = nid
            for _add_attempt in range(5):
                if shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid)) or self._stopped.is_set():
                    break
                self._stopped.wait(0.5)
            try:
                msg_struct = wintypes.MSG()
                while not self._stopped.is_set() and user32.GetMessageW(ctypes.byref(msg_struct), None, 0, 0) > 0:
                    user32.TranslateMessage(ctypes.byref(msg_struct))
                    user32.DispatchMessageW(ctypes.byref(msg_struct))
            finally:
                shell32.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(nid))
                nid_holder[0] = None
                if owns_icon and icon_handle:
                    try:
                        user32.DestroyIcon(icon_handle)
                    except Exception:
                        pass
                try:
                    user32.DestroyWindow(hwnd)
                except Exception:
                    pass
                if registered:
                    try:
                        user32.UnregisterClassW(class_name, hinst)
                    except Exception:
                        pass
                self._hwnd = None
        except Exception as exc:
            LOGGER.debug("系统托盘初始化失败（已忽略）：%s", exc)

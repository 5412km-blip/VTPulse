"""以 Windows 標準 Win32 API 建立可選用的系統匣圖示。"""

import ctypes
import os
import threading
from ctypes import wintypes
from typing import Callable, Optional


class WindowsTrayIcon:
    WM_USER = 0x0400
    WM_TRAY = WM_USER + 20
    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205
    WM_COMMAND = 0x0111
    WM_CLOSE = 0x0010
    WM_DESTROY = 0x0002
    NIM_ADD = 0
    NIM_DELETE = 2
    NIF_MESSAGE = 1
    NIF_ICON = 2
    NIF_TIP = 4
    MF_STRING = 0
    MF_SEPARATOR = 0x800
    TPM_RIGHTBUTTON = 2
    TPM_RETURNCMD = 0x0100
    ID_SHOW = 1001
    ID_EXIT = 1002

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON), ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256), ("uTimeoutOrVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", wintypes.HICON),
        ]

    def __init__(self, on_show: Callable[[], None], on_exit: Callable[[], None]) -> None:
        self.on_show = on_show
        self.on_exit = on_exit
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._hwnd = None
        self._error = ""
        self._wndproc = None

    def start(self) -> bool:
        if os.name != "nt":
            self._error = "系統匣僅支援 Windows。"
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="VTuberClipperTray", daemon=True)
        self._thread.start()
        self._ready.wait(2.0)
        return self._hwnd is not None

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd:
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
                user32.PostMessageW(hwnd, self.WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._hwnd = None

    def _run(self) -> None:
        user32 = None
        instance = None
        class_name = "VTuberClipperTrayWindow"
        class_registered = False
        custom_icon = None
        try:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                               wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                               ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                                               wintypes.HINSTANCE, wintypes.LPVOID]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.DefWindowProcW.restype = ctypes.c_ssize_t
            user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.RegisterClassW.argtypes = [ctypes.c_void_p]
            user32.RegisterClassW.restype = wintypes.ATOM
            user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
            user32.UnregisterClassW.restype = wintypes.BOOL
            kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
            user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
            user32.LoadIconW.restype = wintypes.HICON
            user32.LoadImageW.argtypes = [
                wintypes.HINSTANCE,
                wintypes.LPCWSTR,
                wintypes.UINT,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.UINT,
            ]
            user32.LoadImageW.restype = wintypes.HANDLE
            user32.DestroyIcon.argtypes = [wintypes.HICON]
            user32.DestroyIcon.restype = wintypes.BOOL
            user32.CreatePopupMenu.restype = wintypes.HMENU
            user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
            user32.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                              ctypes.c_int, wintypes.HWND, wintypes.LPVOID]
            user32.TrackPopupMenu.restype = wintypes.UINT
            user32.DestroyMenu.argtypes = [wintypes.HMENU]
            user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.DestroyWindow.argtypes = [wintypes.HWND]
            user32.PostQuitMessage.argtypes = [ctypes.c_int]
            shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(self.NOTIFYICONDATAW)]
            shell32.Shell_NotifyIconW.restype = wintypes.BOOL
            WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

            class WNDCLASSW(ctypes.Structure):
                _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                            ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                            ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
                            ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

            instance = kernel32.GetModuleHandleW(None)
            data = self.NOTIFYICONDATAW()
            data.cbSize = ctypes.sizeof(data)
            data.uID = 1
            data.uFlags = self.NIF_MESSAGE | self.NIF_ICON | self.NIF_TIP
            data.uCallbackMessage = self.WM_TRAY
            try:
                ico_p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "vtpulse.ico")
                if os.path.isfile(ico_p):
                    # 依目前 DPI 取得系統匣原生小圖示尺寸（SM_CXSMICON=49, SM_CYSMICON=50）避免大圖縮糊
                    sm_w = int(user32.GetSystemMetrics(49)) or 16
                    sm_h = int(user32.GetSystemMetrics(50)) or 16
                    # IMAGE_ICON=1, LR_LOADFROMFILE=0x0010
                    custom_icon = user32.LoadImageW(None, ico_p, 1, sm_w, sm_h, 0x0010)
            except Exception:
                custom_icon = None
            data.hIcon = custom_icon if custom_icon else user32.LoadIconW(None, ctypes.c_void_p(32512))
            data.szTip = "VTPulse（背景執行中）"

            def proc(hwnd, msg, wparam, lparam):
                if msg == self.WM_TRAY:
                    if lparam in (self.WM_LBUTTONUP, self.WM_LBUTTONDBLCLK):
                        self.on_show()
                        return 0
                    if lparam == self.WM_RBUTTONUP:
                        from i18n import t as _t

                        menu = user32.CreatePopupMenu()
                        user32.AppendMenuW(menu, self.MF_STRING, self.ID_SHOW, _t("tray.show"))
                        user32.AppendMenuW(menu, self.MF_SEPARATOR, 0, None)
                        user32.AppendMenuW(menu, self.MF_STRING, self.ID_EXIT, _t("tray.quit"))
                        point = wintypes.POINT()
                        user32.GetCursorPos(ctypes.byref(point))
                        user32.SetForegroundWindow(hwnd)
                        choice = user32.TrackPopupMenu(menu, self.TPM_RIGHTBUTTON | self.TPM_RETURNCMD,
                                                       point.x, point.y, 0, hwnd, None)
                        user32.DestroyMenu(menu)
                        if choice == self.ID_SHOW:
                            self.on_show()
                        elif choice == self.ID_EXIT:
                            self.on_exit()
                        return 0
                if msg == self.WM_CLOSE:
                    shell32.Shell_NotifyIconW(self.NIM_DELETE, ctypes.byref(data))
                    user32.DestroyWindow(hwnd)
                    return 0
                if msg == self.WM_DESTROY:
                    user32.PostQuitMessage(0)
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            self._wndproc = WNDPROC(proc)
            wc = WNDCLASSW()
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = instance
            wc.lpszClassName = class_name
            if user32.RegisterClassW(ctypes.byref(wc)):
                class_registered = True
            hwnd = user32.CreateWindowExW(0, class_name, "", 0, 0, 0, 0, 0, None, None, instance, None)
            if not hwnd:
                self._error = "無法建立系統匣視窗，Windows 錯誤碼：{}。".format(ctypes.get_last_error())
                self._ready.set()
                return
            self._hwnd = hwnd
            data.hWnd = hwnd
            if not shell32.Shell_NotifyIconW(self.NIM_ADD, ctypes.byref(data)):
                self._error = "Windows 工作列未接受系統匣圖示，錯誤碼：{}。".format(ctypes.get_last_error())
                self._hwnd = None
                user32.DestroyWindow(hwnd)
                self._ready.set()
                return
            self._ready.set()
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            self._error = str(exc)
            self._ready.set()
        finally:
            self._hwnd = None
            if class_registered and user32 is not None:
                try:
                    user32.UnregisterClassW(class_name, instance)
                except Exception:
                    pass
            if custom_icon and user32 is not None:
                try:
                    user32.DestroyIcon(custom_icon)
                except Exception:
                    pass
            self._wndproc = None
            self._ready.set()

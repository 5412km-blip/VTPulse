"""VTPulse 現代多主題配色系統與視覺美化引擎（純標準庫 + Tkinter，相容 Python 3.9.9）。"""

from __future__ import annotations

import ctypes
import os
import queue
import re
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import AbstractSet, Any, Callable, Dict, List, Optional, Sequence, Tuple


def drag_multi_select_indices(anchor: int, current: int, count: int, additive: bool = False, selected: Optional[List[int]] = None) -> List[int]:
    """計算清單拖曳連選範圍，供 Tk 元件與離線測試共用。"""
    if count <= 0:
        return []
    lo = max(0, min(anchor, current))
    hi = min(count - 1, max(anchor, current))
    result = list(selected or []) if additive else []
    for index in range(lo, hi + 1):
        if index not in result:
            result.append(index)
    return result


def enable_drag_multi_select(widget: Any, threshold: int = 5, exclude_drag: Any = False) -> None:
    """為 extended Treeview／Listbox 加入左鍵拖曳連選；Ctrl 拖曳會加選。"""
    if getattr(widget, "_vtpulse_drag_select_enabled", False):
        return
    widget._vtpulse_drag_select_enabled = True
    tag = "VTPulseDragSelect_%x" % id(widget)
    bindtags = list(widget.bindtags())
    bindtags.insert(1, tag)
    widget.bindtags(tuple(bindtags))
    state = {"anchor": None, "xy": (0, 0), "active": False, "ctrl": False, "shift": False}

    def index_at(event: Any) -> Optional[int]:
        try:
            if hasattr(widget, "identify_row"):
                row = widget.identify_row(event.y)
                rows = []
                def collect(parent: str) -> None:
                    for child in widget.get_children(parent):
                        rows.append(child)
                        if widget.item(child, "open"):
                            collect(child)
                collect("")
                if row in rows:
                    return rows.index(row)
                visible = []
                for idx, iid in enumerate(rows):
                    try:
                        box = widget.bbox(iid)
                        if box and box[3] > 0:
                            top, bottom = box[1], box[1] + box[3]
                            distance = 0 if top <= event.y <= bottom else min(abs(event.y - top), abs(event.y - bottom))
                            visible.append((distance, idx))
                    except Exception:
                        continue
                return min(visible)[1] if visible else None
            idx = widget.nearest(event.y)
            return idx if 0 <= idx < widget.size() else None
        except Exception:
            return None

    def current_anchor() -> Optional[int]:
        try:
            if hasattr(widget, "identify_row"):
                focused = widget.focus()
                if focused:
                    rows = []
                    def collect(parent: str) -> None:
                        for child in widget.get_children(parent):
                            rows.append(child)
                            if widget.item(child, "open"):
                                collect(child)
                    collect("")
                    return rows.index(focused) if focused in rows else None
            else:
                idx = int(widget.index("anchor"))
                return idx if 0 <= idx < widget.size() else None
        except Exception:
            return None
        return None

    def press(event: Any) -> None:
        if hasattr(widget, "identify_region"):
            try:
                region = widget.identify_region(event.x, event.y)
                if region in ("heading", "separator"):
                    state.update(anchor=None, active=False)
                    return
            except Exception:
                pass
        idx = index_at(event)
        modifiers = int(getattr(event, "state", 0) or 0)
        shift = bool(modifiers & 0x0001)
        anchor = current_anchor() if shift else None
        state.update(
            anchor=anchor if anchor is not None else idx,
            xy=(event.x_root, event.y_root),
            active=False,
            ctrl=bool(modifiers & 0x0004),
            shift=shift,
        )

    def motion(event: Any) -> Optional[str]:
        try:
            excluded = exclude_drag(event) if callable(exclude_drag) else exclude_drag
        except Exception:
            excluded = False
        if state["anchor"] is None or excluded:
            return None
        if not state["active"]:
            if abs(event.x_root - state["xy"][0]) + abs(event.y_root - state["xy"][1]) < threshold:
                return None
            state["active"] = True
        try:
            height = widget.winfo_height()
            if event.y < 12:
                widget.yview_scroll(-1, "units")
            elif event.y >= height - 12:
                widget.yview_scroll(1, "units")
        except Exception:
            pass
        idx = index_at(event)
        if idx is None:
            try:
                widget.yview_scroll(-1 if event.y < 8 else 1, "units")
                idx = index_at(event)
            except Exception:
                pass
        if idx is None:
            return "break"
        if hasattr(widget, "get_children"):
            count = 0
            def count_rows(parent: str) -> None:
                nonlocal count
                for child in widget.get_children(parent):
                    count += 1
                    if widget.item(child, "open"):
                        count_rows(child)
            count_rows("")
        else:
            count = widget.size()
        try:
            if hasattr(widget, "selection"):
                rows = []
                def collect_selected(parent: str) -> None:
                    for child in widget.get_children(parent):
                        rows.append(child)
                        if widget.item(child, "open"):
                            collect_selected(child)
                collect_selected("")
                previous = [rows.index(x) for x in widget.selection() if x in rows]
            else:
                previous = list(widget.curselection())
            indices = drag_multi_select_indices(int(state["anchor"]), idx, count, state["ctrl"], previous)
            if hasattr(widget, "get_children"):
                rows = []
                def collect(parent: str) -> None:
                    for child in widget.get_children(parent):
                        rows.append(child)
                        if widget.item(child, "open"):
                            collect(child)
                collect("")
                chosen = [rows[x] for x in indices if x < len(rows)]
                widget.selection_set(tuple(chosen))
                if chosen:
                    try:
                        widget.focus(chosen[-1])
                    except Exception:
                        pass
                    widget.see(chosen[-1])
            else:
                widget.selection_clear(0, "end")
                for x in indices:
                    widget.selection_set(x)
                widget.see(idx)
        except Exception:
            return None
        return "break"

    def release(_event: Any) -> Optional[str]:
        was_drag_select = bool(state["active"])
        state.update(anchor=None, active=False)
        # 保留拖曳剛完成的範圍；未跨過門檻的普通點擊仍交給 Tk 原生 release。
        return "break" if was_drag_select else None

    widget.bind_class(tag, "<ButtonPress-1>", press)
    widget.bind_class(tag, "<B1-Motion>", motion)
    widget.bind_class(tag, "<ButtonRelease-1>", release)

FONT_FAMILY = "Microsoft JhengHei UI"
FONT_TITLE = (FONT_FAMILY, 10, "bold")
FONT_BODY = (FONT_FAMILY, 9)
FONT_BODY_BOLD = (FONT_FAMILY, 9, "bold")
FONT_MUTED = (FONT_FAMILY, 8)

THEME_ORDER: List[str] = [
    "明亮清新（Light Pro）",
    "沉穩黑曜（Dark Pro）",
    "焦糖奶霜（Warm Cream）",
    "森野大地（Earth Tone）",
    "湛藍海霧（Ocean Blue）",
    "暮紫星塵（Modern Purple）",
    "櫻霧粉霞 (Sakura Pink)",
]

DEFAULT_THEME_NAME = THEME_ORDER[0]

THEME_PALETTES: Dict[str, Dict[str, Any]] = {
    "沉穩黑曜（Dark Pro）": {
        "key": "dark_pro",
        "is_dark": True,
        "bg": "#18181B",
        "card": "#27272A",
        "card_alt": "#202024",
        "input_bg": "#1D1D21",
        "fg": "#F4F4F5",
        "muted": "#A1A1AA",
        "border": "#3F3F46",
        "border_focus": "#60A5FA",
        "accent": "#3B82F6",
        "accent_hover": "#2563EB",
        "accent_pressed": "#1D4ED8",
        "accent_fg": "#FFFFFF",
        "secondary_bg": "#2E2E35",
        "secondary_hover": "#3B3B45",
        "secondary_fg": "#F4F4F5",
        "danger": "#DC2626",
        "danger_hover": "#B91C1C",
        "danger_fg": "#FFFFFF",
        "tab_bg": "#1F1F23",
        "tab_active_bg": "#27272A",
        "sel_bg": "#2563EB",
        "sel_fg": "#FFFFFF",
        "trough": "#27272A",
        "tree_bg": "#1E1E22",
        "tree_heading_bg": "#27272A",
        "link": "#60A5FA",
        "warn": "#F59E0B",
        "success": "#22C55E",
    },
    "明亮清新（Light Pro）": {
        "key": "macos_light",
        "is_dark": False,
        "bg": "#F8FAFC",
        "card": "#FFFFFF",
        "card_alt": "#F1F5F9",
        "input_bg": "#FFFFFF",
        "fg": "#1E293B",
        "muted": "#64748B",
        "border": "#CBD5E1",
        "border_focus": "#2563EB",
        "accent": "#2563EB",
        "accent_hover": "#1D4ED8",
        "accent_pressed": "#1E40AF",
        "accent_fg": "#FFFFFF",
        "secondary_bg": "#FFFFFF",
        "secondary_hover": "#EFF6FF",
        "secondary_fg": "#1E293B",
        "danger": "#DC2626",
        "danger_hover": "#B91C1C",
        "danger_fg": "#FFFFFF",
        "tab_bg": "#E2E8F0",
        "tab_active_bg": "#FFFFFF",
        "sel_bg": "#DBEAFE",
        "sel_fg": "#1E3A8A",
        "trough": "#E2E8F0",
        "tree_bg": "#FFFFFF",
        "tree_heading_bg": "#F1F5F9",
        "link": "#1D4ED8",
        "warn": "#D97706",
        "success": "#16A34A",
    },
    "焦糖奶霜（Warm Cream）": {
        "key": "warm_cream",
        "is_dark": False,
        "bg": "#FAF7F2",
        "card": "#FFFFFF",
        "card_alt": "#F3EDE4",
        "input_bg": "#FFFFFF",
        "fg": "#2C241E",
        "muted": "#7A6F66",
        "border": "#DFD6CA",
        "border_focus": "#6B5344",
        "accent": "#6B5344",
        "accent_hover": "#564236",
        "accent_pressed": "#45342A",
        "accent_fg": "#FFFFFF",
        "secondary_bg": "#F3EDE4",
        "secondary_hover": "#E6DCD2",
        "secondary_fg": "#2C241E",
        "danger": "#B84A39",
        "danger_hover": "#993B2C",
        "danger_fg": "#FFFFFF",
        "tab_bg": "#F3EDE4",
        "tab_active_bg": "#FFFFFF",
        "sel_bg": "#E6DCD2",
        "sel_fg": "#2C241E",
        "trough": "#EAE2D7",
        "tree_bg": "#FFFFFF",
        "tree_heading_bg": "#F3EDE4",
        "link": "#6B5344",
        "warn": "#9A5B25",
        "success": "#3F6E4A",
    },
    "森野大地（Earth Tone）": {
        "key": "earth_tone",
        "is_dark": False,
        "bg": "#F2F4F0",
        "card": "#EAE6DF",
        "card_alt": "#F6F7F4",
        "input_bg": "#FAFBF9",
        "fg": "#2D332B",
        "muted": "#636B60",
        "border": "#D3D6CE",
        "border_focus": "#5C6E58",
        "accent": "#5C6E58",
        "accent_hover": "#4B5C48",
        "accent_pressed": "#3C4B39",
        "accent_fg": "#FFFFFF",
        "secondary_bg": "#FAFBF9",
        "secondary_hover": "#DFE2DA",
        "secondary_fg": "#2D332B",
        "danger": "#A66A4C",
        "danger_hover": "#8E573B",
        "danger_fg": "#FFFFFF",
        "tab_bg": "#E3E5DF",
        "tab_active_bg": "#F2F4F0",
        "sel_bg": "#DCE3DA",
        "sel_fg": "#2D332B",
        "trough": "#DCE0D8",
        "tree_bg": "#FAFBF9",
        "tree_heading_bg": "#EAE6DF",
        "link": "#4B5C48",
        "warn": "#A66A4C",
        "success": "#4B6E47",
    },
    "湛藍海霧（Ocean Blue）": {
        "key": "ocean_blue",
        "is_dark": False,
        "bg": "#F0F4F8",
        "card": "#FFFFFF",
        "card_alt": "#E4ECF2",
        "input_bg": "#FFFFFF",
        "fg": "#102A43",
        "muted": "#486581",
        "border": "#BCCCDC",
        "border_focus": "#2B6CB0",
        "accent": "#2B6CB0",
        "accent_hover": "#1E4E8C",
        "accent_pressed": "#163B6E",
        "accent_fg": "#FFFFFF",
        "secondary_bg": "#E4ECF2",
        "secondary_hover": "#D9E6F2",
        "secondary_fg": "#102A43",
        "danger": "#C53030",
        "danger_hover": "#9B2C2C",
        "danger_fg": "#FFFFFF",
        "tab_bg": "#E4ECF2",
        "tab_active_bg": "#FFFFFF",
        "sel_bg": "#D9E6F2",
        "sel_fg": "#102A43",
        "trough": "#DCE6F0",
        "tree_bg": "#FFFFFF",
        "tree_heading_bg": "#E4ECF2",
        "link": "#2B6CB0",
        "warn": "#B7791F",
        "success": "#2F855A",
    },
    "暮紫星塵（Modern Purple）": {
        "key": "modern_purple",
        "is_dark": True,
        "bg": "#14121F",
        "card": "#1F1C30",
        "card_alt": "#191627",
        "input_bg": "#171424",
        "fg": "#F3F0FF",
        "muted": "#A49EC0",
        "border": "#322C4D",
        "border_focus": "#A78BFA",
        "accent": "#8B5CF6",
        "accent_hover": "#7C3AED",
        "accent_pressed": "#6D28D9",
        "accent_fg": "#FFFFFF",
        "secondary_bg": "#28243D",
        "secondary_hover": "#353052",
        "secondary_fg": "#F3F0FF",
        "danger": "#E11D48",
        "danger_hover": "#BE123C",
        "danger_fg": "#FFFFFF",
        "tab_bg": "#1A1728",
        "tab_active_bg": "#1F1C30",
        "sel_bg": "#3A3160",
        "sel_fg": "#F3F0FF",
        "trough": "#242038",
        "tree_bg": "#171424",
        "tree_heading_bg": "#1F1C30",
        "link": "#A78BFA",
        "warn": "#FBBF24",
        "success": "#34D399",
    },
    "櫻霧粉霞 (Sakura Pink)": {
        "key": "sakura_pink",
        "is_dark": False,
        "bg": "#FDF5F7",
        "card": "#FFFFFF",
        "card_alt": "#F8E9EE",
        "input_bg": "#FFFFFF",
        "fg": "#3B1F2B",
        "muted": "#7D5A68",
        "border": "#E8CDD6",
        "border_focus": "#C94A78",
        "accent": "#C94A78",
        "accent_hover": "#B03965",
        "accent_pressed": "#962D54",
        "accent_fg": "#FFFFFF",
        "secondary_bg": "#F8E9EE",
        "secondary_hover": "#F1D7E0",
        "secondary_fg": "#3B1F2B",
        "danger": "#C81E3A",
        "danger_hover": "#A5162E",
        "danger_fg": "#FFFFFF",
        "tab_bg": "#F3DFE6",
        "tab_active_bg": "#FFFFFF",
        "sel_bg": "#F6D5E1",
        "sel_fg": "#3B1F2B",
        "trough": "#EFE0E6",
        "tree_bg": "#FFFFFF",
        "tree_heading_bg": "#F8E9EE",
        "link": "#B83B68",
        "warn": "#B45309",
        "success": "#15803D",
    },
}

_THEME_LEGACY_ALIASES: Dict[str, str] = {
    "macos 明亮白（macos light）": "明亮清新（Light Pro）",
    "極簡明亮（light pro）": "明亮清新（Light Pro）",
    "輕鬆明亮（light pro）": "明亮清新（Light Pro）",
    "專業暗黑（dark pro）": "沉穩黑曜（Dark Pro）",
    "極致暗黑（dark pro）": "沉穩黑曜（Dark Pro）",
    "舒適黑暗（dark pro）": "沉穩黑曜（Dark Pro）",
    "溫潤奶油（warm cream）": "焦糖奶霜（Warm Cream）",
    "自然大地（earth tone）": "森野大地（Earth Tone）",
    "海洋藍（ocean blue）": "湛藍海霧（Ocean Blue）",
    "質感海藍（ocean blue）": "湛藍海霧（Ocean Blue）",
    "悠閒海藍（ocean blue）": "湛藍海霧（Ocean Blue）",
    "質感暮紫（modern purple）": "暮紫星塵（Modern Purple）",
    "櫻霧粉霞（sakura pink）": "櫻霧粉霞 (Sakura Pink)",
    "sakura pink": "櫻霧粉霞 (Sakura Pink)",
    "sakura_pink": "櫻霧粉霞 (Sakura Pink)",
}

_CURRENT_THEME_NAME: str = DEFAULT_THEME_NAME
_ICON_PHOTO_CACHE: Optional[tk.PhotoImage] = None


def resolve_theme_name(name: Optional[str]) -> str:
    """將任意語系主題顯示名稱或內部鍵值對應至標準主題鍵名。"""
    s = str(name or "").strip()
    if s in THEME_PALETTES:
        return s
    try:
        from i18n import to_canonical_zh
        canon = to_canonical_zh(s)
        if canon in THEME_PALETTES:
            return canon
    except Exception:
        pass
    low = s.lower()
    if low in _THEME_LEGACY_ALIASES:
        return _THEME_LEGACY_ALIASES[low]
    for disp, pal in THEME_PALETTES.items():
        if pal["key"] == low or low in disp.lower():
            return disp
    return DEFAULT_THEME_NAME


def get_theme_display_name(name: Optional[str] = None) -> str:
    """依目前介面語系回傳對應的主題顯示名稱（維持內部主題鍵值不變）。"""
    canon = resolve_theme_name(name or _CURRENT_THEME_NAME)
    try:
        from i18n import tr_text
        return tr_text(canon)
    except Exception:
        return canon


def get_theme_palette(name: Optional[str] = None) -> Dict[str, Any]:
    return THEME_PALETTES[resolve_theme_name(name or _CURRENT_THEME_NAME)]


def apply_windows_titlebar_theme(win: tk.Misc, is_dark: bool) -> None:
    """在 Windows 10/11 上切換視窗原生標題列的深／淺色模式。"""
    if os.name != "nt":
        return
    try:
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        if not hwnd:
            hwnd = win.winfo_id()
        val = ctypes.c_int(1 if is_dark else 0)
        # DWMWA_USE_IMMERSIVE_DARK_MODE = 20 (Win11 / Win10 20H1+), fallback 19
        for attr in (20, 19):
            res = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_int(attr),
                ctypes.byref(val),
                ctypes.sizeof(val),
            )
            if res == 0:
                break
    except Exception:
        pass


def set_windows_app_user_model_id(app_id: str = "VTPulse.DesktopApp.1") -> None:
    """在建立視窗前設定 Windows AppUserModelID，確保桌面工作列獨立顯示 VTPulse 圖示而非 Python 圖示。"""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(str(app_id))
    except Exception:
        pass


_WIN32_ICON_APIS_BOUND = False


def _bind_win32_icon_apis() -> Tuple[Any, Optional[Any]]:
    """為 64 位元 Windows 嚴格宣告所有圖示相關 Win32 API 的 argtypes 與 restype。"""
    global _WIN32_ICON_APIS_BOUND
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    comctl32: Optional[Any] = None
    try:
        comctl32 = ctypes.windll.comctl32
    except Exception:
        comctl32 = None

    if not _WIN32_ICON_APIS_BOUND:
        lresult_t = ctypes.c_ssize_t
        user32.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.LoadImageW.restype = wintypes.HANDLE

        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND

        user32.GetParent.argtypes = [wintypes.HWND]
        user32.GetParent.restype = wintypes.HWND

        user32.SendMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.SendMessageW.restype = lresult_t

        user32.DestroyIcon.argtypes = [wintypes.HICON]
        user32.DestroyIcon.restype = wintypes.BOOL

        if hasattr(user32, "GetDpiForWindow"):
            user32.GetDpiForWindow.argtypes = [wintypes.HWND]
            user32.GetDpiForWindow.restype = wintypes.UINT
        if hasattr(user32, "GetSystemMetricsForDpi"):
            user32.GetSystemMetricsForDpi.argtypes = [ctypes.c_int, wintypes.UINT]
            user32.GetSystemMetricsForDpi.restype = ctypes.c_int

        if comctl32 is not None and hasattr(comctl32, "LoadIconWithScaleDown"):
            comctl32.LoadIconWithScaleDown.argtypes = [
                wintypes.HINSTANCE,
                wintypes.LPCWSTR,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.POINTER(wintypes.HICON),
            ]
            comctl32.LoadIconWithScaleDown.restype = ctypes.c_long

        _WIN32_ICON_APIS_BOUND = True
    return user32, comctl32


def _destroy_window_hicons(win: tk.Misc) -> None:
    """釋放掛載於視窗物件上的 Win32 HICON handle。"""
    handles = getattr(win, "_vtp_win32_hicons", None)
    if not handles:
        return
    setattr(win, "_vtp_win32_hicons", ())
    if os.name != "nt":
        return
    try:
        user32, _ = _bind_win32_icon_apis()
        for hicon in handles:
            if hicon:
                try:
                    user32.DestroyIcon(int(hicon))
                except Exception:
                    pass
    except Exception:
        pass


def _resolve_win32_top_hwnd(user32: Any, win: tk.Misc) -> int:
    """依序以 GetAncestor(GA_ROOT=2) -> GetParent -> winfo_id 取得頂層外框 HWND。"""
    raw_hwnd = int(win.winfo_id() or 0)
    if not raw_hwnd:
        return 0
    GA_ROOT = 2
    top_hwnd = int(user32.GetAncestor(raw_hwnd, GA_ROOT) or 0)
    if top_hwnd:
        return top_hwnd
    parent_hwnd = int(user32.GetParent(raw_hwnd) or 0)
    return parent_hwnd or raw_hwnd


def _load_win32_hicon(user32: Any, comctl32: Optional[Any], ico_path_str: str, width: int, height: int) -> int:
    """優先使用 comctl32.LoadIconWithScaleDown 載入原生高 DPI 圖示，不可用時退回 LoadImageW。"""
    from ctypes import wintypes

    if comctl32 is not None and hasattr(comctl32, "LoadIconWithScaleDown"):
        try:
            out_hicon = wintypes.HICON(0)
            hr = int(comctl32.LoadIconWithScaleDown(None, ico_path_str, int(width), int(height), ctypes.byref(out_hicon)))
            if hr == 0 and int(out_hicon.value or 0):
                return int(out_hicon.value)
        except Exception:
            pass
    # IMAGE_ICON=1, LR_LOADFROMFILE=0x0010
    return int(user32.LoadImageW(None, ico_path_str, 1, int(width), int(height), 0x0010) or 0)


def _apply_win32_multires_icon(win: tk.Misc, ico_path: Path) -> bool:
    """透過 Win32 高 DPI API 與 WM_SETICON 為頂層視窗套用清晰工作列（ICON_BIG）與標題列（ICON_SMALL）圖示。"""
    if os.name != "nt" or not ico_path.is_file():
        return False
    try:
        user32, comctl32 = _bind_win32_icon_apis()
        top_hwnd = _resolve_win32_top_hwnd(user32, win)
        if not top_hwnd:
            return False
        dpi = 96
        if hasattr(user32, "GetDpiForWindow"):
            try:
                dpi = int(user32.GetDpiForWindow(top_hwnd) or 96)
            except Exception:
                dpi = 96
        if hasattr(user32, "GetSystemMetricsForDpi"):
            big_px = int(user32.GetSystemMetricsForDpi(11, dpi) or 32)
            small_px = int(user32.GetSystemMetricsForDpi(49, dpi) or 16)
        else:
            big_px = int(user32.GetSystemMetrics(11) or 32)
            small_px = int(user32.GetSystemMetrics(49) or 16)

        ico_str = str(ico_path.resolve())
        h_big = _load_win32_hicon(user32, comctl32, ico_str, big_px, big_px)
        h_small = _load_win32_hicon(user32, comctl32, ico_str, small_px, small_px)
        if not h_big and not h_small:
            return False

        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1
        if h_big:
            user32.SendMessageW(top_hwnd, WM_SETICON, ICON_BIG, h_big)
        if h_small:
            user32.SendMessageW(top_hwnd, WM_SETICON, ICON_SMALL, h_small)

        # 替換並釋放舊 handle，新 handle 保存在視窗物件直到 <Destroy> 或下次替換
        _destroy_window_hicons(win)
        setattr(win, "_vtp_win32_hicons", (h_big, h_small))
        setattr(
            win,
            "_vtp_win32_icon_info",
            {
                "top_hwnd": top_hwnd,
                "dpi": dpi,
                "big_px": big_px,
                "small_px": small_px,
                "h_big": h_big,
                "h_small": h_small,
            },
        )
        if not getattr(win, "_vtp_win32_icon_destroy_bound", False):
            setattr(win, "_vtp_win32_icon_destroy_bound", True)

            def _on_destroy(event: Any = None, target: tk.Misc = win) -> None:
                if event is None or getattr(event, "widget", None) is target:
                    _destroy_window_hicons(target)

            try:
                win.bind("<Destroy>", _on_destroy, add="+")
            except Exception:
                pass
        return True
    except Exception:
        return False


def apply_window_icon(win: tk.Misc, project_root: Optional[Path] = None) -> None:
    """為主視窗或子視窗套用 VTPulse 高 DPI 多圖層程式圖示（Windows 優先原生 .ico，非 Windows 用 .png）。"""
    global _ICON_PHOTO_CACHE
    root_dir = Path(project_root) if project_root else Path(__file__).resolve().parent
    ico_path = root_dir / "assets" / "vtpulse.ico"
    png_path = root_dir / "assets" / "vtpulse.png"
    win_ico_applied = False
    try:
        if os.name == "nt" and ico_path.is_file() and hasattr(win, "iconbitmap"):
            win.iconbitmap(default=str(ico_path))
            win_ico_applied = True
            _apply_win32_multires_icon(win, ico_path)
            # 若於 deiconify() 隱藏期間套用，於首次 <Map> 與 after_idle 補送一次 WM_SETICON 避免被 Tk 預設圖示覆蓋
            if not getattr(win, "_vtp_win32_icon_map_bound", False):
                setattr(win, "_vtp_win32_icon_map_bound", True)

                def _reapply_after_map(event: Any = None, target: tk.Misc = win, p: Path = ico_path) -> None:
                    if event is not None and getattr(event, "widget", None) is not target:
                        return
                    try:
                        if target.winfo_exists():
                            _apply_win32_multires_icon(target, p)
                    except Exception:
                        pass

                try:
                    win.bind("<Map>", _reapply_after_map, add="+")
                except Exception:
                    pass
                try:
                    win.after_idle(lambda: _reapply_after_map(None))
                except Exception:
                    pass
    except Exception:
        pass
    if win_ico_applied:
        # Windows 已套用多解析度 .ico，避免再以單張 PNG iconphoto 覆蓋造成工作列拉糊
        return
    try:
        if png_path.is_file() and hasattr(win, "iconphoto"):
            if _ICON_PHOTO_CACHE is None:
                _ICON_PHOTO_CACHE = tk.PhotoImage(file=str(png_path))
            win.iconphoto(True, _ICON_PHOTO_CACHE)
    except Exception:
        pass


def _is_inside_card(widget: tk.Misc) -> bool:
    """判斷元件是否位於 LabelFrame（卡片容器）內部。"""
    cur = getattr(widget, "master", None)
    depth = 0
    while cur is not None and depth < 6:
        cls = cur.winfo_class()
        if cls in ("TLabelframe", "Labelframe"):
            return True
        cur = getattr(cur, "master", None)
        depth += 1
    return False


def style_tk_widget_tree(root: tk.Misc, palette: Dict[str, Any]) -> None:
    """遞迴為所有原生 tk.* 元件套用主題色票與現代 1px 細邊框。"""
    bg = palette["bg"]
    card = palette["card"]
    input_bg = palette["input_bg"]
    fg = palette["fg"]
    muted = palette["muted"]
    border = palette["border"]
    border_focus = palette["border_focus"]
    sel_bg = palette["sel_bg"]
    sel_fg = palette["sel_fg"]
    sec_bg = palette["secondary_bg"]
    sec_hover = palette["secondary_hover"]
    sec_fg = palette["secondary_fg"]

    def _walk(w: tk.Misc, inside_card: bool = False) -> None:
        try:
            cls = w.winfo_class()
        except Exception:
            return
        cur_style = ""
        if cls in ("TFrame", "TLabel", "TCheckbutton", "TRadiobutton"):
            try:
                cur_style = str(w.cget("style") or "")
            except Exception:
                cur_style = ""
        next_inside_card = (
            inside_card
            or (cls in ("TLabelframe", "Labelframe"))
            or (cls == "TFrame" and cur_style == "Card.TFrame")
        )
        try:
            if cls in ("Tk", "Toplevel"):
                w.configure(bg=bg)
                apply_windows_titlebar_theme(w, bool(palette["is_dark"]))
            elif cls == "Frame":
                w.configure(bg=card if inside_card else bg)
            elif cls == "Labelframe":
                w.configure(bg=card, fg=fg, highlightbackground=border, highlightthickness=1, bd=0)
            elif cls == "TFrame":
                if inside_card and cur_style in ("", "TFrame"):
                    w.configure(style="CardInner.TFrame")
            elif cls == "TCheckbutton":
                if inside_card and cur_style in ("", "TCheckbutton"):
                    w.configure(style="Card.TCheckbutton")
            elif cls == "TRadiobutton":
                if inside_card and cur_style in ("", "TRadiobutton"):
                    w.configure(style="Card.TRadiobutton")
            elif cls == "Label":
                # 保留明確標記的狀態範例色塊（如表格批次狀態圖例）不覆寫底色與字色
                if getattr(w, "_vtp_keep_colors", False):
                    pass
                else:
                    cur_fg = str(w.cget("fg") or "").lower()
                    # 保留語意化高警示色彩（例如紅字錯誤／亮橘警告／綠字成功），其餘統一套主題色
                    keep_semantic = cur_fg in (
                        "#b91c1c", "#dc2626", "#ef4444", "#c0392b", "#d97706", "#b45309",
                        "#15803d", "#16a34a", "#059669", "#1769aa", "red", "green",
                    )
                    target_bg = card if inside_card else bg
                    if keep_semantic:
                        w.configure(bg=target_bg)
                    elif cur_fg in ("#555", "#555555", "#666", "#666666", "#777", "#777777", "gray", "grey"):
                        w.configure(bg=target_bg, fg=muted)
                    else:
                        w.configure(bg=target_bg, fg=fg)
            elif cls == "Text":
                w.configure(
                    bg=input_bg,
                    fg=fg,
                    insertbackground=fg,
                    selectbackground=sel_bg,
                    selectforeground=sel_fg,
                    relief="flat",
                    bd=0,
                    highlightthickness=1,
                    highlightbackground=border,
                    highlightcolor=border_focus,
                    padx=6,
                    pady=4,
                )
            elif cls == "Listbox":
                w.configure(
                    bg=input_bg,
                    fg=fg,
                    selectbackground=sel_bg,
                    selectforeground=sel_fg,
                    relief="flat",
                    bd=0,
                    highlightthickness=1,
                    highlightbackground=border,
                    highlightcolor=border_focus,
                    activestyle="none",
                )
            elif cls == "Entry":
                w.configure(
                    bg=input_bg,
                    fg=fg,
                    insertbackground=fg,
                    selectbackground=sel_bg,
                    selectforeground=sel_fg,
                    relief="flat",
                    bd=0,
                    highlightthickness=1,
                    highlightbackground=border,
                    highlightcolor=border_focus,
                )
            elif cls == "Canvas":
                if getattr(w, "_vtp_keep_colors", False):
                    pass
                else:
                    # 保留自訂色塊按鈕或進度條以外的捲動容器背景（動態涵蓋所有已註冊主題色票，含櫻霧粉霞與明亮清新）
                    cur_bg = str(w.cget("bg") or "").lower()
                    known_canvas_bgs = {
                        "systembuttonface", "#f0f0f0", "#f5f5f7", "#18181b", "#faf7f2",
                        "#f2f4f0", "#f0f4f8", "#14121f", "#fdf5f7", "#f8fafc", "white", "#ffffff",
                    }
                    for _p in THEME_PALETTES.values():
                        for _k in ("bg", "card"):
                            _v = str(_p.get(_k) or "").lower()
                            if _v:
                                known_canvas_bgs.add(_v)
                    if cur_bg in known_canvas_bgs:
                        w.configure(bg=card if inside_card else bg, highlightthickness=0)
            elif cls == "Button":
                # 保留明確標記的自訂色票按鈕（如快速選色色塊）不被主題重繪洗成單一灰底
                if getattr(w, "_vtp_keep_colors", False):
                    pass
                else:
                    w.configure(
                        bg=sec_bg,
                        fg=sec_fg,
                        activebackground=sec_hover,
                        activeforeground=sec_fg,
                        relief="flat",
                        bd=0,
                        highlightthickness=1,
                        highlightbackground=border,
                        padx=10,
                        pady=4,
                    )
            elif cls in ("Checkbutton", "Radiobutton"):
                target_bg = card if inside_card else bg
                w.configure(
                    bg=target_bg,
                    fg=fg,
                    activebackground=target_bg,
                    activeforeground=fg,
                    selectcolor=input_bg,
                )
            elif cls == "TLabel":
                if inside_card:
                    if cur_style in ("", "TLabel"):
                        w.configure(style="Card.TLabel")
                    elif cur_style == "Muted.TLabel":
                        w.configure(style="CardMuted.TLabel")
                    elif cur_style == "SectionTitle.TLabel":
                        w.configure(style="CardSectionTitle.TLabel")
                    elif cur_style == "Accent.TLabel":
                        w.configure(style="CardAccent.TLabel")
                cur_fg = str(w.cget("foreground") or "").lower()
                if cur_fg in ("#555", "#555555", "#666", "#666666", "#777", "#777777", "#888", "gray", "grey"):
                    w.configure(foreground=muted, font=FONT_MUTED)
                elif cur_fg in ("#1769aa", "#0066cc", "#1d4ed8"):
                    w.configure(foreground=palette["link"])
                elif cur_fg in ("#b45309", "#d97706", "#c2410c"):
                    w.configure(foreground=palette["warn"])
        except Exception:
            pass

        try:
            children = w.winfo_children()
        except Exception:
            return
        for child in children:
            _walk(child, next_inside_card)

    _walk(root, False)


def apply_theme(root: tk.Tk, theme_name: Optional[str] = None) -> Dict[str, Any]:
    """套用指定主題至整個應用程式（含 ttk.Style、Tkinter option_add、原生元件與標題列）。"""
    global _CURRENT_THEME_NAME
    resolved = resolve_theme_name(theme_name)
    _CURRENT_THEME_NAME = resolved
    p = THEME_PALETTES[resolved]

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass

    # 下拉選單與全域預設 option（讓 Combobox 展開清單、Menu 同步變色）
    try:
        root.option_add("*TCombobox*Listbox.background", p["input_bg"])
        root.option_add("*TCombobox*Listbox.foreground", p["fg"])
        root.option_add("*TCombobox*Listbox.selectBackground", p["sel_bg"])
        root.option_add("*TCombobox*Listbox.selectForeground", p["sel_fg"])
        root.option_add("*TCombobox*Listbox.font", FONT_BODY)
        root.option_add("*Menu.background", p["card"])
        root.option_add("*Menu.foreground", p["fg"])
        root.option_add("*Menu.activeBackground", p["accent"])
        root.option_add("*Menu.activeForeground", p["accent_fg"])
        root.option_add("*Menu.borderWidth", 1)
    except Exception:
        pass

    # 基底通用樣式
    style.configure(
        ".",
        background=p["bg"],
        foreground=p["fg"],
        font=FONT_BODY,
        bordercolor=p["border"],
        darkcolor=p["border"],
        lightcolor=p["border"],
        troughcolor=p["trough"],
        focuscolor=p["border_focus"],
    )

    # Frame 與卡片容器
    style.configure("TFrame", background=p["bg"])
    style.configure("Card.TFrame", background=p["card"], relief="flat", borderwidth=1)
    style.configure("CardInner.TFrame", background=p["card"], relief="flat", borderwidth=0)
    style.configure(
        "TLabelframe",
        background=p["card"],
        bordercolor=p["border"],
        lightcolor=p["border"],
        darkcolor=p["border"],
        borderwidth=1,
        relief="solid",
        padding=(12, 8),
    )
    style.configure(
        "TLabelframe.Label",
        background=p["card"],
        foreground=p["fg"],
        font=FONT_TITLE,
        padding=(4, 0),
    )

    # 字體階級 Label
    style.configure("TLabel", background=p["bg"], foreground=p["fg"], font=FONT_BODY)
    style.configure("Card.TLabel", background=p["card"], foreground=p["fg"], font=FONT_BODY)
    style.configure("SectionTitle.TLabel", background=p["bg"], foreground=p["fg"], font=FONT_TITLE)
    style.configure("CardSectionTitle.TLabel", background=p["card"], foreground=p["fg"], font=FONT_TITLE)
    style.configure("Muted.TLabel", background=p["bg"], foreground=p["muted"], font=FONT_MUTED)
    style.configure("CardMuted.TLabel", background=p["card"], foreground=p["muted"], font=FONT_MUTED)
    style.configure("Accent.TLabel", background=p["bg"], foreground=p["accent"], font=FONT_BODY_BOLD)
    style.configure("CardAccent.TLabel", background=p["card"], foreground=p["accent"], font=FONT_BODY_BOLD)

    # Notebook 分頁頁籤
    style.configure(
        "TNotebook",
        background=p["bg"],
        borderwidth=0,
        tabmargins=(4, 6, 4, 0),
    )
    style.configure(
        "TNotebook.Tab",
        background=p["tab_bg"],
        foreground=p["muted"],
        font=FONT_BODY,
        padding=(14, 7),
        borderwidth=1,
        lightcolor=p["border"],
        bordercolor=p["border"],
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", p["tab_active_bg"]), ("active", p["secondary_hover"])],
        foreground=[("selected", p["accent"]), ("active", p["fg"])],
        font=[("selected", FONT_BODY_BOLD)],
        expand=[("selected", (1, 1, 1, 0))],
    )

    # 按鈕分級：次要輔助按鈕（預設 TButton）
    style.configure(
        "TButton",
        background=p["secondary_bg"],
        foreground=p["secondary_fg"],
        bordercolor=p["border"],
        lightcolor=p["border"],
        darkcolor=p["border"],
        borderwidth=1,
        relief="solid",
        padding=(10, 5),
        font=FONT_BODY,
        anchor="center",
    )
    style.map(
        "TButton",
        background=[
            ("disabled", p["card_alt"]),
            ("pressed", p["border"]),
            ("active", p["secondary_hover"]),
        ],
        foreground=[
            ("disabled", p["muted"]),
            ("active", p["fg"]),
        ],
        bordercolor=[
            ("focus", p["border_focus"]),
            ("active", p["border_focus"]),
        ],
    )

    # 按鈕分級：主要執行按鈕（實心高對比強調色 + 粗體）
    style.configure(
        "Primary.TButton",
        background=p["accent"],
        foreground=p["accent_fg"],
        bordercolor=p["accent"],
        lightcolor=p["accent"],
        darkcolor=p["accent"],
        borderwidth=1,
        relief="flat",
        padding=(12, 6),
        font=FONT_BODY_BOLD,
        anchor="center",
    )
    style.map(
        "Primary.TButton",
        background=[
            ("disabled", p["border"]),
            ("pressed", p["accent_pressed"]),
            ("active", p["accent_hover"]),
        ],
        foreground=[
            ("disabled", p["muted"]),
            ("active", p["accent_fg"]),
        ],
    )

    # 精簡對齊按鈕（與 Combobox 同高，一般平穩框線與文字）
    style.configure(
        "Compact.TButton",
        background=p["secondary_bg"],
        foreground=p["secondary_fg"],
        bordercolor=p["border"],
        lightcolor=p["border"],
        darkcolor=p["border"],
        borderwidth=1,
        relief="solid",
        padding=(8, 3),
        font=FONT_BODY,
        anchor="center",
    )
    style.map(
        "Compact.TButton",
        background=[
            ("disabled", p["card_alt"]),
            ("pressed", p["border"]),
            ("active", p["secondary_hover"]),
        ],
        foreground=[
            ("disabled", p["muted"]),
            ("active", p["fg"]),
        ],
        bordercolor=[
            ("focus", p["border_focus"]),
            ("active", p["border_focus"]),
        ],
    )

    # 已解鎖拆歌專用醒目跳黃字按鈕（僅解鎖後套用，與 Combobox 同高）
    _warn_bg = "#451A03" if p.get("is_dark") else "#FEF3C7"
    _warn_hover = "#78350F" if p.get("is_dark") else "#FDE68A"
    _warn_fg = "#FBBF24" if p.get("is_dark") else "#B45309"
    _warn_bd = "#F59E0B" if p.get("is_dark") else "#D97706"
    style.configure(
        "UnlockActive.TButton",
        background=_warn_bg,
        foreground=_warn_fg,
        bordercolor=_warn_bd,
        lightcolor=_warn_bd,
        darkcolor=_warn_bd,
        borderwidth=1,
        relief="flat",
        padding=(8, 3),
        font=FONT_BODY_BOLD,
        anchor="center",
    )
    style.map(
        "UnlockActive.TButton",
        background=[("active", _warn_hover), ("pressed", _warn_hover)],
        foreground=[("active", _warn_fg)],
    )

    # 按鈕分級：警示／停止按鈕
    style.configure(
        "Danger.TButton",
        background=p["danger"],
        foreground=p["danger_fg"],
        bordercolor=p["danger"],
        borderwidth=1,
        relief="flat",
        padding=(10, 5),
        font=FONT_BODY_BOLD,
    )
    style.map(
        "Danger.TButton",
        background=[
            ("disabled", p["card_alt"]),
            ("active", p["danger_hover"]),
        ],
        foreground=[
            ("disabled", p["muted"]),
            ("active", p["danger_fg"]),
        ],
    )

    # 輸入框與下拉選單（1px 細邊框 + Focus 高亮邊框）
    style.configure(
        "TEntry",
        fieldbackground=p["input_bg"],
        foreground=p["fg"],
        insertcolor=p["fg"],
        bordercolor=p["border"],
        lightcolor=p["border"],
        darkcolor=p["border"],
        borderwidth=1,
        padding=(6, 4),
    )
    style.map(
        "TEntry",
        bordercolor=[("focus", p["border_focus"]), ("hover", p["border_focus"])],
        lightcolor=[("focus", p["border_focus"])],
        fieldbackground=[("disabled", p["card_alt"])],
    )

    style.configure(
        "TCombobox",
        fieldbackground=p["input_bg"],
        background=p["secondary_bg"],
        foreground=p["fg"],
        arrowcolor=p["muted"],
        bordercolor=p["border"],
        lightcolor=p["border"],
        darkcolor=p["border"],
        borderwidth=1,
        padding=(6, 4),
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", p["input_bg"]), ("disabled", p["card_alt"])],
        foreground=[("readonly", p["fg"]), ("disabled", p["muted"])],
        bordercolor=[("focus", p["border_focus"]), ("active", p["border_focus"])],
        arrowcolor=[("active", p["fg"]), ("disabled", p["muted"])],
    )

    style.configure(
        "TSpinbox",
        fieldbackground=p["input_bg"],
        background=p["secondary_bg"],
        foreground=p["fg"],
        arrowcolor=p["muted"],
        bordercolor=p["border"],
        padding=(4, 3),
    )

    # 勾選框與單選框
    style.configure(
        "TCheckbutton",
        background=p["bg"],
        foreground=p["fg"],
        indicatorcolor=p["input_bg"],
        indicatorrelief="solid",
        font=FONT_BODY,
        padding=(2, 2),
    )
    style.map(
        "TCheckbutton",
        indicatorcolor=[("selected", p["accent"]), ("active", p["secondary_hover"])],
        foreground=[("disabled", p["muted"])],
    )
    style.configure(
        "Card.TCheckbutton",
        background=p["card"],
        foreground=p["fg"],
        indicatorcolor=p["input_bg"],
        indicatorrelief="solid",
        font=FONT_BODY,
        padding=(2, 2),
    )
    style.map(
        "Card.TCheckbutton",
        indicatorcolor=[("selected", p["accent"]), ("active", p["secondary_hover"])],
        foreground=[("disabled", p["muted"])],
    )

    style.configure(
        "TRadiobutton",
        background=p["bg"],
        foreground=p["fg"],
        indicatorcolor=p["input_bg"],
        font=FONT_BODY,
        padding=(2, 2),
    )
    style.map(
        "TRadiobutton",
        indicatorcolor=[("selected", p["accent"])],
    )
    style.configure(
        "Card.TRadiobutton",
        background=p["card"],
        foreground=p["fg"],
        indicatorcolor=p["input_bg"],
        font=FONT_BODY,
        padding=(2, 2),
    )
    style.map(
        "Card.TRadiobutton",
        indicatorcolor=[("selected", p["accent"])],
    )

    # Treeview 清單元件
    style.configure(
        "Treeview",
        background=p["tree_bg"],
        fieldbackground=p["tree_bg"],
        foreground=p["fg"],
        bordercolor=p["border"],
        borderwidth=1,
        rowheight=26,
        font=FONT_BODY,
    )
    style.map(
        "Treeview",
        background=[("selected", p["sel_bg"])],
        foreground=[("selected", p["sel_fg"])],
    )
    style.configure(
        "Treeview.Heading",
        background=p["tree_heading_bg"],
        foreground=p["fg"],
        bordercolor=p["border"],
        relief="flat",
        font=FONT_BODY_BOLD,
        padding=(6, 5),
    )
    style.map(
        "Treeview.Heading",
        background=[("active", p["secondary_hover"])],
    )

    # 含列內小縮圖的歷史清單專屬 Treeview 樣式（rowheight=54，不影響其他分頁預設列高）
    style.configure(
        "MediaThumb.Treeview",
        background=p["tree_bg"],
        fieldbackground=p["tree_bg"],
        foreground=p["fg"],
        bordercolor=p["border"],
        borderwidth=1,
        rowheight=54,
        font=FONT_BODY,
    )
    style.map(
        "MediaThumb.Treeview",
        background=[("selected", p["sel_bg"])],
        foreground=[("selected", p["sel_fg"])],
    )
    style.configure(
        "MediaThumb.Treeview.Heading",
        background=p["tree_heading_bg"],
        foreground=p["fg"],
        bordercolor=p["border"],
        relief="flat",
        font=FONT_BODY_BOLD,
        padding=(6, 5),
    )
    style.map(
        "MediaThumb.Treeview.Heading",
        background=[("active", p["secondary_hover"])],
    )

    # 捲軸、進度條與分隔線
    style.configure(
        "TScrollbar",
        background=p["secondary_bg"],
        troughcolor=p["trough"],
        bordercolor=p["trough"],
        arrowcolor=p["muted"],
        relief="flat",
        width=12,
    )
    style.map(
        "TScrollbar",
        background=[("active", p["border_focus"]), ("pressed", p["accent"])],
    )

    style.configure(
        "TProgressbar",
        background=p["accent"],
        troughcolor=p["trough"],
        bordercolor=p["border"],
        lightcolor=p["accent"],
        darkcolor=p["accent"],
        thickness=10,
    )

    style.configure("TSeparator", background=p["border"])
    style.configure("TPanedwindow", background=p["bg"])

    # 同步所有原生 tk 元件與開啟中的子視窗
    style_tk_widget_tree(root, p)
    return p


def center_window_on_parent(win: tk.Toplevel, parent: Optional[tk.Misc] = None) -> None:
    """將子視窗／彈窗精準置中於主視窗或螢幕正中央（自動納入外框標題列高度，略過 tooltip overrideredirect）。"""
    try:
        if win.overrideredirect():
            return
        win.update_idletasks()
        work_left, work_top, work_right, work_bottom = get_screen_work_area(win)
        frame_w, frame_h = get_window_frame_extents(win)
        work_w = max(1, work_right - work_left)
        work_h = max(1, work_bottom - work_top)
        limit_w = max(1, min(int(work_w * 0.92), work_w - frame_w - 24))
        limit_h = max(1, min(int(work_h * 0.88), work_h - frame_h - 28))
        w = max(win.winfo_width(), win.winfo_reqwidth())
        h = max(win.winfo_height(), win.winfo_reqheight())
        w = min(w, limit_w)
        h = min(h, limit_h)
        if parent is not None and parent.winfo_exists() and parent.winfo_viewable():
            parent_bounds = (parent.winfo_rootx(), parent.winfo_rooty(), parent.winfo_width(), parent.winfo_height())
        else:
            parent_bounds = None
        w, h, px, py = calculate_centered_geometry(
            w,
            h,
            (work_left, work_top, work_right, work_bottom),
            parent_bounds,
            frame_extents=(frame_w, frame_h),
            bottom_margin=16,
        )
        win.geometry(f"{w}x{h}+{px}+{py}")
    except Exception:
        pass


def get_window_frame_extents(win: Optional[tk.Misc] = None) -> Tuple[int, int]:
    """估算視窗外框尺寸 (frame_w, frame_h)（含 Windows 標題列與邊框，與 Tk 邏輯像素基準一致）。"""
    _ = win
    if os.name == "nt":
        try:
            user32 = ctypes.windll.user32
            # SM_CYCAPTION=4, SM_CXSIZEFRAME=32, SM_CYSIZEFRAME=33, SM_CXPADDEDBORDER=92
            caption_h = int(user32.GetSystemMetrics(4) or 0)
            size_x = int(user32.GetSystemMetrics(32) or 0)
            size_y = int(user32.GetSystemMetrics(33) or 0)
            padded = int(user32.GetSystemMetrics(92) or 0)
            frame_w = 2 * (size_x + padded)
            frame_h = caption_h + 2 * (size_y + padded)
            return max(8, min(40, frame_w)), max(28, min(64, frame_h))
        except Exception:
            pass
    return 16, 38


def calculate_centered_geometry(
    width: int,
    height: int,
    work_area: Tuple[int, int, int, int],
    parent_bounds: Optional[Tuple[int, int, int, int]] = None,
    margin: int = 12,
    *,
    frame_extents: Tuple[int, int] = (0, 0),
    bottom_margin: Optional[int] = None,
) -> Tuple[int, int, int, int]:
    """Clamp requested client dimensions to the work area (accounting for outer frame) and center cleanly."""
    left, top, right, bottom = work_area
    frame_w = max(0, int(frame_extents[0]))
    frame_h = max(0, int(frame_extents[1]))
    b_margin = margin if bottom_margin is None else max(margin, int(bottom_margin))
    available_w = max(1, right - left - frame_w - margin * 2)
    available_h = max(1, bottom - top - frame_h - margin - b_margin)
    width = min(max(1, int(width)), available_w)
    height = min(max(1, int(height)), available_h)
    total_w = width + frame_w
    total_h = height + frame_h
    if parent_bounds is not None:
        parent_x, parent_y, parent_w, parent_h = parent_bounds
        x = parent_x + (parent_w - width) // 2
        y = parent_y + (parent_h - height) // 2
    else:
        x = left + (right - left - total_w) // 2
        y = top + (bottom - top - total_h) // 2
    x = max(left + margin, min(x, max(left + margin, right - total_w - margin)))
    y = max(top + margin, min(y, max(top + margin, bottom - total_h - b_margin)))
    return width, height, x, y


def calculate_main_window_geometry(
    work_area: Tuple[int, int, int, int],
    frame_extents: Tuple[int, int] = (16, 38),
) -> Tuple[int, int, int, int, int, int]:
    """依目前螢幕工作區與外框尺寸計算主視窗初始 (win_w, win_h, pos_x, pos_y, min_w, min_h)。"""
    work_left, work_top, work_right, work_bottom = work_area
    frame_w = max(0, int(frame_extents[0]))
    frame_h = max(0, int(frame_extents[1]))
    work_w = max(1, work_right - work_left)
    work_h = max(1, work_bottom - work_top)
    avail_w = max(1, work_w - frame_w - 32)
    avail_h = max(1, work_h - frame_h - 32)
    win_w = min(max(1120, int(work_w * 0.78)), max(800, avail_w))
    win_h = min(max(820, int(work_h * 0.84)), max(560, avail_h))
    win_w = min(win_w, max(1, work_w - frame_w - 24))
    win_h = min(win_h, max(1, work_h - frame_h - 24))
    total_w = win_w + frame_w
    total_h = win_h + frame_h
    pos_x = work_left + max(12, (work_w - total_w) // 2)
    pos_y = work_top + max(12, (work_h - total_h) // 2)
    pos_x = max(work_left + 12, min(pos_x, max(work_left + 12, work_right - total_w - 12)))
    pos_y = max(work_top + 12, min(pos_y, max(work_top + 12, work_bottom - total_h - 12)))
    min_w = min(920, max(760, avail_w))
    min_h = min(700, max(520, avail_h))
    return win_w, win_h, pos_x, pos_y, min_w, min_h


def get_screen_work_area(win: tk.Misc) -> Tuple[int, int, int, int]:
    """回傳視窗所在螢幕的工作區 (left, top, right, bottom)，排除 Windows 工作列。"""
    if os.name == "nt":
        class _RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_ulong),
                ("rcMonitor", _RECT),
                ("rcWork", _RECT),
                ("dwFlags", ctypes.c_ulong),
            ]

        user32 = ctypes.windll.user32
        try:
            hwnd = int(win.winfo_id() or 0) if win is not None else 0
            if hwnd:
                # MONITOR_DEFAULTTONEAREST = 2
                hmon = user32.MonitorFromWindow(ctypes.c_void_p(hwnd), ctypes.c_ulong(2))
                if hmon:
                    mi = _MONITORINFO()
                    mi.cbSize = ctypes.sizeof(_MONITORINFO)
                    if user32.GetMonitorInfoW(ctypes.c_void_p(hmon), ctypes.byref(mi)):
                        rc = mi.rcWork
                        if rc.right > rc.left and rc.bottom > rc.top:
                            return int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)
        except Exception:
            pass
        try:
            rect = _RECT()
            if user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                if rect.right > rect.left and rect.bottom > rect.top:
                    return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        except Exception:
            pass
    sw = int(win.winfo_screenwidth())
    sh = int(win.winfo_screenheight())
    return 0, 0, sw, max(480, sh - 48)


def create_scrollable_frame(parent: tk.Misc) -> Tuple[ttk.Frame, ttk.Frame, tk.Canvas, ttk.Scrollbar]:
    """Create a width-fitted Canvas viewport with a vertical scrollbar and scoped wheel bindings."""
    outer = ttk.Frame(parent)
    canvas = tk.Canvas(outer, highlightthickness=0, borderwidth=0)
    scrollbar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
    canvas.configure(yscrollcommand=scrollbar.set)
    canvas.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")
    content = ttk.Frame(canvas)
    window_id = canvas.create_window((0, 0), window=content, anchor="nw")
    content.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")), add="+")
    canvas.bind("<Configure>", lambda event: canvas.itemconfigure(window_id, width=event.width), add="+")
    bindings = []

    def _scroll(event: tk.Event) -> Optional[str]:
        try:
            if not canvas.winfo_exists():
                _unbind_wheel()
                return None
        except tk.TclError:
            _unbind_wheel()
            return None
        if getattr(event, "num", None) == 4:
            units = -3
        elif getattr(event, "num", None) == 5:
            units = 3
        else:
            units = int(-getattr(event, "delta", 0) / 120)
        if units:
            try:
                canvas.yview_scroll(units, "units")
            except tk.TclError:
                _unbind_wheel()
                return None
        return "break"

    def _bind_wheel(_event: Optional[tk.Event] = None) -> None:
        if bindings:
            return
        try:
            if not outer.winfo_exists() or not canvas.winfo_exists():
                return
            root = outer._root()
        except Exception:
            return
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            try:
                func_id = root.bind_all(sequence, _scroll, add="+")
                bindings.append((root, sequence, func_id))
            except tk.TclError:
                pass

    def _unbind_wheel(_event: Optional[tk.Event] = None) -> None:
        while bindings:
            root, sequence, func_id = bindings.pop()
            try:
                existing = root.tk.call("bind", "all", sequence)
                if existing and func_id in existing:
                    kept = [ln for ln in existing.splitlines() if func_id not in ln]
                    root.tk.call("bind", "all", sequence, "\n".join(kept))
                try:
                    root.deletecommand(func_id)
                except tk.TclError:
                    pass
            except Exception:
                pass

    outer.bind("<Enter>", _bind_wheel, add="+")
    outer.bind("<Leave>", _unbind_wheel, add="+")
    outer.bind("<Destroy>", lambda event: _unbind_wheel() if event.widget is outer else None, add="+")
    canvas.bind("<Destroy>", lambda _event: _unbind_wheel(), add="+")
    return outer, content, canvas, scrollbar


def create_scrollable_readonly_text(
    parent: tk.Misc,
    text: str,
    *,
    min_lines: int = 5,
    max_lines: int = 16,
    width: int = 76,
    wrap: str = "word",
    font: Any = FONT_BODY,
) -> Tuple[ttk.Frame, tk.Text, ttk.Scrollbar]:
    """建立含垂直捲軸、自動換行與元件區域滑鼠滾輪支援的唯讀 Text 清單容器（不綁全域 bind_all，無事件洩漏）。"""
    outer = ttk.Frame(parent)
    raw = str(text or "").rstrip("\r\n")
    est_lines = 0
    for ln in raw.splitlines() or [""]:
        est_lines += max(1, (len(ln) + max(1, width - 8) - 1) // max(1, width - 8))
    visible_lines = max(min_lines, min(max_lines, est_lines))

    txt = tk.Text(
        outer,
        width=width,
        height=visible_lines,
        wrap=wrap,
        font=font,
        relief="flat",
        borderwidth=1,
        highlightthickness=1,
    )
    sb = ttk.Scrollbar(outer, orient="vertical", command=txt.yview)
    txt.configure(yscrollcommand=sb.set)
    txt.pack(side="left", fill="both", expand=True)
    sb.pack(side="right", fill="y")

    txt.insert("1.0", raw)
    txt.configure(state="disabled")

    def _on_wheel(event: tk.Event) -> Optional[str]:
        try:
            if not txt.winfo_exists():
                return None
            if getattr(event, "num", None) == 4:
                units = -3
            elif getattr(event, "num", None) == 5:
                units = 3
            else:
                units = int(-getattr(event, "delta", 0) / 120)
            if units:
                txt.yview_scroll(units, "units")
        except tk.TclError:
            return None
        return "break"

    for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
        txt.bind(seq, _on_wheel, add="+")
    return outer, txt, sb


def style_toplevel_window(win: tk.Toplevel, project_root: Optional[Path] = None) -> None:
    """為新建立的子視窗套用目前主題配色、原生深淺標題列與 VTPulse 圖示。"""
    p = get_theme_palette()
    apply_window_icon(win, project_root)
    style_tk_widget_tree(win, p)
    try:
        win._vtp_styled = True
    except Exception:
        pass


_NATIVE_TOPLEVEL = tk.Toplevel
_TOPLEVEL_AUTO_PREPARE_INSTALLED = False


def install_toplevel_auto_prepare() -> None:
    """建立時立即隱藏輔助視窗，待呼叫端完成元件配置後一次量測、定位及顯示。"""
    global _TOPLEVEL_AUTO_PREPARE_INSTALLED
    if _TOPLEVEL_AUTO_PREPARE_INSTALLED:
        return

    class PreparedToplevel(_NATIVE_TOPLEVEL):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._vtp_explicit_geometry = False
            self._vtp_prepared = False
            try:
                super().withdraw()
            except Exception:
                pass
            try:
                self._vtp_prepare_id = self.after_idle(self._prepare_and_show)
            except Exception:
                self._vtp_prepare_id = None

        def geometry(self, newGeometry: Optional[str] = None) -> str:
            if newGeometry is not None:
                self._vtp_explicit_geometry = True
            return super().geometry(newGeometry)

        def _prepare_and_show(self) -> None:
            try:
                if not self.winfo_exists() or self.winfo_viewable() or getattr(self, "_vtp_manual_show", False):
                    return
                if not getattr(self, "_vtp_prepared", False):
                    if not getattr(self, "_vtp_styled", False):
                        try:
                            style_toplevel_window(self)
                        except Exception:
                            pass
                    if not getattr(self, "_vtp_i18n_applied", False):
                        try:
                            from i18n import apply_i18n_to_widget_tree
                            apply_i18n_to_widget_tree(self)
                            self._vtp_i18n_applied = True
                        except Exception:
                            pass
                    self.update_idletasks()
                    if not getattr(self, "_vtp_preserve_position", False) and not self.overrideredirect():
                        work_left, work_top, work_right, work_bottom = get_screen_work_area(self)
                        frame_w, frame_h = get_window_frame_extents(self)
                        work_w = max(1, work_right - work_left)
                        work_h = max(1, work_bottom - work_top)
                        limit_w = max(1, min(int(work_w * 0.90), work_w - frame_w - 24))
                        limit_h = max(1, min(int(work_h * 0.85), work_h - frame_h - 28))
                        w = max(self.winfo_reqwidth(), self.winfo_width())
                        h = max(self.winfo_reqheight(), self.winfo_height())
                        overflow = w > limit_w or h > limit_h
                        w = min(w, limit_w)
                        h = min(h, limit_h)
                        if overflow:
                            try:
                                self.resizable(True, True)
                                self.minsize(min(self.winfo_reqwidth(), w), min(self.winfo_reqheight(), h))
                            except Exception:
                                pass
                        parent = self.master
                        parent_bounds = (
                            (parent.winfo_rootx(), parent.winfo_rooty(), parent.winfo_width(), parent.winfo_height())
                            if (parent is not None and parent.winfo_exists() and parent.winfo_viewable())
                            else None
                        )
                        w, h, x, y = calculate_centered_geometry(
                            w,
                            h,
                            (work_left, work_top, work_right, work_bottom),
                            parent_bounds,
                            margin=12,
                            frame_extents=(frame_w, frame_h),
                            bottom_margin=16,
                        )
                        super().geometry(f"{w}x{h}+{x}+{y}")
                    self._vtp_prepared = True
                super().deiconify()
            except Exception:
                try:
                    super().deiconify()
                except Exception:
                    pass

    PreparedToplevel.__name__ = "Toplevel"
    tk.Toplevel = PreparedToplevel
    _TOPLEVEL_AUTO_PREPARE_INSTALLED = True


def bind_tree_standard_shortcuts(
    tree: ttk.Treeview,
    *,
    on_delete: Optional[Callable[[], Any]] = None,
    get_all_iids: Optional[Callable[[], Any]] = None,
) -> None:
    """為 ttk.Treeview 統一綁定標準全選（Ctrl+A／Ctrl+Shift+A）與刪除（Delete／BackSpace）快捷鍵。"""

    def _select_all(_event: Optional[tk.Event] = None) -> str:
        try:
            iids = tuple(get_all_iids()) if callable(get_all_iids) else tree.get_children()
            if iids:
                tree.selection_set(iids)
        except tk.TclError:
            pass
        return "break"

    tree.bind("<Control-a>", _select_all)
    tree.bind("<Control-A>", _select_all)

    if callable(on_delete):
        def _delete_sel(_event: Optional[tk.Event] = None) -> str:
            on_delete()
            return "break"

        tree.bind("<Delete>", _delete_sel)
        tree.bind("<BackSpace>", _delete_sel)


def ask_unsaved_changes_three_way(
    parent: tk.Misc,
    *,
    title: Optional[str] = None,
    message: Optional[str] = None,
) -> Optional[bool]:
    """
    全站統一三鍵未儲存關閉防呆（messagebox.askyesnocancel）：
    - True ：儲存／套用變更並繼續關閉／切換
    - False：放棄變更並關閉／切換
    - None ：取消，留在目前視窗
    """
    from tkinter import messagebox as _mb
    from i18n import t as _t

    eff_title = title if title is not None else _t("dialog.unsaved_title")
    eff_msg = message if message is not None else _t("dialog.unsaved_three_way_msg")
    return _mb.askyesnocancel(eff_title, eff_msg, parent=parent)


_IGNORED_DROP_SUFFIXES = (".part", ".ytdl")
_BAK_SRT_RE = re.compile(r"\.bak\d*\.srt$", re.IGNORECASE)


def is_ignored_drop_file(path: Path) -> bool:
    """過濾未完成暫存檔（.part／.ytdl）、字幕自動備份檔（.bak.srt／.bak2.srt）與隱藏點檔。"""
    name = path.name
    if not name or name.startswith("."):
        return True
    low = name.casefold()
    if low.endswith(_IGNORED_DROP_SUFFIXES) or ".part." in low or ".ytdl." in low:
        return True
    if _BAK_SRT_RE.search(low):
        return True
    return False


def collect_droppable_paths(
    raw_paths: Sequence[Any],
    allowed_exts: Optional[AbstractSet[str]] = None,
    *,
    expand_dirs: bool = True,
) -> Tuple[List[Path], int]:
    """
    將拖曳或選取的混合檔案／資料夾展開並過濾：
    - 自動略過 .part、.ytdl、.bak.srt（含 .bak2.srt 等）與隱藏檔。
    - 支援檔案與資料夾混合輸入（展開資料夾第一層合法檔案，排序去重）。
    回傳：(有效檔案清單, 被過濾／略過數)。
    """
    norm_exts = {str(e).lower() for e in allowed_exts} if allowed_exts is not None else None
    valid: List[Path] = []
    seen: set[str] = set()
    skipped = 0

    def _accept_file(cand: Path) -> None:
        nonlocal skipped
        if is_ignored_drop_file(cand):
            skipped += 1
            return
        if norm_exts is not None and cand.suffix.lower() not in norm_exts:
            skipped += 1
            return
        try:
            resolved = cand.resolve()
        except OSError:
            resolved = cand
        key = os.path.normcase(str(resolved)).casefold()
        if key in seen:
            return
        seen.add(key)
        valid.append(resolved)

    for raw in raw_paths or ():
        if raw is None:
            continue
        raw_s = str(raw).strip()
        if not raw_s:
            continue
        p = Path(raw_s)
        try:
            if p.is_dir():
                if not expand_dirs:
                    skipped += 1
                    continue
                try:
                    children = sorted(p.iterdir(), key=lambda c: c.name.casefold())
                except OSError:
                    skipped += 1
                    continue
                for child in children:
                    if child.is_file():
                        _accept_file(child)
                    elif child.is_dir():
                        skipped += 1
            elif p.is_file():
                _accept_file(p)
            else:
                skipped += 1
        except OSError:
            skipped += 1

    return valid, skipped


_ACTIVE_WIN32_DND_HOOKS: Dict[int, Dict[str, Any]] = {}


def uninstall_external_file_drop(window: tk.Misc) -> None:
    """安全卸載指定視窗的原生 Windows 檔案拖曳掛鉤並取消輪詢計時器。"""
    state = getattr(window, "_vtp_win32_dnd_state", None)
    if not isinstance(state, dict):
        return
    restore_fn = state.get("restore")
    if callable(restore_fn):
        try:
            restore_fn()
        except Exception:
            pass
    after_id = state.get("poll_after_id")
    state["poll_after_id"] = None
    if after_id:
        try:
            window.after_cancel(after_id)
        except Exception:
            pass


def _install_win32_wm_dropfiles(
    window: tk.Misc,
    on_drop: Callable[[List[Path], Optional[Tuple[int, int]]], None],
    *,
    on_error: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """
    於 Windows 上以純標準庫 ctypes 掛鉤原生 WM_DROPFILES（免安裝 tkinterdnd2／windnd）：
    - _wndproc 內嚴禁呼叫任何 Tkinter／Tcl 方法（避免於 Tk mainloop DispatchMessageW 期間觸發
      PyEval_RestoreThread GIL／Tcl 重入閃退），僅將解析後的路徑推入 SimpleQueue。
    - 主執行緒透過 window.after(...) 輪詢佇列並經 after(0, ...) 安全派送，且全程包覆 try...except。
    - 模組級 _ACTIVE_WIN32_DND_HOOKS 強參考保留 WNDPROC 回呼不被 GC 回收，於 WM_DESTROY／<Destroy>
      或異常時自動安全還原原 WndProc。
    """
    if os.name != "nt":
        return False, "non_windows"

    try:
        if not window.winfo_exists():
            return False, "window_destroyed"
    except Exception:
        return False, "window_destroyed"

    existing = getattr(window, "_vtp_win32_dnd_state", None)
    if isinstance(existing, dict) and not existing.get("restored"):
        existing["on_drop"] = on_drop
        if on_error is not None:
            existing["on_error"] = on_error
        return True, "win32_wm_dropfiles"

    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)

        user32.GetParent.argtypes = [wintypes.HWND]
        user32.GetParent.restype = wintypes.HWND

        raw_id = int(window.winfo_id())
        if raw_id <= 0:
            return False, "invalid_hwnd"
        parent_id = int(user32.GetParent(raw_id) or 0)
        hwnd = parent_id if parent_id > 0 else raw_id

        WM_DROPFILES = 0x0233
        WM_DESTROY = 0x0002
        WM_COPYDATA = 0x004A
        WM_COPYGLOBALDATA = 0x0049
        MSGFLT_ALLOW = 1
        GWLP_WNDPROC = -4

        is_64bit = ctypes.sizeof(ctypes.c_void_p) == 8
        LRESULT = ctypes.c_ssize_t
        WPARAM = ctypes.c_size_t
        LPARAM = ctypes.c_ssize_t
        WNDPROC_TYPE = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

        set_wndproc = user32.SetWindowLongPtrW if is_64bit else user32.SetWindowLongW
        set_wndproc.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        set_wndproc.restype = ctypes.c_void_p

        call_wndproc = user32.CallWindowProcW
        call_wndproc.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
        call_wndproc.restype = LRESULT

        user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        user32.ClientToScreen.restype = wintypes.BOOL

        shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
        shell32.DragAcceptFiles.restype = None

        shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        shell32.DragQueryFileW.restype = wintypes.UINT

        shell32.DragQueryPoint.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.POINT)]
        shell32.DragQueryPoint.restype = wintypes.BOOL

        shell32.DragFinish.argtypes = [ctypes.c_void_p]
        shell32.DragFinish.restype = None

        # 允許檔案總管跨權限邊界送出拖曳訊息（Win7+ UIPI，失敗時靜默忽略）
        try:
            change_filter = getattr(user32, "ChangeWindowMessageFilterEx", None)
            if change_filter is not None:
                change_filter.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.DWORD, ctypes.c_void_p]
                change_filter.restype = wintypes.BOOL
                for allowed_msg in (WM_DROPFILES, WM_COPYDATA, WM_COPYGLOBALDATA):
                    change_filter(hwnd, allowed_msg, MSGFLT_ALLOW, None)
        except Exception:
            pass

        shell32.DragAcceptFiles(hwnd, True)

        drop_queue: "queue.SimpleQueue[Tuple[List[Path], Optional[Tuple[int, int]]]]" = queue.SimpleQueue()
        error_queue: "queue.SimpleQueue[str]" = queue.SimpleQueue()
        state: Dict[str, Any] = {
            "hwnd": hwnd,
            "orig": None,
            "cb": None,
            "restored": False,
            "on_drop": on_drop,
            "on_error": on_error,
            "drop_queue": drop_queue,
            "error_queue": error_queue,
            "poll_after_id": None,
            "user32": user32,
            "shell32": shell32,
        }

        def _restore_hook() -> None:
            if state["restored"]:
                return
            state["restored"] = True
            orig_ptr = state.get("orig")
            if orig_ptr:
                try:
                    set_wndproc(hwnd, GWLP_WNDPROC, orig_ptr)
                except Exception:
                    pass
            try:
                shell32.DragAcceptFiles(hwnd, False)
            except Exception:
                pass
            _ACTIVE_WIN32_DND_HOOKS.pop(hwnd, None)

        def _wndproc(h_wnd: Any, msg: int, wparam: int, lparam: int) -> int:
            # 嚴格禁止在此函式內呼叫任何 Tkinter／Tcl API（避免 GIL／Tcl 重入崩潰），且絕不讓例外逃出
            try:
                if msg == WM_DROPFILES:
                    if state["restored"]:
                        return 0
                    hdrop = ctypes.c_void_p(wparam)
                    dropped: List[Path] = []
                    drop_pt: Optional[Tuple[int, int]] = None
                    try:
                        count = int(shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0))
                        for i in range(max(0, count)):
                            needed = int(shell32.DragQueryFileW(hdrop, i, None, 0))
                            if needed <= 0:
                                continue
                            buf = ctypes.create_unicode_buffer(needed + 2)
                            got = int(shell32.DragQueryFileW(hdrop, i, buf, needed + 2))
                            if got > 0 and buf.value:
                                dropped.append(Path(buf.value))
                        pt = wintypes.POINT()
                        if shell32.DragQueryPoint(hdrop, ctypes.byref(pt)):
                            user32.ClientToScreen(h_wnd, ctypes.byref(pt))
                            drop_pt = (int(pt.x), int(pt.y))
                    except Exception as exc:
                        try:
                            error_queue.put(str(exc))
                        except Exception:
                            pass
                        _restore_hook()
                    finally:
                        try:
                            shell32.DragFinish(hdrop)
                        except Exception:
                            pass
                    if dropped and not state["restored"]:
                        try:
                            drop_queue.put((dropped, drop_pt))
                        except Exception:
                            pass
                    return 0

                orig_ptr = state.get("orig")
                if msg == WM_DESTROY:
                    _restore_hook()
                if orig_ptr:
                    return int(call_wndproc(orig_ptr, h_wnd, msg, wparam, lparam))
                return 0
            except Exception as exc:
                try:
                    error_queue.put(str(exc))
                except Exception:
                    pass
                _restore_hook()
                try:
                    orig_ptr = state.get("orig")
                    if orig_ptr:
                        return int(call_wndproc(orig_ptr, h_wnd, msg, wparam, lparam))
                except Exception:
                    pass
                return 0

        cb_obj = WNDPROC_TYPE(_wndproc)
        state["cb"] = cb_obj
        state["restore"] = _restore_hook
        _ACTIVE_WIN32_DND_HOOKS[hwnd] = state

        orig_proc = set_wndproc(hwnd, GWLP_WNDPROC, ctypes.cast(cb_obj, ctypes.c_void_p))
        if not orig_proc:
            _ACTIVE_WIN32_DND_HOOKS.pop(hwnd, None)
            try:
                shell32.DragAcceptFiles(hwnd, False)
            except Exception:
                pass
            return False, "set_wndproc_failed"

        state["orig"] = orig_proc
        setattr(window, "_vtp_win32_dnd_state", state)

        def _safe_invoke_drop(paths_batch: List[Path], loc: Optional[Tuple[int, int]]) -> None:
            if state["restored"]:
                return
            try:
                if not window.winfo_exists():
                    _restore_hook()
                    return
            except Exception:
                _restore_hook()
                return
            cb_fn = state.get("on_drop")
            if not callable(cb_fn):
                return
            try:
                cb_fn(paths_batch, loc)
            except Exception as exc:
                err_fn = state.get("on_error")
                if callable(err_fn):
                    try:
                        err_fn(str(exc))
                    except Exception:
                        pass

        def _poll_drop_queue() -> None:
            state["poll_after_id"] = None
            try:
                if not window.winfo_exists():
                    _restore_hook()
                    return
            except Exception:
                _restore_hook()
                return

            while True:
                try:
                    err_msg = error_queue.get_nowait()
                except queue.Empty:
                    break
                err_fn = state.get("on_error")
                if callable(err_fn):
                    try:
                        err_fn(err_msg)
                    except Exception:
                        pass

            if state["restored"]:
                return

            while True:
                try:
                    dropped_paths, drop_loc = drop_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    window.after(0, lambda p=dropped_paths, loc=drop_loc: _safe_invoke_drop(p, loc))
                except Exception as exc:
                    try:
                        drop_queue.put((dropped_paths, drop_loc))
                    except Exception:
                        pass
                    err_fn = state.get("on_error")
                    if callable(err_fn):
                        try:
                            err_fn(f"dispatch_schedule_failed: {exc}")
                        except Exception:
                            pass
                    break

            if not state["restored"]:
                try:
                    if window.winfo_exists():
                        state["poll_after_id"] = window.after(60, _poll_drop_queue)
                except Exception:
                    _restore_hook()

        state["poll_after_id"] = window.after(60, _poll_drop_queue)

        def _on_destroy(event: Any) -> None:
            if getattr(event, "widget", None) is window:
                uninstall_external_file_drop(window)

        try:
            window.bind("<Destroy>", _on_destroy, add="+")
        except Exception:
            pass
        return True, "win32_wm_dropfiles"
    except Exception as exc:
        return False, f"win32_hook_error:{exc}"


def install_external_file_drop(
    window: tk.Misc,
    on_drop: Callable[[List[Path], Optional[Tuple[int, int]]], None],
    *,
    fallback_widgets: Optional[Sequence[tk.Misc]] = None,
    on_error: Optional[Callable[[str], None]] = None,
) -> Tuple[bool, str]:
    """
    為 Tkinter 視窗安裝外部檔案總管拖曳支援：
    1. Windows 優先採用零依賴原生 WM_DROPFILES（純佇列非重入派送，支援多檔與資料夾混合拖曳）。
    2. 其他平台或原生掛鉤失敗時，若元件具備 tkinterdnd2 介面則自動降級綁定。
    3. 均不可用時回傳 (False, reason) 供呼叫端記錄溫和提示並維持按鈕備援。
    """
    try:
        if not window.winfo_exists():
            return False, "window_destroyed"
    except Exception:
        return False, "window_destroyed"

    reason = "tkinterdnd2_unavailable"
    if os.name == "nt":
        ok, reason = _install_win32_wm_dropfiles(window, on_drop, on_error=on_error)
        if ok:
            return True, reason

    targets: List[tk.Misc] = list(fallback_widgets or [])
    if window not in targets:
        targets.insert(0, window)

    bound_any = False
    for w in targets:
        if w is None or not hasattr(w, "drop_target_register") or not hasattr(w, "dnd_bind"):
            continue
        try:
            if not w.winfo_exists():
                continue
            w.drop_target_register("DND_Files")  # type: ignore[attr-defined]

            def _on_tkdnd(event: Any, _w: tk.Misc = w) -> None:
                try:
                    raw = getattr(event, "data", "") or ""
                    try:
                        parts = list(_w.tk.splitlist(raw))
                    except Exception:
                        parts = [raw]
                    paths = [Path(p) for p in parts if str(p).strip()]
                    if not paths:
                        return

                    def _run_cb(p: List[Path] = paths) -> None:
                        try:
                            if not window.winfo_exists():
                                return
                            on_drop(p, None)
                        except Exception as exc:
                            if callable(on_error):
                                try:
                                    on_error(str(exc))
                                except Exception:
                                    pass

                    window.after(0, _run_cb)
                except Exception as exc:
                    if callable(on_error):
                        try:
                            on_error(str(exc))
                        except Exception:
                            pass

            w.dnd_bind("<<Drop>>", _on_tkdnd)  # type: ignore[attr-defined]
            bound_any = True
        except Exception:
            continue
    if bound_any:
        return True, "tkinterdnd2"
    return False, "tkinterdnd2_unavailable" if os.name != "nt" else reason

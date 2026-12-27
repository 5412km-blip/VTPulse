"""剪裁視窗快捷鍵方案（DaVinci Resolve / Premiere Pro / Final Cut Pro / 剪映 CapCut / 自訂）與 Windows 輸入法防卡住模組"""

from __future__ import annotations

import ctypes
import os
from typing import Dict, List, Optional, Tuple


# 動作定義：(action_id, 顯示名稱, 是否支援 Shift 5倍速微調)
TRIM_ACTIONS: List[Tuple[str, str, bool]] = [
    ("play_pause", "播放 / 暫停", False),
    ("play_pause_alt", "播放 / 暫停（備用）", False),
    ("mark_in", "設目前游標為起點 (In)", False),
    ("mark_out", "設目前游標為終點 (Out)", False),
    ("seek_back", "游標往回 1 秒（+Shift 5秒）", True),
    ("seek_fwd", "游標前進 1 秒（+Shift 5秒）", True),
    ("start_back", "起點往回 1 秒（+Shift 5秒）", True),
    ("start_fwd", "起點前進 1 秒（+Shift 5秒）", True),
    ("end_back", "終點往回 1 秒（+Shift 5秒）", True),
    ("end_fwd", "終點前進 1 秒（+Shift 5秒）", True),
    ("preview_head", "試看開頭前 5 秒", False),
    ("preview_tail", "試看結尾後 5 秒", False),
    ("jump_start", "游標跳至起點", False),
    ("jump_end", "游標跳至終點", False),
    ("apply", "套用回清單", False),
]

SHIFT_BOOST_ACTIONS = {act for act, _lbl, boost in TRIM_ACTIONS if boost}

PRESET_DAVINCI = "DaVinci Resolve（達芬奇）"
PRESET_PREMIERE = "Premiere Pro（PR）"
PRESET_FCP = "Final Cut Pro（FCP）"
PRESET_CAPCUT = "剪映（CapCut）"
PRESET_CUSTOM = "自訂（Custom）"

SHORTCUT_PRESETS: Dict[str, Dict[str, str]] = {
    PRESET_DAVINCI: {
        "play_pause": "Space",
        "play_pause_alt": "K",
        "mark_in": "I",
        "mark_out": "O",
        "seek_back": "Left",
        "seek_fwd": "Right",
        "start_back": "[",
        "start_fwd": "]",
        "end_back": ",",
        "end_fwd": ".",
        "preview_head": "J",
        "preview_tail": "L",
        "jump_start": "Shift+I",
        "jump_end": "Shift+O",
        "apply": "Ctrl+S",
    },
    PRESET_PREMIERE: {
        "play_pause": "Space",
        "play_pause_alt": "K",
        "mark_in": "I",
        "mark_out": "O",
        "seek_back": "Left",
        "seek_fwd": "Right",
        "start_back": "Q",
        "start_fwd": "W",
        "end_back": ",",
        "end_fwd": ".",
        "preview_head": "J",
        "preview_tail": "L",
        "jump_start": "Home",
        "jump_end": "End",
        "apply": "Ctrl+S",
    },
    PRESET_FCP: {
        "play_pause": "Space",
        "play_pause_alt": "K",
        "mark_in": "I",
        "mark_out": "O",
        "seek_back": "Left",
        "seek_fwd": "Right",
        "start_back": ",",
        "start_fwd": ".",
        "end_back": "[",
        "end_fwd": "]",
        "preview_head": "J",
        "preview_tail": "L",
        "jump_start": "Shift+I",
        "jump_end": "Shift+O",
        "apply": "Ctrl+S",
    },
    PRESET_CAPCUT: {
        "play_pause": "Space",
        "play_pause_alt": "K",
        "mark_in": "Q",
        "mark_out": "W",
        "seek_back": "Left",
        "seek_fwd": "Right",
        "start_back": "[",
        "start_fwd": "]",
        "end_back": ",",
        "end_fwd": ".",
        "preview_head": "J",
        "preview_tail": "L",
        "jump_start": "Up",
        "jump_end": "Down",
        "apply": "Ctrl+S",
    },
}

ALL_PRESET_NAMES: List[str] = [
    PRESET_DAVINCI,
    PRESET_PREMIERE,
    PRESET_FCP,
    PRESET_CAPCUT,
    PRESET_CUSTOM,
]


# Windows 實體鍵盤 Virtual-Key Code 對照表（完全不受中文注音／倉頡輸入法影響）
_WIN_VK_TO_KEY: Dict[int, str] = {
    8: "BackSpace",
    9: "Tab",
    13: "Enter",
    27: "Esc",
    32: "Space",
    33: "PageUp",
    34: "PageDown",
    35: "End",
    36: "Home",
    37: "Left",
    38: "Up",
    39: "Right",
    40: "Down",
    45: "Insert",
    46: "Delete",
    186: ";",
    187: "=",
    188: ",",
    189: "-",
    190: ".",
    191: "/",
    192: "`",
    219: "[",
    220: "\\",
    221: "]",
    222: "'",
}
for _code in range(65, 91):
    _WIN_VK_TO_KEY[_code] = chr(_code)  # A-Z
for _code in range(48, 58):
    _WIN_VK_TO_KEY[_code] = chr(_code)  # 0-9
for _f in range(1, 13):
    _WIN_VK_TO_KEY[111 + _f] = f"F{_f}"  # F1-F12

_MODIFIER_KEYSYMS = {
    "Shift_L", "Shift_R", "Control_L", "Control_R",
    "Alt_L", "Alt_R", "Super_L", "Super_R", "Meta_L", "Meta_R",
    "Caps_Lock", "Num_Lock", "Scroll_Lock",
}

_KEYSYM_TO_KEY: Dict[str, str] = {
    "space": "Space",
    "Return": "Enter",
    "KP_Enter": "Enter",
    "Escape": "Esc",
    "BackSpace": "BackSpace",
    "Delete": "Delete",
    "Tab": "Tab",
    "Left": "Left",
    "Right": "Right",
    "Up": "Up",
    "Down": "Down",
    "Home": "Home",
    "End": "End",
    "Prior": "PageUp",
    "Next": "PageDown",
    "Insert": "Insert",
    "bracketleft": "[",
    "braceleft": "[",
    "bracketright": "]",
    "braceright": "]",
    "comma": ",",
    "less": ",",
    "period": ".",
    "greater": ".",
    "slash": "/",
    "question": "/",
    "semicolon": ";",
    "colon": ";",
    "apostrophe": "'",
    "quotedbl": "'",
    "minus": "-",
    "underscore": "-",
    "equal": "=",
    "plus": "=",
    "grave": "`",
    "asciitilde": "`",
    "backslash": "\\",
    "bar": "\\",
}


def get_effective_keymap(preset_name: str, custom_map: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """回傳指定方案的有效快捷鍵對照表（缺項自動以達芬奇預設補齊）"""
    base = dict(SHORTCUT_PRESETS.get(preset_name, SHORTCUT_PRESETS[PRESET_DAVINCI]))
    if preset_name == PRESET_CUSTOM and custom_map:
        for act, _lbl, _boost in TRIM_ACTIONS:
            val = str(custom_map.get(act, "")).strip()
            if val:
                base[act] = val
    return base


def normalize_event_to_combo(event: object) -> Optional[str]:
    """將 Tkinter KeyPress 事件轉為與輸入法無關的標準快捷鍵字串（如 'I', 'Shift+Left', 'Ctrl+S'）"""
    keysym = str(getattr(event, "keysym", "") or "")
    if keysym in _MODIFIER_KEYSYMS:
        return None

    keycode = int(getattr(event, "keycode", 0) or 0)
    state = int(getattr(event, "state", 0) or 0)

    base_key: Optional[str] = None
    # Windows 上優先使用實體鍵盤 Virtual-Key Code，徹底無視中文注音／倉頡輸入法
    if os.name == "nt" and keycode in _WIN_VK_TO_KEY:
        base_key = _WIN_VK_TO_KEY[keycode]
    else:
        if keysym in _KEYSYM_TO_KEY:
            base_key = _KEYSYM_TO_KEY[keysym]
        elif len(keysym) == 1 and keysym.isalnum():
            base_key = keysym.upper()
        elif keysym.startswith("F") and keysym[1:].isdigit():
            base_key = keysym

    if not base_key:
        return None

    has_ctrl = bool(state & 0x0004)
    # Windows Tkinter 中 0x0008 是 NumLock 而非 Alt，真正的 Alt 位元是 0x20000
    has_alt = bool(state & 0x20000) if os.name == "nt" else bool(state & 0x0008)
    has_shift = bool(state & 0x0001)

    parts: List[str] = []
    if has_ctrl:
        parts.append("Ctrl")
    if has_alt:
        parts.append("Alt")
    if has_shift:
        parts.append("Shift")
    parts.append(base_key)
    return "+".join(parts)


def match_shortcut_action(combo: str, keymap: Dict[str, str]) -> Optional[Tuple[str, bool]]:
    """
    比對按鍵組合與目前快捷鍵表。
    回傳 (action_id, is_shift_boosted) 或 None。
    1. 先精準比對（例如 Shift+I 優先命中 jump_start）。
    2. 若為 Shift+<key> 且無精準命中，檢查是否命中支援 Shift 5倍速微調的 <key> 動作。
    """
    if not combo:
        return None
    norm = combo.strip()
    # 1. 精準匹配
    for act, bound in keymap.items():
        if bound and bound.strip().lower() == norm.lower():
            return act, False

    # 2. Shift 加速匹配（僅限無 Ctrl/Alt 的 Shift+<base>）
    if norm.startswith("Shift+") and not norm.startswith("Ctrl+") and not norm.startswith("Alt+"):
        base_only = norm[len("Shift+"):]
        for act, bound in keymap.items():
            if act in SHIFT_BOOST_ACTIONS and bound and bound.strip().lower() == base_only.lower():
                return act, True
    return None


def format_shortcut_hint(keymap: Dict[str, str]) -> str:
    """組合精簡的單行快捷鍵提示文字顯示於剪裁視窗"""
    g = lambda k: keymap.get(k, "-")
    return (
        f"播放 {g('play_pause')}/{g('play_pause_alt')}｜"
        f"起/終點 {g('mark_in')}/{g('mark_out')}｜"
        f"游標 {g('seek_back')}/{g('seek_fwd')}｜"
        f"微調起點 {g('start_back')}/{g('start_fwd')}｜"
        f"微調終點 {g('end_back')}/{g('end_fwd')}｜"
        f"看頭尾 {g('preview_head')}/{g('preview_tail')}｜"
        f"跳頭尾 {g('jump_start')}/{g('jump_end')}｜"
        f"套用 {g('apply')}｜停止/關閉 Esc"
    )


class WinImeGuard:
    """
    Windows IME（輸入法）防干擾控制器：
    在非文字輸入狀態下暫時解除視窗 IME 關聯，按快捷鍵時完全不會跳出注音框或吃鍵；
    焦點進入文字輸入框時自動恢復正常輸入中文。
    """

    def __init__(self) -> None:
        self._saved_himc: Dict[int, int] = {}
        self._imm32 = None
        self._user32 = None
        if os.name == "nt":
            try:
                from ctypes import wintypes

                imm32 = ctypes.windll.imm32
                imm32.ImmAssociateContext.argtypes = [wintypes.HWND, wintypes.HANDLE]
                imm32.ImmAssociateContext.restype = wintypes.HANDLE
                self._imm32 = imm32

                user32 = ctypes.windll.user32
                user32.GetParent.argtypes = [wintypes.HWND]
                user32.GetParent.restype = wintypes.HWND
                self._user32 = user32
            except Exception:
                self._imm32 = None
                self._user32 = None

    def _get_hwnds(self, widget: object) -> List[int]:
        hwnds: List[int] = []
        try:
            wid = int(widget.winfo_id())  # type: ignore[attr-defined]
            if wid:
                hwnds.append(wid)
            # Tkinter Toplevel 的外層容器視窗句柄（GetParent）一併處理，避免 IME 附著在外框
            if os.name == "nt" and self._user32 is not None:
                parent = int(self._user32.GetParent(wid) or 0)
                if parent and parent not in hwnds:
                    hwnds.append(parent)
        except Exception:
            pass
        return hwnds

    def disable_ime(self, widget: object) -> None:
        if self._imm32 is None:
            return
        for hwnd in self._get_hwnds(widget):
            try:
                old = int(self._imm32.ImmAssociateContext(hwnd, None) or 0)
                if old and hwnd not in self._saved_himc:
                    self._saved_himc[hwnd] = old
            except Exception:
                pass

    def enable_ime(self, widget: object) -> None:
        if self._imm32 is None:
            return
        for hwnd in self._get_hwnds(widget):
            try:
                old = self._saved_himc.pop(hwnd, 0)
                if old:
                    self._imm32.ImmAssociateContext(hwnd, old)
            except Exception:
                pass
def format_hms_clock(sec: float) -> str:
    """將秒數格式化為固定 HH:MM:SS（供剪裁防呆提示顯示原始起訖時間）。"""
    total = max(0, int(float(sec or 0.0)))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def is_valid_trim_range(start_sec: float, end_sec: float, min_gap: float = 0.05) -> bool:
    """檢查剪裁起訖區間是否有效（終點須嚴格晚於起點至少 min_gap 秒）。"""
    try:
        return (float(end_sec) - float(start_sec)) >= float(min_gap)
    except (TypeError, ValueError):
        return False


def clamp_trim_range(start_sec, end_sec, playhead_sec, video_dur):
    """將剪裁區間與播放位置限制在目前分段片長內。"""
    duration = max(0.0, float(video_dur or 0.0))
    start = max(0.0, float(start_sec or 0.0))
    end = max(0.0, float(end_sec or 0.0))
    playhead = max(0.0, float(playhead_sec if playhead_sec is not None else start))
    out_of_bounds = duration > 0.0 and (start >= duration or end > duration)
    if duration > 0.0:
        if start >= duration:
            start = 0.0
            end = min(duration, 30.0)
            playhead = 0.0
        else:
            start = min(start, duration)
            end = min(max(start, end), duration)
            playhead = min(playhead, duration)
        if end <= start and duration > start:
            end = min(duration, start + min(1.0, duration))
    return start, end, playhead, out_of_bounds


def correct_live_segment_marker_time(timestamp_sec, created_at, recorded_at, video_dur):
    """依側錄分段開錄時間校正超出片長的看台時間標記。"""
    timestamp = max(0.0, float(timestamp_sec or 0.0))
    created = float(created_at or 0.0)
    recorded = float(recorded_at or 0.0)
    duration = max(0.0, float(video_dur or 0.0))
    if duration and timestamp > duration and recorded - 15.0 <= created <= recorded + duration + 15.0:
        return max(0.0, min(duration, created - recorded)), True
    return timestamp, False


def marker_belongs_to_live_segment(marker, recorded_at, video_dur):
    """以區間 IN 建立時間（或 OUT／舊版接收時間）判斷標記所屬側錄分段。"""
    recorded = float(recorded_at or 0.0)
    duration = max(0.0, float(video_dur or 0.0))
    timestamp = marker.get("in_created_at")
    if timestamp is None:
        timestamp = marker.get("out_created_at")
    if timestamp is None:
        timestamp = marker.get("created_at")
    if timestamp is None:
        return True
    try:
        created = float(timestamp)
    except (TypeError, ValueError, OverflowError):
        return False
    return recorded - 15.0 <= created <= recorded + duration + 15.0


def align_live_marker_interval(marker, recorded_at, video_dur):
    """回傳屬於指定側錄分段的有效區間；其他分段的標記回傳 None。"""
    if not marker_belongs_to_live_segment(marker, recorded_at, video_dur):
        return None
    duration = max(0.0, float(video_dur or 0.0))
    if duration <= 0.0:
        return None
    start = max(0.0, float(marker.get("start_sec", 0.0)))
    end = max(0.0, float(marker.get("end_sec", 0.0)))
    recorded = float(recorded_at or 0.0)
    corrected = False
    in_created = marker.get("in_created_at")
    out_created = marker.get("out_created_at")
    try:
        in_time = float(in_created) if in_created is not None else None
    except (TypeError, ValueError, OverflowError):
        in_time = None
    try:
        out_time = float(out_created) if out_created is not None else None
    except (TypeError, ValueError, OverflowError):
        out_time = None
    if start >= duration:
        if in_time is not None and recorded - 15.0 <= in_time <= recorded + duration + 15.0:
            start = max(0.0, min(duration, in_time - recorded))
            corrected = True
        else:
            start = min(start, duration)
    if end > duration:
        if out_time is not None and recorded - 15.0 <= out_time <= recorded + duration + 15.0:
            end = max(0.0, min(duration, out_time - recorded))
            corrected = True
        else:
            end = duration
    if end <= start:
        end = min(duration, start + min(1.0, duration))
    if end <= start:
        return None
    return start, end, corrected


def partition_bridge_markers_for_segment(markers, recorded_at, video_dur):
    """按牆上時間分割目前側錄分段可匯入與應保留的標記。"""
    selected = []
    remaining = []
    for marker in markers:
        belongs = marker_belongs_to_live_segment(marker, recorded_at, video_dur)
        has_interval = marker.get("start_sec") is not None and marker.get("end_sec") is not None
        valid_interval = not has_interval or align_live_marker_interval(marker, recorded_at, video_dur) is not None
        (selected if belongs and valid_interval else remaining).append(marker)
    return selected, remaining

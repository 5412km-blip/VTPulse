"""PySide6 (Qt6) 60fps 硬體加速聲畫同步預覽與音訊波形剪裁視窗（獨立子進程啟動）"""

from __future__ import annotations

import ctypes
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

try:
    from i18n import (
        canonicalize_builtin_name as _i18n_canon_builtin,
        localize_builtin_name as _i18n_loc_builtin,
        t as _i18n_t,
    )
except Exception:
    def _i18n_t(key: str, **kwargs: Any) -> str:  # type: ignore[misc]
        return key.format(**kwargs) if kwargs else key

    def _i18n_loc_builtin(_cat: str, raw: str, **_kw: Any) -> str:  # type: ignore[misc]
        return raw

    def _i18n_canon_builtin(_cat: str, raw: str) -> str:  # type: ignore[misc]
        return raw

from PySide6.QtCore import QEvent, QObject, QRectF, QSizeF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QFont, QKeyEvent, QMouseEvent, QPainter, QPen, QWheelEvent
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QGraphicsVideoItem
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QGraphicsScene,
    QGraphicsView,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from trim_shortcuts import (
    ALL_PRESET_NAMES,
    PRESET_CUSTOM,
    PRESET_DAVINCI,
    SHORTCUT_PRESETS,
    TRIM_ACTIONS,
    _WIN_VK_TO_KEY,
    WinImeGuard,
    format_shortcut_hint,
    get_effective_keymap,
    is_valid_trim_range,
    match_shortcut_action,
    clamp_trim_range,
)


def _get_live_ctrl_alt(event_mods: Any = None) -> tuple[bool, bool]:
    """即時查詢目前硬體 Ctrl / Alt 按鍵狀態（Windows 直讀 GetAsyncKeyState，徹底避免 Qt modifier 卡鍵）"""
    if os.name == "nt":
        try:
            u32 = ctypes.windll.user32
            ctrl_down = bool(u32.GetAsyncKeyState(0x11) & 0x8000)  # VK_CONTROL
            alt_down = bool(u32.GetAsyncKeyState(0x12) & 0x8000)   # VK_MENU (Alt)
            return ctrl_down, alt_down
        except Exception:
            pass
    mods = event_mods if event_mods is not None else QApplication.keyboardModifiers()
    return bool(mods & Qt.KeyboardModifier.ControlModifier), bool(mods & Qt.KeyboardModifier.AltModifier)


def _fmt_ts(sec: float) -> str:
    sec = max(0.0, float(sec))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60.0
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:05.2f}"
    return f"{m:02d}:{s:05.2f}"


def _find_ffmpeg_bin() -> Optional[str]:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for cand in (
        Path(__file__).resolve().parent / "ffmpeg.exe",
        Path(__file__).resolve().parent / "bin" / "ffmpeg.exe",
    ):
        if cand.is_file():
            return str(cand)
    return None


def get_default_screenshots_dir() -> Path:
    """回傳截圖專用目錄（預設 screenshots/）並確保其存在。"""
    out = Path(__file__).resolve().parent / "screenshots"
    out.mkdir(parents=True, exist_ok=True)
    return out


def _open_folder_in_file_manager(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    resolved = folder.resolve()
    if os.name == "nt":
        c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        subprocess.Popen(["explorer", str(resolved)], creationflags=c_flags)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(resolved)])
    else:
        subprocess.Popen(["xdg-open", str(resolved)])


def capture_paused_frame_snapshot(
    video_path: Path,
    playhead_sec: float,
    output_dir: Optional[Path] = None,
    ffmpeg_bin: Optional[str] = None,
) -> Path:
    """於影片暫停時間點以 FFmpeg 擷取單張 PNG 截圖至專用 screenshots/ 目錄（Windows 強制 CREATE_NO_WINDOW，防同名覆寫）。"""
    src = Path(video_path)
    if not src.is_file():
        raise FileNotFoundError(str(src))
    ff = ffmpeg_bin or _find_ffmpeg_bin()
    if not ff:
        raise RuntimeError(_i18n_t("trim.snapshot_no_ffmpeg"))

    sec = max(0.0, float(playhead_sec))
    total_ms = int(round(sec * 1000.0))
    hh = total_ms // 3600000
    mm = (total_ms % 3600000) // 60000
    ss = (total_ms % 60000) // 1000
    ms = total_ms % 1000

    out_root = Path(output_dir) if output_dir is not None else get_default_screenshots_dir()
    out_root.mkdir(parents=True, exist_ok=True)
    stem = src.stem or "snapshot"
    base_name = f"{stem}_snap_{hh:02d}h{mm:02d}m{ss:02d}s_{ms:03d}"
    out_path = out_root / f"{base_name}.png"
    idx = 2
    while out_path.exists():
        out_path = out_root / f"{base_name}_{idx}.png"
        idx += 1

    cmd = [
        ff,
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{sec:.3f}",
        "-i",
        str(src),
        "-frames:v",
        "1",
        "-y",
        str(out_path),
    ]
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=20,
        creationflags=creationflags,
    )
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size <= 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip() or f"exit={proc.returncode}"
        raise RuntimeError(err)
    return out_path


def _extract_waveform_peaks(
    video_path: Path,
    start_sec: float,
    end_sec: float,
    bins: int = 360,
) -> List[float]:
    """透過 FFmpeg 擷取指定區間的單聲道音訊峰值（0.0 ~ 1.0）"""
    ffmpeg_bin = _find_ffmpeg_bin()
    dur = max(0.5, end_sec - start_sec)
    if not ffmpeg_bin or not video_path.is_file():
        return []
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, start_sec):.3f}",
        "-i",
        str(video_path),
        "-t",
        f"{dur:.3f}",
        "-vn",
        "-ac",
        "1",
        "-ar",
        "8000",
        "-f",
        "s16le",
        "pipe:1",
    ]
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=25,
            creationflags=creationflags,
        )
        raw = proc.stdout
        if not raw or len(raw) < 4:
            return []
        try:
            import rust_core as _rc  # type: ignore[import-not-found]
            if hasattr(_rc, "compute_pcm_waveform_peaks"):
                return list(_rc.compute_pcm_waveform_peaks(raw, bins, False))
        except Exception:
            pass
        total_samples = len(raw) // 2
        if total_samples <= 0:
            return []
        samples = struct.unpack(f"<{total_samples}h", raw[: total_samples * 2])
        step = max(1, total_samples // max(1, bins))
        peaks: List[float] = []
        max_peak = 1.0
        for i in range(0, total_samples, step):
            chunk = samples[i : i + step]
            if not chunk:
                continue
            p = max(abs(min(chunk)), abs(max(chunk)))
            peaks.append(float(p))
            if p > max_peak:
                max_peak = float(p)
            if len(peaks) >= bins:
                break
        return [min(1.0, p / max_peak) for p in peaks]
    except Exception:
        return []


_QT_KEY_FALLBACK: Dict[int, str] = {
    int(Qt.Key.Key_Space): "Space",
    int(Qt.Key.Key_Return): "Enter",
    int(Qt.Key.Key_Enter): "Enter",
    int(Qt.Key.Key_Escape): "Esc",
    int(Qt.Key.Key_Backspace): "BackSpace",
    int(Qt.Key.Key_Delete): "Delete",
    int(Qt.Key.Key_Tab): "Tab",
    int(Qt.Key.Key_Left): "Left",
    int(Qt.Key.Key_Right): "Right",
    int(Qt.Key.Key_Up): "Up",
    int(Qt.Key.Key_Down): "Down",
    int(Qt.Key.Key_Home): "Home",
    int(Qt.Key.Key_End): "End",
    int(Qt.Key.Key_PageUp): "PageUp",
    int(Qt.Key.Key_PageDown): "PageDown",
    int(Qt.Key.Key_Insert): "Insert",
    int(Qt.Key.Key_BracketLeft): "[",
    int(Qt.Key.Key_BracketRight): "]",
    int(Qt.Key.Key_Comma): ",",
    int(Qt.Key.Key_Period): ".",
    int(Qt.Key.Key_Slash): "/",
    int(Qt.Key.Key_Semicolon): ";",
    int(Qt.Key.Key_Apostrophe): "'",
    int(Qt.Key.Key_Minus): "-",
    int(Qt.Key.Key_Equal): "=",
    int(Qt.Key.Key_QuoteLeft): "`",
    int(Qt.Key.Key_Backslash): "\\",
}


def qt_key_event_to_combo(event: QKeyEvent) -> Optional[str]:
    """將 Qt QKeyEvent 轉換為與輸入法無關的標準快捷鍵字串（相容 trim_shortcuts）"""
    key_val = int(event.key())
    if key_val in (
        int(Qt.Key.Key_Shift),
        int(Qt.Key.Key_Control),
        int(Qt.Key.Key_Alt),
        int(Qt.Key.Key_Meta),
        int(Qt.Key.Key_CapsLock),
        int(Qt.Key.Key_NumLock),
        int(Qt.Key.Key_ScrollLock),
    ):
        return None

    base_key: Optional[str] = None
    if os.name == "nt":
        vk = int(event.nativeVirtualKey() or 0)
        if vk in _WIN_VK_TO_KEY:
            base_key = _WIN_VK_TO_KEY[vk]

    if not base_key:
        if key_val in _QT_KEY_FALLBACK:
            base_key = _QT_KEY_FALLBACK[key_val]
        elif int(Qt.Key.Key_A) <= key_val <= int(Qt.Key.Key_Z):
            base_key = chr(ord("A") + (key_val - int(Qt.Key.Key_A)))
        elif int(Qt.Key.Key_0) <= key_val <= int(Qt.Key.Key_9):
            base_key = chr(ord("0") + (key_val - int(Qt.Key.Key_0)))
        elif int(Qt.Key.Key_F1) <= key_val <= int(Qt.Key.Key_F12):
            base_key = f"F{key_val - int(Qt.Key.Key_F1) + 1}"

    if not base_key:
        return None

    mods = event.modifiers()
    parts: List[str] = []
    if mods & Qt.KeyboardModifier.ControlModifier:
        parts.append("Ctrl")
    if mods & Qt.KeyboardModifier.AltModifier:
        parts.append("Alt")
    if mods & Qt.KeyboardModifier.ShiftModifier:
        parts.append("Shift")
    parts.append(base_key)
    return "+".join(parts)


class WaveformTimelineWidget(QWidget):
    """抗鋸齒音訊波形時間軸元件（支援拖曳 IN/OUT 把柄即時預覽與點擊跳轉播放）"""

    startChanged = Signal(float)
    endChanged = Signal(float)
    scrubRequested = Signal(float, bool)  # (sec, start_playing)
    zoomRequested = Signal(float, float)  # (anchor_sec, factor)
    panRequested = Signal(float)          # delta_sec
    dragStarted = Signal()                # 開始拖曳起／終點前觸發（供復原堆疊快照）

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(112)
        self.setMaximumHeight(130)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMouseTracking(True)

        self.view_start: float = 0.0
        self.view_end: float = 60.0
        self.start_sec: float = 10.0
        self.end_sec: float = 30.0
        self.playhead_sec: float = 10.0
        self.waveform: List[float] = []
        self.wave_start: float = 0.0
        self.wave_end: float = 60.0
        self.loading_waveform: bool = False
        self._dragging: Optional[str] = None
        self._pad_x = 14

    def set_range(
        self,
        view_start: float,
        view_end: float,
        start_sec: float,
        end_sec: float,
        playhead_sec: float,
    ) -> None:
        self.view_start = view_start
        self.view_end = max(view_start + 1.0, view_end)
        self.start_sec = start_sec
        self.end_sec = end_sec
        self.playhead_sec = playhead_sec
        self.update()

    def set_waveform(
        self,
        peaks: List[float],
        loading: bool = False,
        wave_start: Optional[float] = None,
        wave_end: Optional[float] = None,
    ) -> None:
        self.waveform = peaks
        if wave_start is not None:
            self.wave_start = wave_start
        if wave_end is not None:
            self.wave_end = max(self.wave_start + 0.1, wave_end)
        self.loading_waveform = loading
        self.update()

    def _sec_to_x(self, sec: float) -> float:
        w = max(10, self.width() - self._pad_x * 2)
        ratio = (sec - self.view_start) / max(0.001, self.view_end - self.view_start)
        return self._pad_x + ratio * w

    def _x_to_sec(self, x: float) -> float:
        w = max(10, self.width() - self._pad_x * 2)
        ratio = (x - self._pad_x) / w
        ratio = max(0.0, min(1.0, ratio))
        return self.view_start + ratio * (self.view_end - self.view_start)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        x = float(event.position().x())
        sx = self._sec_to_x(self.start_sec)
        ex = self._sec_to_x(self.end_sec)
        if abs(x - sx) <= 12:
            self.dragStarted.emit()
            self._dragging = "start"
            self._apply_drag(x)
        elif abs(x - ex) <= 12:
            self.dragStarted.emit()
            self._dragging = "end"
            self._apply_drag(x)
        else:
            self._dragging = "playhead"
            sec = self._x_to_sec(x)
            self.playhead_sec = sec
            self.update()
            self.scrubRequested.emit(sec, True)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        x = float(event.position().x())
        if self._dragging:
            self._apply_drag(x)
            return
        sx = self._sec_to_x(self.start_sec)
        ex = self._sec_to_x(self.end_sec)
        if abs(x - sx) <= 12 or abs(x - ex) <= 12:
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        else:
            self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = None

    def wheelEvent(self, event: QWheelEvent) -> None:
        mods = event.modifiers()
        delta = event.angleDelta().y()
        if delta == 0:
            delta = event.angleDelta().x()
        if delta == 0:
            super().wheelEvent(event)
            return
        if mods & Qt.KeyboardModifier.ControlModifier:
            anchor = self._x_to_sec(float(event.position().x()))
            factor = 0.78 if delta > 0 else 1.28
            self.zoomRequested.emit(anchor, factor)
            event.accept()
            return
        if mods & Qt.KeyboardModifier.AltModifier:
            span = max(1.0, self.view_end - self.view_start)
            step = span * 0.18
            # 滾輪向上（delta > 0）往前（左）移，向下往後（右）移
            delta_sec = -step if delta > 0 else step
            self.panRequested.emit(delta_sec)
            event.accept()
            return
        super().wheelEvent(event)

    def is_range_valid(self) -> bool:
        return is_valid_trim_range(self.start_sec, self.end_sec)

    def _apply_drag(self, x: float) -> None:
        sec = self._x_to_sec(x)
        if self._dragging == "start":
            new_s = max(self.view_start, min(self.view_end, sec))
            self.start_sec = new_s
            self.playhead_sec = new_s
            self.update()
            self.startChanged.emit(new_s)
        elif self._dragging == "end":
            new_e = max(self.view_start, min(self.view_end, sec))
            self.end_sec = new_e
            self.playhead_sec = new_e
            self.update()
            self.endChanged.emit(new_e)
        elif self._dragging == "playhead":
            self.playhead_sec = sec
            self.update()
            self.scrubRequested.emit(sec, False)

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = self.width()
        h = self.height()

        # 背景
        p.fillRect(0, 0, w, h, QColor("#141821"))

        ruler_h = 22
        wave_top = ruler_h + 4
        wave_bottom = h - 8
        wave_mid = (wave_top + wave_bottom) / 2.0
        wave_amp = max(8.0, (wave_bottom - wave_top) / 2.0 - 4.0)

        # 頂部刻度尺底色
        p.fillRect(0, 0, w, ruler_h, QColor("#1c2230"))

        # 刻度線與時間標籤
        span = max(1.0, self.view_end - self.view_start)
        step = 5.0 if span <= 40 else (10.0 if span <= 100 else (30.0 if span <= 300 else 60.0))
        first_tick = (int(self.view_start // step) + 1) * step
        p.setFont(QFont("Consolas", 8))
        t = first_tick
        while t < self.view_end:
            tx = self._sec_to_x(t)
            p.setPen(QPen(QColor("#334155"), 1))
            p.drawLine(int(tx), ruler_h - 6, int(tx), h)
            p.setPen(QColor("#94a3b8"))
            p.drawText(int(tx) + 3, 15, _fmt_ts(t))
            t += step

        # 選取區間高亮背景（有效＝綠色；開頭晚於／等於結尾＝醒目紅燈警示）
        sx = self._sec_to_x(self.start_sec)
        ex = self._sec_to_x(self.end_sec)
        valid = self.is_range_valid()
        lo_x = min(sx, ex)
        hi_x = max(sx, ex)
        sel_rect = QRectF(lo_x, wave_top, max(2.0, hi_x - lo_x), wave_bottom - wave_top)
        if valid:
            p.fillRect(sel_rect, QColor(34, 197, 94, 48))
        else:
            p.fillRect(sel_rect, QColor(229, 57, 53, 85))
            p.setPen(QPen(QColor("#E53935"), 1.5))
            p.drawRect(sel_rect)

        # 中心基準線
        p.setPen(QPen(QColor("#263042"), 1))
        p.drawLine(self._pad_x, int(wave_mid), w - self._pad_x, int(wave_mid))

        # 音訊波形繪製（依每根波形真實時間點對應 _sec_to_x，縮放與平移瞬間 60fps 即時跟手滑動不閃白）
        if self.waveform:
            n = len(self.waveform)
            w_span = max(0.1, self.wave_end - self.wave_start)
            view_span = max(0.1, self.view_end - self.view_start)
            usable_w = max(10.0, w - self._pad_x * 2)
            px_per_bar = (usable_w / n) * (w_span / view_span)
            pen_w = max(1.0, min(3.0, px_per_bar * 0.85))
            left_bound = self._pad_x - 4
            right_bound = w - self._pad_x + 4
            sel_wave_col = QColor("#4ade80") if valid else QColor("#f87171")
            for idx, peak in enumerate(self.waveform):
                sec = self.wave_start + ((idx + 0.5) / n) * w_span
                bx = self._sec_to_x(sec)
                if bx < left_bound or bx > right_bound:
                    continue
                bh = max(2.0, peak * wave_amp)
                in_sel = lo_x <= bx <= hi_x
                col = sel_wave_col if in_sel else QColor("#475569")
                p.setPen(QPen(col, pen_w))
                p.drawLine(int(bx), int(wave_mid - bh), int(bx), int(wave_mid + bh))
        else:
            p.setPen(QColor("#64748b"))
            p.setFont(QFont("Microsoft JhengHei UI", 9))
            msg = "音訊波形載入中..." if self.loading_waveform else "（無音訊波形資料，仍可直接拖曳時間軸與播放）"
            p.drawText(self.rect().adjusted(0, ruler_h, 0, 0), Qt.AlignmentFlag.AlignCenter, msg)

        # 起點把柄 (IN)（有效＝綠色；無效反向＝醒目紅色）
        in_line_col = "#22c55e" if valid else "#E53935"
        in_tag_col = "#16a34a" if valid else "#E53935"
        p.setPen(QPen(QColor(in_line_col), 2.5))
        p.drawLine(int(sx), ruler_h, int(sx), h)
        p.fillRect(QRectF(sx - 14, 2, 28, 18), QColor(in_tag_col))
        p.setPen(QColor("#ffffff"))
        p.setFont(QFont("Consolas", 8, QFont.Weight.Bold))
        p.drawText(QRectF(sx - 14, 2, 28, 18), Qt.AlignmentFlag.AlignCenter, "IN")

        # 終點把柄 (OUT)
        out_line_col = "#ef4444" if valid else "#E53935"
        out_tag_col = "#dc2626" if valid else "#b91c1c"
        p.setPen(QPen(QColor(out_line_col), 2.5))
        p.drawLine(int(ex), ruler_h, int(ex), h)
        p.fillRect(QRectF(ex - 16, 2, 32, 18), QColor(out_tag_col))
        p.setPen(QColor("#ffffff"))
        p.drawText(QRectF(ex - 16, 2, 32, 18), Qt.AlignmentFlag.AlignCenter, "OUT")

        # 黃色播放游標
        px = self._sec_to_x(self.playhead_sec)
        p.setPen(QPen(QColor("#facc15"), 2.0))
        p.drawLine(int(px), ruler_h, int(px), h)
        p.end()


class _WaveformSignals(QObject):
    ready = Signal(int, list, float, float)


class VideoPreviewView(QGraphicsView):
    """以 QGraphicsView + QGraphicsVideoItem 繪製影片預覽（避免 Windows 下 QVideoWidget 遇 Modal 彈窗黑屏）"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.video_item = QGraphicsVideoItem()
        self.video_item.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
        self._scene.addItem(self.video_item)

        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setBackgroundBrush(QColor("#05070c"))
        self.setStyleSheet("background-color: #05070c; border-radius: 6px;")
        self.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self.video_item.nativeSizeChanged.connect(lambda _sz: self._sync_video_item_geometry())
        self._sync_video_item_geometry()

    def _sync_video_item_geometry(self) -> None:
        vp = self.viewport().size()
        w = float(max(1, vp.width()))
        h = float(max(1, vp.height()))
        self._scene.setSceneRect(0.0, 0.0, w, h)
        self.video_item.setPos(0.0, 0.0)
        self.video_item.setSize(QSizeF(w, h))

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        self._sync_video_item_geometry()

    def wheelEvent(self, event: QWheelEvent) -> None:
        # 滾輪事件交還父視窗處理（確保 Ctrl+滾輪縮放與 Alt+滾輪平移不受影響）
        event.ignore()

    def force_repaint(self) -> None:
        self._sync_video_item_geometry()
        self.video_item.update()
        self.viewport().update()


class _QtImeWrapper:
    """讓 trim_shortcuts.WinImeGuard 可直接操作 Qt 視窗的 HWND"""

    def __init__(self, win: QWidget) -> None:
        self._win = win

    def winfo_id(self) -> int:
        return int(self._win.winId())


_DEFAULT_QT_SHORTCUT_LABELS: Dict[str, str] = {
    "custom_shortcuts_btn": "⌨️ 自訂快捷鍵...",
    "shortcut_dialog_title": "自訂剪輯快捷鍵",
    "shortcut_load_preset": "快速載入基底預設：",
    "shortcut_guide": "點擊任一「設定按鍵」按鈕，再直接按下鍵盤按鍵（不受中文輸入法影響；按 Esc 取消錄製）",
    "shortcut_set_btn": "設定按鍵",
    "shortcut_press_key": "請按按鍵...",
    "shortcut_waiting": "正在等待按鍵...（支援單鍵或 Ctrl/Shift/Alt 組合鍵；按 Esc 取消）",
    "shortcut_cancelled": "已取消本次錄製。",
    "shortcut_loaded_preset": "已載入「{preset}」基底設定，可繼續微調後按「儲存並套用」。",
    "shortcut_assigned": "已設定為 [{combo}]",
    "shortcut_assigned_conflict": "已設定為 [{combo}]（原重複項目「{conflict}」已清空，請視需要重設）",
    "shortcut_reset_btn": "還原預設",
    "shortcut_save_btn": "✓ 儲存並套用（切換為自訂）",
    "shortcut_cancel_btn": "取消",
    "shortcut_unsaved_title": "未儲存的變更",
    "shortcut_unsaved_msg": "您有尚未儲存的變更。\n\n選擇「儲存」儲存並關閉、「放棄」放棄變更並關閉，或「取消」留在視窗。",
    "shortcut_unsaved_save_btn": "儲存",
    "shortcut_unsaved_discard_btn": "放棄",
    "shortcut_unsaved_cancel_btn": "取消",
    "invalid_range_hint": "開頭晚於結尾，請重新設定區間（無法套用／輸出）",
}


class QtShortcutConfigDialog(QDialog):
    """PySide6 自訂剪裁快捷鍵設定視窗（與輸入法無關、支援衝突檢查、基底預設與一鍵還原）"""

    def __init__(
        self,
        parent: Optional[QWidget],
        current_keymap: Dict[str, str],
        ui_labels: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(parent)
        self._labels: Dict[str, str] = dict(_DEFAULT_QT_SHORTCUT_LABELS)
        if isinstance(ui_labels, dict):
            for k, v in ui_labels.items():
                if isinstance(v, str) and v.strip():
                    self._labels[k] = v

        self._keymap: Dict[str, str] = dict(current_keymap)
        self._initial_keymap: Dict[str, str] = dict(current_keymap)
        self.result_keymap: Optional[Dict[str, str]] = None
        self._recording_action: Optional[str] = None
        self._key_labels: Dict[str, QLabel] = {}
        self._row_btns: Dict[str, QPushButton] = {}
        self._ime_guard = WinImeGuard()
        self._ime_target = _QtImeWrapper(self)

        self.setWindowTitle(self._labels["shortcut_dialog_title"])
        self.resize(580, 560)
        self.setMinimumSize(500, 460)
        self.setModal(True)

        self._build_ui()
        self._update_dirty_state()
        self._ime_guard.disable_ime(self._ime_target)
        self.setFocus()

    def _lbl(self, key: str, **kwargs: Any) -> str:
        tmpl = self._labels.get(key) or _DEFAULT_QT_SHORTCUT_LABELS.get(key) or key
        if kwargs:
            try:
                return tmpl.format(**kwargs)
            except Exception:
                return tmpl
        return tmpl

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        # 頂部快速載入基底預設列
        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        top_row.addWidget(QLabel(self._lbl("shortcut_load_preset")))
        for preset_name in SHORTCUT_PRESETS:
            short_lbl = preset_name.split("（")[0]
            btn = QPushButton(short_lbl)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.clicked.connect(lambda _c=False, p=preset_name: self._load_base_preset(p))
            top_row.addWidget(btn)
        top_row.addStretch(1)
        root.addLayout(top_row)

        # 操作引導／狀態提示
        self.status_lbl = QLabel(self._lbl("shortcut_guide"))
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setStyleSheet("color: #38bdf8; font-size: 12px;")
        root.addWidget(self.status_lbl)

        # 可捲動動作鍵位清單
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: 1px solid #334155; border-radius: 5px; }")
        inner = QWidget()
        grid = QGridLayout(inner)
        grid.setContentsMargins(10, 8, 10, 8)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(6)

        for row_idx, (act_id, action_label, _boost) in enumerate(TRIM_ACTIONS):
            lbl_act = QLabel(action_label)
            grid.addWidget(lbl_act, row_idx, 0)

            key_lbl = QLabel(self._keymap.get(act_id, ""))
            key_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            key_lbl.setMinimumWidth(110)
            key_lbl.setStyleSheet(
                "background-color: #1e2430; border: 1px solid #475569; "
                "border-radius: 4px; padding: 4px 8px; font-family: Consolas; font-weight: bold; color: #f8fafc;"
            )
            grid.addWidget(key_lbl, row_idx, 1)
            self._key_labels[act_id] = key_lbl

            btn_set = QPushButton(self._lbl("shortcut_set_btn"))
            btn_set.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn_set.setMinimumWidth(92)
            btn_set.clicked.connect(lambda _c=False, a=act_id: self._start_record(a))
            grid.addWidget(btn_set, row_idx, 2)
            self._row_btns[act_id] = btn_set

        grid.setColumnStretch(0, 1)
        scroll.setWidget(inner)
        root.addWidget(scroll, 1)

        # 底部固定動作列
        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(8)
        self.save_btn = QPushButton(self._lbl("shortcut_save_btn"))
        self.save_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.save_btn.setProperty("role", "accent")
        self.save_btn.clicked.connect(self._save_and_accept)
        bottom_row.addWidget(self.save_btn)

        self.reset_btn = QPushButton(self._lbl("shortcut_reset_btn"))
        self.reset_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.reset_btn.clicked.connect(self._reset_default)
        bottom_row.addWidget(self.reset_btn)

        bottom_row.addStretch(1)
        self.cancel_btn = QPushButton(self._lbl("shortcut_cancel_btn"))
        self.cancel_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.cancel_btn.clicked.connect(self.reject)
        bottom_row.addWidget(self.cancel_btn)
        root.addLayout(bottom_row)

    def _sync_labels(self) -> None:
        for act_id, lbl in self._key_labels.items():
            lbl.setText(self._keymap.get(act_id, ""))

    def _is_dirty(self) -> bool:
        return dict(self._keymap) != dict(self._initial_keymap)

    def _update_dirty_state(self) -> None:
        if hasattr(self, "save_btn"):
            self.save_btn.setEnabled(self._is_dirty())

    def _load_base_preset(self, preset_name: str) -> None:
        self._cancel_record()
        self._keymap = dict(SHORTCUT_PRESETS.get(preset_name, SHORTCUT_PRESETS[PRESET_DAVINCI]))
        self._sync_labels()
        self._update_dirty_state()
        self.status_lbl.setText(self._lbl("shortcut_loaded_preset", preset=preset_name))

    def _reset_default(self) -> None:
        self._load_base_preset(PRESET_DAVINCI)

    def _start_record(self, act_id: str) -> None:
        self._cancel_record()
        self._recording_action = act_id
        if act_id in self._row_btns:
            self._row_btns[act_id].setText(self._lbl("shortcut_press_key"))
        self.status_lbl.setText(self._lbl("shortcut_waiting"))
        self._ime_guard.disable_ime(self._ime_target)
        self.setFocus()

    def _cancel_record(self) -> None:
        if self._recording_action and self._recording_action in self._row_btns:
            self._row_btns[self._recording_action].setText(self._lbl("shortcut_set_btn"))
        self._recording_action = None

    def assign_combo_for_action(self, act_id: str, combo: str) -> Optional[str]:
        """設定指定動作的快捷鍵並自動解決衝突；回傳被清空的衝突動作 ID（若無則 None）。"""
        conflict_act: Optional[str] = None
        for other_id, val in list(self._keymap.items()):
            if other_id != act_id and val.strip().lower() == combo.lower():
                self._keymap[other_id] = ""
                if other_id in self._key_labels:
                    self._key_labels[other_id].setText("")
                conflict_act = other_id
        self._keymap[act_id] = combo
        if act_id in self._key_labels:
            self._key_labels[act_id].setText(combo)
        self._update_dirty_state()
        return conflict_act

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if not self._recording_action:
            if event.key() == Qt.Key.Key_Escape:
                self.reject()
                return
            super().keyPressEvent(event)
            return
        combo = qt_key_event_to_combo(event)
        if not combo:
            event.accept()
            return
        if combo == "Esc":
            self._cancel_record()
            self.status_lbl.setText(self._lbl("shortcut_cancelled"))
            event.accept()
            return
        act_id = self._recording_action
        conflict_act = self.assign_combo_for_action(act_id, combo)
        self._cancel_record()
        if conflict_act:
            c_lbl = next((lbl for a, lbl, _b in TRIM_ACTIONS if a == conflict_act), conflict_act)
            self.status_lbl.setText(self._lbl("shortcut_assigned_conflict", combo=combo, conflict=c_lbl))
        else:
            self.status_lbl.setText(self._lbl("shortcut_assigned", combo=combo))
        event.accept()

    def _save_and_accept(self) -> None:
        self._cancel_record()
        self.result_keymap = dict(self._keymap)
        self.accept()

    def _build_unsaved_message_box(self) -> QMessageBox:
        """建立已依語系套用四語文字的三鍵未儲存防呆對話框（不裸露 Qt 預設英文按鈕）。"""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(self._lbl("shortcut_unsaved_title"))
        box.setText(self._lbl("shortcut_unsaved_msg"))
        save_btn = box.addButton(self._lbl("shortcut_unsaved_save_btn"), QMessageBox.ButtonRole.AcceptRole)
        discard_btn = box.addButton(self._lbl("shortcut_unsaved_discard_btn"), QMessageBox.ButtonRole.DestructiveRole)
        cancel_btn = box.addButton(self._lbl("shortcut_unsaved_cancel_btn"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel_btn)
        box.setEscapeButton(cancel_btn)
        box._vtp_save_btn = save_btn  # type: ignore[attr-defined]
        box._vtp_discard_btn = discard_btn  # type: ignore[attr-defined]
        box._vtp_cancel_btn = cancel_btn  # type: ignore[attr-defined]
        return box

    def reject(self) -> None:
        self._cancel_record()
        if self._is_dirty():
            box = self._build_unsaved_message_box()
            box.exec()
            clicked = box.clickedButton()
            if clicked is getattr(box, "_vtp_save_btn", None):
                self._save_and_accept()
                return
            if clicked is not getattr(box, "_vtp_discard_btn", None):
                return
        super().reject()


_AUDIO_ONLY_EXTS = {
    ".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".mka", ".m4b",
}


class QtTrimWindow(QMainWindow):
    """PySide6 60fps 硬體加速聲畫同步預覽與剪裁視窗"""

    _snapshot_done = Signal(bool, str)

    def __init__(self, job: Dict[str, Any], result_path: Optional[Path] = None) -> None:
        super().__init__()
        self.job = job
        self._ui_labels: Dict[str, str] = dict(job.get("ui_labels")) if isinstance(job.get("ui_labels"), dict) else {}
        self.result_path = result_path
        self.result_payload: Dict[str, Any] = {"action": "cancel"}
        self.pick_range_only: bool = bool(job.get("pick_range_only", False))

        self.clip_idx = int(job.get("clip_idx", 0))
        self.video_path = Path(str(job.get("video_path", "")))
        self._is_audio_only: bool = self.video_path.suffix.lower() in _AUDIO_ONLY_EXTS
        raw_start_in = float(job.get("start_sec", 0.0) or 0.0)
        raw_end_in = float(job.get("end_sec", 30.0) or 30.0)
        raw_dur_val = job.get("video_dur")
        parsed_dur = 0.0
        if raw_dur_val is not None:
            try:
                cand_dur = float(raw_dur_val)
                if math.isfinite(cand_dur) and cand_dur > 0.0:
                    parsed_dur = cand_dur
            except (TypeError, ValueError):
                parsed_dur = 0.0
        self.video_dur = (
            max(1.0, parsed_dur)
            if parsed_dur > 0.0
            else max(1.0, max(raw_start_in, raw_end_in) + 120.0, 300.0)
        )
        raw_ph = job.get("playhead_sec")
        self._requested_start_sec: float = float(
            job.get("requested_start_sec") if job.get("requested_start_sec") is not None else raw_start_in
        )
        self._requested_end_sec: float = float(
            job.get("requested_end_sec") if job.get("requested_end_sec") is not None else raw_end_in
        )
        if "requested_playhead_sec" in job:
            self._requested_playhead_sec: Optional[float] = (
                float(job["requested_playhead_sec"])
                if job["requested_playhead_sec"] is not None
                else None
            )
        else:
            self._requested_playhead_sec = float(raw_ph) if raw_ph is not None else None
        self.start_sec, self.end_sec, self.initial_playhead_sec, _was_clamped = clamp_trim_range(
            raw_start_in, raw_end_in, raw_ph, self.video_dur
        )
        self._was_clamped_on_init: bool = bool(job.get("was_clamped") or _was_clamped)
        self._user_modified_range: bool = False
        self.warning_lbl: Optional[QLabel] = None
        self.view_start = max(0.0, min(self.start_sec, self.initial_playhead_sec) - 35.0)
        self.view_end = min(self.video_dur, max(self.end_sec, self.initial_playhead_sec) + 35.0)
        self.playhead_sec = self.initial_playhead_sec

        self._play_stop_sec: Optional[float] = None
        self._initial_seek_done: bool = False
        self._last_valid_ui_state: Optional[bool] = None
        self._wave_gen = 0
        self._undo_stack: List[tuple[float, float]] = []
        self._redo_stack: List[tuple[float, float]] = []
        self._wave_signals = _WaveformSignals()
        self._wave_signals.ready.connect(self._on_waveform_ready)
        self._wave_debounce_timer = QTimer(self)
        self._wave_debounce_timer.setSingleShot(True)
        self._wave_debounce_timer.setInterval(180)
        self._wave_debounce_timer.timeout.connect(lambda: self._load_waveform_async(clear_existing=False))

        self.shortcut_preset = str(job.get("shortcut_preset") or PRESET_DAVINCI)
        self.custom_shortcuts: Dict[str, str] = dict(job.get("custom_shortcuts") or {})
        self._initial_shortcut_preset = self.shortcut_preset
        self._initial_custom_shortcuts: Dict[str, str] = dict(self.custom_shortcuts)
        self._shortcuts_modified = False
        self._keymap = get_effective_keymap(self.shortcut_preset, self.custom_shortcuts)
        self._ime_guard = WinImeGuard()
        self._ime_target = _QtImeWrapper(self)

        self.setWindowTitle(
            str(job.get("window_title") or f"⚡ 60fps 硬體加速預覽與剪裁 - 第 {self.clip_idx + 1:02d} 支精華")
        )
        self.resize(1040, 780)
        self.setMinimumSize(820, 650)

        # Qt6 媒體播放器（硬體解碼 + 獨立 AudioOutput）
        self.audio_output = QAudioOutput(self)
        self.audio_output.setVolume(0.85)
        self.player = QMediaPlayer(self)
        self.player.setAudioOutput(self.audio_output)

        self._build_ui()
        self._apply_dark_theme()

        self.player.setVideoOutput(self.video_widget.video_item)
        self.player.durationChanged.connect(self._on_duration_changed)
        self.player.playbackStateChanged.connect(self._on_playback_state_changed)
        self.player.mediaStatusChanged.connect(self._on_media_status_changed)
        self._snapshot_done.connect(self._on_snapshot_done)
        self._snapshot_busy: bool = False

        # 60fps 游標更新計時器（16ms）
        self._ui_timer = QTimer(self)
        self._ui_timer.setInterval(16)
        self._ui_timer.timeout.connect(self._on_ui_tick)
        self._ui_timer.start()

        if self.video_path.is_file():
            self.player.setSource(QUrl.fromLocalFile(str(self.video_path)))
            # 安全備援：若後端於 mediaStatusChanged 未觸發，400ms 後僅於媒體已載入時補做一次首幀預載
            QTimer.singleShot(400, self._ensure_initial_frame_loaded)

        self._load_waveform_async(clear_existing=True)
        self._sync_ui_labels()
        self.setFocus()
        # 延後至視窗建立原生 HWND 後再停用 IME，避免在 __init__ 尚未 show() 前過早建立 native window
        QTimer.singleShot(0, self._disable_window_ime_safe)

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(6)

        # 1. 標題列（pick_range_only 模式下不建立孤兒版面與孤兒頂層元件，以 central 為 parent 靜默隱藏）
        self.title_edit = QLineEdit(str(self.job.get("title", "")), central)
        if self.pick_range_only:
            self.title_edit.hide()
        else:
            top_row = QHBoxLayout()
            title_lbl = QLabel("片段標題：", central)
            top_row.addWidget(title_lbl)
            self.title_edit.installEventFilter(self)
            top_row.addWidget(self.title_edit, 1)
            root.addLayout(top_row)

        summary_txt = str(self.job.get("summary") or "（無摘要）")
        self.summary_lbl = QLabel(summary_txt)
        self.summary_lbl.setWordWrap(True)
        self.summary_lbl.setStyleSheet(
            "color: #38bdf8; font-size: 13px; font-weight: bold;"
            if self.pick_range_only
            else "color: #94a3b8; font-size: 12px;"
        )
        root.addWidget(self.summary_lbl)
        warning_text = str(self.job.get("trim_range_warning") or "").strip()
        if warning_text:
            self.warning_lbl = QLabel(f"⚠️ {warning_text}")
            self.warning_lbl.setWordWrap(True)
            self.warning_lbl.setStyleSheet(
                "background-color: #422006; border: 1px solid #f59e0b; border-radius: 6px; "
                "color: #fde68a; font-size: 12px; font-weight: bold; padding: 8px 10px;"
            )
            root.addWidget(self.warning_lbl)

        # 2. 60fps 硬體加速影片預覽區（純音訊時縮減高度並顯示音訊檔案提示，不報錯）
        self.video_widget = VideoPreviewView(self)
        if self._is_audio_only:
            audio_banner = QLabel(f"🎵 {self.video_path.name}")
            audio_banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
            audio_banner.setStyleSheet(
                "background-color: #141923; border: 1px solid #334155; border-radius: 6px; "
                "color: #cbd5e1; font-size: 15px; font-weight: bold; padding: 18px;"
            )
            root.addWidget(audio_banner)
            self.video_widget.setFixedHeight(1)
            self.video_widget.hide()
            root.addWidget(self.video_widget)
        else:
            self.video_widget.setMinimumHeight(340)
            root.addWidget(self.video_widget, 1)

        # 3. 互動音訊波形時間軸
        self.timeline = WaveformTimelineWidget(self)
        self.timeline.dragStarted.connect(self._push_undo_state)
        self.timeline.startChanged.connect(self._on_timeline_start_drag)
        self.timeline.endChanged.connect(self._on_timeline_end_drag)
        self.timeline.scrubRequested.connect(self._on_timeline_scrub)
        self.timeline.zoomRequested.connect(self._on_timeline_zoom)
        self.timeline.panRequested.connect(self._on_timeline_pan)
        root.addWidget(self.timeline)

        # 4. 時間微調與資訊列
        tune_row = QHBoxLayout()
        self.start_lbl = QLabel()
        self.start_lbl.setStyleSheet("color: #4ade80; font-family: Consolas; font-weight: bold;")
        tune_row.addWidget(self.start_lbl)

        for txt, delta in (("-5s", -5.0), ("-1s", -1.0), ("+1s", 1.0), ("+5s", 5.0)):
            btn = self._mk_btn(txt, lambda _c=False, d=delta: self._nudge_start(d))
            tune_row.addWidget(btn)

        tune_row.addSpacing(12)
        self.end_lbl = QLabel()
        self.end_lbl.setStyleSheet("color: #f87171; font-family: Consolas; font-weight: bold;")
        tune_row.addWidget(self.end_lbl)

        for txt, delta in (("-5s", -5.0), ("-1s", -1.0), ("+1s", 1.0), ("+5s", 5.0)):
            btn = self._mk_btn(txt, lambda _c=False, d=delta: self._nudge_end(d))
            tune_row.addWidget(btn)

        tune_row.addSpacing(12)
        self.dur_lbl = QLabel()
        self.dur_lbl.setStyleSheet("color: #38bdf8; font-family: Consolas; font-weight: bold;")
        tune_row.addWidget(self.dur_lbl)
        tune_row.addStretch(1)

        tune_row.addWidget(self._mk_btn("縮窄視角", self._narrow_view))
        tune_row.addWidget(self._mk_btn("拉寬視角 ±60s", self._expand_view))
        root.addLayout(tune_row)

        # 5. 播放控制列（拆成兩列，避免高 DPI 下按鈕擁擠裁字）
        play_row = QHBoxLayout()
        play_row.setSpacing(6)
        self.btn_play = self._mk_btn("▶ 播放", self._toggle_play, primary=True)
        self.btn_play.setMinimumWidth(96)
        play_row.addWidget(self.btn_play)
        play_row.addWidget(self._mk_btn("看開頭前 5 秒", self._preview_head))
        play_row.addWidget(self._mk_btn("看結尾後 5 秒", self._preview_tail))
        self.btn_mark_in = self._mk_btn(f"設目前點為起點 ({self._keymap.get('mark_in', 'I')})", self._mark_in)
        self.btn_mark_out = self._mk_btn(f"設目前點為終點 ({self._keymap.get('mark_out', 'O')})", self._mark_out)
        play_row.addWidget(self.btn_mark_in)
        play_row.addWidget(self.btn_mark_out)
        play_row.addStretch(1)
        root.addLayout(play_row)

        aux_row = QHBoxLayout()
        aux_row.setSpacing(6)
        self.btn_undo = self._mk_btn("↶ 復原", self._undo)
        self.btn_undo.setToolTip(_i18n_t("trim_qt.tip_undo"))
        self.btn_redo = self._mk_btn("↷ 重做", self._redo)
        self.btn_redo.setToolTip(_i18n_t("trim_qt.tip_redo"))
        aux_row.addWidget(self.btn_undo)
        aux_row.addWidget(self.btn_redo)
        self._sync_undo_redo_buttons()

        snap_lbl = str(self._ui_labels.get("snapshot_btn") or _i18n_t("trim.snapshot_btn"))
        snap_tip = str(self._ui_labels.get("snapshot_pause_hint") or _i18n_t("trim.snapshot_pause_hint"))
        self.btn_snapshot = self._mk_btn(snap_lbl, self._save_paused_snapshot)
        self.btn_snapshot.setToolTip(snap_tip)
        if self._is_audio_only:
            self.btn_snapshot.setEnabled(False)
        aux_row.addWidget(self.btn_snapshot)

        open_dir_lbl = str(self._ui_labels.get("open_screenshots_btn") or _i18n_t("trim.open_screenshots_btn"))
        self.btn_open_screenshots = self._mk_btn(open_dir_lbl, self._open_screenshots_dir)
        aux_row.addWidget(self.btn_open_screenshots)

        aux_row.addSpacing(10)
        aux_row.addWidget(QLabel(_i18n_t("trim_qt.lbl_speed")))
        self.rate_combo = QComboBox()
        self.rate_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.rate_combo.setMinimumWidth(68)
        for lbl, val in (("0.5x", 0.5), ("0.75x", 0.75), ("1.0x", 1.0), ("1.25x", 1.25), ("1.5x", 1.5), ("2.0x", 2.0)):
            self.rate_combo.addItem(lbl, val)
        self.rate_combo.setCurrentText("1.0x")
        self.rate_combo.currentIndexChanged.connect(self._on_rate_changed)
        aux_row.addWidget(self.rate_combo)

        aux_row.addSpacing(8)
        aux_row.addWidget(QLabel(_i18n_t("trim_qt.lbl_volume")))
        self.vol_slider = QSlider(Qt.Orientation.Horizontal)
        self.vol_slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(85)
        self.vol_slider.setFixedWidth(100)
        self.vol_slider.valueChanged.connect(lambda v: self.audio_output.setVolume(v / 100.0))
        aux_row.addWidget(self.vol_slider)

        aux_row.addStretch(1)
        self.status_lbl = QLabel(_i18n_t("trim_qt.status_ready"))
        self.status_lbl.setStyleSheet("color: #facc15; font-size: 12px;")
        aux_row.addWidget(self.status_lbl)
        root.addLayout(aux_row)

        # 6. 快捷鍵方案與底部套用列
        bottom_row = QHBoxLayout()
        bottom_row.addWidget(QLabel(_i18n_t("trim_qt.lbl_preset")))
        self.preset_combo = QComboBox()
        self.preset_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for name in ALL_PRESET_NAMES:
            self.preset_combo.addItem(_i18n_loc_builtin("shortcut_preset", name), name)
        if self.shortcut_preset in ALL_PRESET_NAMES:
            self.preset_combo.setCurrentText(_i18n_loc_builtin("shortcut_preset", self.shortcut_preset))
        self.preset_combo.currentTextChanged.connect(self._on_preset_changed)
        bottom_row.addWidget(self.preset_combo)

        ui_labels = self.job.get("ui_labels") if isinstance(self.job.get("ui_labels"), dict) else {}
        custom_btn_txt = str(
            ui_labels.get("custom_shortcuts_btn") or _DEFAULT_QT_SHORTCUT_LABELS["custom_shortcuts_btn"]
        )
        self.btn_custom_shortcuts = self._mk_btn(custom_btn_txt, self._open_custom_shortcuts_dialog)
        bottom_row.addWidget(self.btn_custom_shortcuts)

        bottom_row.addStretch(1)
        cancel_txt = str(ui_labels.get("cancel_btn") or "取消")
        apply_txt = str(ui_labels.get("apply_range_btn") or "套用回清單")
        self.btn_cancel = self._mk_btn(cancel_txt, self.close)
        bottom_row.addWidget(self.btn_cancel)
        self.btn_apply_only = self._mk_btn(apply_txt, self._apply_only, accent=self.pick_range_only)
        bottom_row.addWidget(self.btn_apply_only)
        self.btn_export = self._mk_btn("★ 套用並立即輸出這支 Clip", self._apply_and_export, accent=True)
        bottom_row.addWidget(self.btn_export)
        if self.pick_range_only:
            self.btn_export.setEnabled(False)
            self.btn_export.hide()
        root.addLayout(bottom_row)

        if self.pick_range_only:
            self._cut_mode_tip = ""
        else:
            self._cut_mode_tip = (
                " ｜ ✅ 已啟用精準影格切片（硬體加速）"
                if bool(self.job.get("accurate_cut"))
                else " ｜ ⚠️ 無損模式實際起點可能受關鍵影格影響差 1~4 秒（需精準請勾選主頁「精準影格切片」）"
            )
        self.hint_lbl = QLabel(self._format_bottom_hint_text())
        self.hint_lbl.setWordWrap(True)
        self.hint_lbl.setStyleSheet("color: #64748b; font-size: 11px;")
        root.addWidget(self.hint_lbl)

    def _format_bottom_hint_text(self) -> str:
        return (
            format_shortcut_hint(self._keymap)
            + " ｜ Ctrl+Z 復原 ｜ Ctrl+Y/Ctrl+Shift+Z 重做 ｜ Ctrl+滾輪 縮放 ｜ Alt+滾輪 平移"
            + getattr(self, "_cut_mode_tip", "")
        )

    def _mk_btn(
        self,
        text: str,
        slot: Callable[..., Any],
        *,
        primary: bool = False,
        accent: bool = False,
    ) -> QPushButton:
        btn = QPushButton(text)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        btn.clicked.connect(slot)
        if primary:
            btn.setProperty("role", "primary")
        elif accent:
            btn.setProperty("role", "accent")
        return btn

    def _apply_dark_theme(self) -> None:
        self.setStyleSheet(
            """
            QMainWindow, QWidget {
                background-color: #0f131a;
                color: #e2e8f0;
                font-family: "Microsoft JhengHei UI", "Segoe UI", sans-serif;
                font-size: 13px;
            }
            QLineEdit, QComboBox {
                background-color: #1e2430;
                border: 1px solid #334155;
                border-radius: 5px;
                padding: 4px 8px;
                color: #f8fafc;
            }
            QLineEdit:focus {
                border-color: #38bdf8;
            }
            QPushButton {
                background-color: #1e293b;
                border: 1px solid #334155;
                border-radius: 5px;
                padding: 5px 10px;
                color: #e2e8f0;
            }
            QPushButton:hover {
                background-color: #334155;
            }
            QPushButton:disabled {
                background-color: #141923;
                border-color: #1e293b;
                color: #475569;
            }
            QPushButton[role="primary"] {
                background-color: #0284c7;
                border-color: #0369a1;
                color: #ffffff;
                font-weight: bold;
            }
            QPushButton[role="primary"]:hover {
                background-color: #0ea5e9;
            }
            QPushButton[role="accent"] {
                background-color: #16a34a;
                border-color: #15803d;
                color: #ffffff;
                font-weight: bold;
            }
            QPushButton[role="accent"]:hover {
                background-color: #22c55e;
            }
            """
        )

    def nativeEvent(self, eventType: Any, message: Any) -> Any:
        """從 Windows 訊息層攔截單獨按 Alt 觸發的 SC_KEYMENU (0xF100)，徹底防止視窗進入選單模式卡住"""
        if os.name == "nt" and eventType in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            try:
                from ctypes import wintypes

                msg = wintypes.MSG.from_address(int(message))
                # WM_SYSCOMMAND = 0x0112, SC_KEYMENU = 0xF100
                if msg.message == 0x0112 and (int(msg.wParam) & 0xFFF0) == 0xF100:
                    return True, 0
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        etype = event.type()
        if watched is self.title_edit:
            if etype == QEvent.Type.FocusIn:
                self._ime_guard.enable_ime(self._ime_target)
            elif etype == QEvent.Type.FocusOut:
                self._ime_guard.disable_ime(self._ime_target)
            elif etype == QEvent.Type.KeyPress:
                ke = event  # type: ignore[assignment]
                if ke.key() in (int(Qt.Key.Key_Escape), int(Qt.Key.Key_Return), int(Qt.Key.Key_Enter)):
                    self.title_edit.clearFocus()
                    self.setFocus()
                    return True
            return super().eventFilter(watched, event)

        # 全視窗統一攔截 Ctrl+滾輪 / Alt+滾輪：直讀硬體按鍵狀態，Alt↔Ctrl 毫秒級無縫秒切絕不卡鍵
        if etype == QEvent.Type.Wheel:
            we = event  # type: ignore[assignment]
            ctrl_down, alt_down = _get_live_ctrl_alt(we.modifiers())
            delta = we.angleDelta().y()
            if delta == 0:
                delta = we.angleDelta().x()
            if delta != 0:
                if ctrl_down:
                    if watched is self.timeline:
                        anchor = self.timeline._x_to_sec(float(we.position().x()))
                    else:
                        anchor = self.playhead_sec
                    self._on_timeline_zoom(anchor, 0.80 if delta > 0 else 1.25)
                    we.accept()
                    return True
                if alt_down:
                    span = max(1.0, self.view_end - self.view_start)
                    step = span * 0.16
                    self._on_timeline_pan(-step if delta > 0 else step)
                    we.accept()
                    return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self.title_edit.hasFocus():
            super().keyPressEvent(event)
            return
        if event.key() == Qt.Key.Key_Escape:
            try:
                self.player.stop()
            except Exception:
                pass
            event.accept()
            self.close()
            return
        mods = event.modifiers()
        ctrl_on = bool(mods & Qt.KeyboardModifier.ControlModifier)
        alt_on = bool(mods & Qt.KeyboardModifier.AltModifier)
        shift_on = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        if ctrl_on and not alt_on:
            if event.key() == Qt.Key.Key_Z:
                if shift_on:
                    self._redo()
                else:
                    self._undo()
                event.accept()
                return
            if event.key() == Qt.Key.Key_Y and not shift_on:
                self._redo()
                event.accept()
                return
        combo = qt_key_event_to_combo(event)
        if not combo:
            super().keyPressEvent(event)
            return
        matched = match_shortcut_action(combo, self._keymap)
        if not matched:
            super().keyPressEvent(event)
            return
        action, boosted = matched
        step = 5.0 if boosted else 1.0
        self._dispatch_shortcut_action(action, step)
        event.accept()

    def _dispatch_shortcut_action(self, action: str, step: float) -> None:
        if action in ("play_pause", "play_pause_alt"):
            self._toggle_play()
        elif action == "mark_in":
            self._mark_in()
        elif action == "mark_out":
            self._mark_out()
        elif action == "seek_back":
            self._seek_to(max(0.0, self.playhead_sec - step), auto_play=False)
        elif action == "seek_fwd":
            self._seek_to(min(self.video_dur, self.playhead_sec + step), auto_play=False)
        elif action == "start_back":
            self._nudge_start(-step)
        elif action == "start_fwd":
            self._nudge_start(step)
        elif action == "end_back":
            self._nudge_end(-step)
        elif action == "end_fwd":
            self._nudge_end(step)
        elif action == "preview_head":
            self._preview_head()
        elif action == "preview_tail":
            self._preview_tail()
        elif action == "jump_start":
            self._seek_to(self.start_sec, auto_play=False)
        elif action == "jump_end":
            self._seek_to(self.end_sec, auto_play=False)
        elif action == "apply":
            self._apply_only()

    def _sync_shortcut_ui(self) -> None:
        self._keymap = get_effective_keymap(self.shortcut_preset, self.custom_shortcuts)
        if hasattr(self, "btn_mark_in"):
            self.btn_mark_in.setText(f"設目前點為起點 ({self._keymap.get('mark_in', 'I')})")
        if hasattr(self, "btn_mark_out"):
            self.btn_mark_out.setText(f"設目前點為終點 ({self._keymap.get('mark_out', 'O')})")
        if hasattr(self, "hint_lbl"):
            self.hint_lbl.setText(self._format_bottom_hint_text())

    def apply_custom_shortcuts(self, new_map: Dict[str, str]) -> None:
        """套用新的自訂快捷鍵表並立即切換為 PRESET_CUSTOM，同步更新提示字與按鍵對照表。"""
        cleaned: Dict[str, str] = {}
        for act, _lbl, _boost in TRIM_ACTIONS:
            val = str(new_map.get(act, "")).strip()
            if val:
                cleaned[act] = val
        self.custom_shortcuts = cleaned
        self.shortcut_preset = PRESET_CUSTOM
        self._shortcuts_modified = (
            self.shortcut_preset != self._initial_shortcut_preset
            or dict(self.custom_shortcuts) != self._initial_custom_shortcuts
        )
        if hasattr(self, "preset_combo"):
            self.preset_combo.blockSignals(True)
            try:
                if PRESET_CUSTOM in ALL_PRESET_NAMES:
                    self.preset_combo.setCurrentText(_i18n_loc_builtin("shortcut_preset", PRESET_CUSTOM))
            finally:
                self.preset_combo.blockSignals(False)
        self._sync_shortcut_ui()

    def _refresh_video_preview(
        self,
        pos_ms: Optional[int] = None,
        *,
        resume_playing: bool = False,
    ) -> None:
        """彈窗關閉或重繪後強制刷新影片預覽影格，並依先前狀態恢復播放。"""
        target_ms = (
            max(0, int(pos_ms))
            if pos_ms is not None
            else max(0, int(self.player.position() or round(self.playhead_sec * 1000)))
        )
        if hasattr(self, "video_widget") and hasattr(self.video_widget, "force_repaint"):
            self.video_widget.force_repaint()

        def _do_refresh() -> None:
            try:
                if self.player.source().isValid():
                    if resume_playing:
                        self.player.setPosition(target_ms)
                        self.player.play()
                    else:
                        if target_ms > 0:
                            self.player.setPosition(max(0, target_ms - 1))
                        self.player.setPosition(target_ms)
                if hasattr(self, "video_widget") and hasattr(self.video_widget, "force_repaint"):
                    self.video_widget.force_repaint()
            except Exception:
                pass

        def _do_repaint_only() -> None:
            try:
                if hasattr(self, "video_widget") and hasattr(self.video_widget, "force_repaint"):
                    self.video_widget.force_repaint()
            except Exception:
                pass

        QTimer.singleShot(0, _do_refresh)
        QTimer.singleShot(60, _do_repaint_only)

    def _open_custom_shortcuts_dialog(self) -> None:
        was_playing = self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        cur_pos_ms = max(0, int(self.player.position() or round(self.playhead_sec * 1000)))
        if was_playing:
            self.player.pause()
        if hasattr(self, "video_widget") and hasattr(self.video_widget, "force_repaint"):
            self.video_widget.force_repaint()

        ui_labels = self.job.get("ui_labels") if isinstance(self.job.get("ui_labels"), dict) else {}
        dlg = QtShortcutConfigDialog(self, self._keymap, ui_labels=ui_labels)
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted and isinstance(dlg.result_keymap, dict):
                self.apply_custom_shortcuts(dlg.result_keymap)
        finally:
            self._ime_guard.disable_ime(self._ime_target)
            self.setFocus()
            self._refresh_video_preview(cur_pos_ms, resume_playing=was_playing)

    def _on_preset_changed(self, preset_name: str) -> None:
        self.shortcut_preset = _i18n_canon_builtin("shortcut_preset", preset_name)
        self._shortcuts_modified = (
            self.shortcut_preset != self._initial_shortcut_preset
            or dict(self.custom_shortcuts) != self._initial_custom_shortcuts
        )
        self._sync_shortcut_ui()

    def _on_rate_changed(self) -> None:
        rate = float(self.rate_combo.currentData() or 1.0)
        self.player.setPlaybackRate(rate)

    def _disable_window_ime_safe(self) -> None:
        try:
            self._ime_guard.disable_ime(self._ime_target)
        except Exception:
            pass

    def _on_media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        if self._initial_seek_done:
            return
        if status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ):
            self._initial_seek_done = True
            self._apply_initial_frame_preload()

    def _ensure_initial_frame_loaded(self) -> None:
        if self._initial_seek_done:
            return
        status = self.player.mediaStatus()
        if status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ):
            self._initial_seek_done = True
            self._apply_initial_frame_preload()

    def _apply_initial_frame_preload(self) -> None:
        """媒體正式載入完成後才預載首幀；若起點為 0 秒僅 pause() 避免多餘 seek(0) 與 FFmpeg backend 搶鎖。"""
        sec = max(0.0, min(self.video_dur, float(self.initial_playhead_sec)))
        self.playhead_sec = sec
        self._play_stop_sec = None
        if sec > 0.05:
            self.player.setPosition(int(sec * 1000))
        self.player.pause()
        self.status_lbl.setText(f"已定位：{_fmt_ts(sec)}")
        self._sync_ui_labels()

    def _on_duration_changed(self, dur_ms: int) -> None:
        if dur_ms > 0:
            real_dur = dur_ms / 1000.0
            self.video_dur = max(self.video_dur, real_dur)
            if (
                self._was_clamped_on_init
                and not self._user_modified_range
                and self._requested_start_sec < self.video_dur
            ):
                new_s, new_e, new_ph, still_clamped = clamp_trim_range(
                    self._requested_start_sec,
                    self._requested_end_sec,
                    self._requested_playhead_sec,
                    self.video_dur,
                )
                self.start_sec = new_s
                self.end_sec = new_e
                self.initial_playhead_sec = new_ph
                self.playhead_sec = new_ph
                self.view_start = max(0.0, min(new_s, new_ph) - 35.0)
                self.view_end = min(self.video_dur, max(new_e, new_ph) + 35.0)
                self._was_clamped_on_init = still_clamped
                if not still_clamped and self.warning_lbl is not None:
                    self.warning_lbl.hide()
                if self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                    if new_ph > 0.05:
                        self.player.setPosition(int(new_ph * 1000))
                    self.status_lbl.setText(f"已定位：{_fmt_ts(new_ph)}")
                self._load_waveform_async(clear_existing=True)
            else:
                self.view_end = min(self.video_dur, max(self.view_end, self.end_sec + 10.0))
            self._sync_ui_labels()

    def _on_playback_state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.btn_play.setText("❚❚ 暫停" if playing else "▶ 播放")
        if hasattr(self, "btn_snapshot"):
            self.btn_snapshot.setEnabled((not playing) and (not self._is_audio_only) and (not getattr(self, "_snapshot_busy", False)))

    def _save_paused_snapshot(self) -> None:
        """影片暫停時下載目前時間點截圖並回報檔名；播放中禁用並提示先暫停。"""
        if self._is_audio_only:
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.status_lbl.setText(str(self._ui_labels.get("snapshot_pause_hint") or _i18n_t("trim.snapshot_pause_hint")))
            return
        if getattr(self, "_snapshot_busy", False):
            return
        self._snapshot_busy = True
        if hasattr(self, "btn_snapshot"):
            self.btn_snapshot.setEnabled(False)
        self.status_lbl.setText(str(self._ui_labels.get("snapshot_busy") or _i18n_t("trim.snapshot_busy")))
        target_sec = float(self.playhead_sec)
        target_video = self.video_path

        def _worker() -> None:
            try:
                out_path = capture_paused_frame_snapshot(target_video, target_sec)
                self._snapshot_done.emit(True, out_path.name)
            except Exception as exc:
                self._snapshot_done.emit(False, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    def _open_screenshots_dir(self) -> None:
        try:
            _open_folder_in_file_manager(get_default_screenshots_dir())
        except Exception as exc:
            self.status_lbl.setText(str(exc))

    def _on_snapshot_done(self, ok: bool, detail: str) -> None:
        self._snapshot_busy = False
        playing = self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        if hasattr(self, "btn_snapshot"):
            self.btn_snapshot.setEnabled((not playing) and (not self._is_audio_only))
        if ok:
            tpl = str(self._ui_labels.get("snapshot_saved_dir") or "")
            msg = (
                tpl.replace("{dirname}", "screenshots").replace("{filename}", detail)
                if tpl
                else _i18n_t("trim.snapshot_saved_dir", dirname="screenshots", filename=detail)
            )
            self.status_lbl.setText(msg)
        else:
            tpl = str(self._ui_labels.get("snapshot_failed") or "")
            msg = tpl.replace("{error}", detail) if tpl else _i18n_t("trim.snapshot_failed", error=detail)
            self.status_lbl.setText(msg)

    def _on_ui_tick(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            cur = self.player.position() / 1000.0
            self.playhead_sec = cur
            if self._play_stop_sec is not None and cur >= self._play_stop_sec:
                self.player.pause()
                self._play_stop_sec = None
                self.status_lbl.setText(f"已達區間終點 {_fmt_ts(cur)}")
            self.timeline.set_range(
                self.view_start,
                self.view_end,
                self.start_sec,
                self.end_sec,
                self.playhead_sec,
            )

    def _load_waveform_async(self, *, clear_existing: bool = False) -> None:
        self._wave_gen += 1
        gen = self._wave_gen
        vs, ve = self.view_start, self.view_end
        if clear_existing or not self.timeline.waveform:
            self.timeline.set_waveform([], loading=True, wave_start=vs, wave_end=ve)

        def _worker() -> None:
            peaks = _extract_waveform_peaks(self.video_path, vs, ve, bins=360)
            self._wave_signals.ready.emit(gen, peaks, vs, ve)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_waveform_ready(self, gen: int, peaks: List[float], vs: float, ve: float) -> None:
        if gen == self._wave_gen:
            self.timeline.set_waveform(peaks, loading=False, wave_start=vs, wave_end=ve)

    def is_range_valid(self) -> bool:
        return is_valid_trim_range(self.start_sec, self.end_sec)

    def _invalid_range_hint(self) -> str:
        ui_labels = self.job.get("ui_labels") if isinstance(self.job.get("ui_labels"), dict) else {}
        return str(ui_labels.get("invalid_range_hint") or _DEFAULT_QT_SHORTCUT_LABELS["invalid_range_hint"])

    def _sync_ui_labels(self) -> None:
        valid = self.is_range_valid()
        state_changed = valid != self._last_valid_ui_state
        self._last_valid_ui_state = valid
        self.start_lbl.setText(f"起點：{_fmt_ts(self.start_sec)}")
        self.end_lbl.setText(f"終點：{_fmt_ts(self.end_sec)}")
        if valid:
            self.dur_lbl.setText(f"長度：{max(0.0, self.end_sec - self.start_sec):.2f} 秒")
            if state_changed:
                self.dur_lbl.setStyleSheet("color: #4ade80; font-family: Consolas; font-weight: bold;")
                if hasattr(self, "status_lbl"):
                    self.status_lbl.setStyleSheet("color: #facc15; font-size: 12px;")
        else:
            warn_txt = self._invalid_range_hint()
            self.dur_lbl.setText(warn_txt)
            if hasattr(self, "status_lbl"):
                self.status_lbl.setText(warn_txt)
            if state_changed:
                self.dur_lbl.setStyleSheet("color: #f87171; font-weight: bold;")
                if hasattr(self, "status_lbl"):
                    self.status_lbl.setStyleSheet("color: #f87171; font-size: 12px; font-weight: bold;")
        if hasattr(self, "btn_apply_only"):
            self.btn_apply_only.setEnabled(valid)
        if hasattr(self, "btn_export"):
            self.btn_export.setEnabled(valid and not self.pick_range_only)
        self.timeline.set_range(
            self.view_start,
            self.view_end,
            self.start_sec,
            self.end_sec,
            self.playhead_sec,
        )

    def _seek_to(self, sec: float, *, auto_play: bool = False, stop_at: Optional[float] = None) -> None:
        sec = max(0.0, min(self.video_dur, sec))
        self.playhead_sec = sec
        self._play_stop_sec = stop_at
        self.player.setPosition(int(sec * 1000))
        if auto_play:
            self.player.play()
            end_desc = _fmt_ts(stop_at) if stop_at is not None else _fmt_ts(self.video_dur)
            self.status_lbl.setText(f"60fps 播放中：{_fmt_ts(sec)} ~ {end_desc}")
        else:
            self.player.pause()
            self.status_lbl.setText(f"已定位：{_fmt_ts(sec)}")
        self._sync_ui_labels()

    def _on_timeline_start_drag(self, new_s: float) -> None:
        self._user_modified_range = True
        self.start_sec = max(0.0, min(self.video_dur, new_s))
        self._seek_to(self.start_sec, auto_play=False)

    def _on_timeline_end_drag(self, new_e: float) -> None:
        self._user_modified_range = True
        self.end_sec = max(0.0, min(self.video_dur, new_e))
        self._seek_to(self.end_sec, auto_play=False)

    def _on_timeline_scrub(self, sec: float, start_playing: bool) -> None:
        stop_at = self.end_sec if (start_playing and self.is_range_valid() and sec < self.end_sec) else None
        self._seek_to(sec, auto_play=start_playing, stop_at=stop_at)

    def _toggle_play(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
            self.status_lbl.setText(f"已暫停：{_fmt_ts(self.playhead_sec)}")
        else:
            if self.is_range_valid():
                start_at = self.playhead_sec
                if start_at >= self.end_sec - 0.1 or start_at < self.start_sec - 0.1:
                    start_at = self.start_sec
                self._seek_to(start_at, auto_play=True, stop_at=self.end_sec)
            else:
                self._seek_to(self.playhead_sec, auto_play=True, stop_at=None)

    def _preview_head(self) -> None:
        s = max(0.0, self.start_sec - 5.0)
        e = min(self.video_dur, max(self.start_sec + 5.0, s + 5.0))
        if s < self.view_start:
            self.view_start = max(0.0, s - 5.0)
            self._sync_ui_labels()
        self._seek_to(s, auto_play=True, stop_at=e)

    def _preview_tail(self) -> None:
        s = self.end_sec
        e = min(self.video_dur, self.end_sec + 5.0)
        if e <= s + 0.1:
            self.status_lbl.setText(_i18n_t("trim_qt.end_of_video"))
            return
        if e > self.view_end:
            self.view_end = min(self.video_dur, e + 5.0)
            self._sync_ui_labels()
        self._seek_to(s, auto_play=True, stop_at=e)

    def _sync_undo_redo_buttons(self) -> None:
        if hasattr(self, "btn_undo"):
            self.btn_undo.setEnabled(bool(self._undo_stack))
        if hasattr(self, "btn_redo"):
            self.btn_redo.setEnabled(bool(self._redo_stack))

    def _push_undo_state(self) -> None:
        snap = (round(self.start_sec, 4), round(self.end_sec, 4))
        if self._undo_stack and self._undo_stack[-1] == snap:
            return
        self._undo_stack.append(snap)
        if len(self._undo_stack) > 50:
            del self._undo_stack[:-50]
        self._redo_stack.clear()
        self._sync_undo_redo_buttons()

    def _undo(self) -> None:
        if not self._undo_stack:
            self.status_lbl.setText(_i18n_t("trim_qt.no_undo"))
            return
        prev_s, prev_e = self._undo_stack.pop()
        cur_snap = (round(self.start_sec, 4), round(self.end_sec, 4))
        self._redo_stack.append(cur_snap)
        if len(self._redo_stack) > 50:
            del self._redo_stack[:-50]
        changed_target = prev_s if abs(prev_s - self.start_sec) >= abs(prev_e - self.end_sec) else prev_e
        self.start_sec = prev_s
        self.end_sec = prev_e
        self._ensure_view_covers()
        self._seek_to(changed_target, auto_play=False)
        self.status_lbl.setText(f"↶ 已復原上一步：{_fmt_ts(prev_s)} ~ {_fmt_ts(prev_e)}")
        self._sync_undo_redo_buttons()

    def _redo(self) -> None:
        if not self._redo_stack:
            self.status_lbl.setText(_i18n_t("trim_qt.no_redo"))
            return
        next_s, next_e = self._redo_stack.pop()
        cur_snap = (round(self.start_sec, 4), round(self.end_sec, 4))
        self._undo_stack.append(cur_snap)
        if len(self._undo_stack) > 50:
            del self._undo_stack[:-50]
        changed_target = next_s if abs(next_s - self.start_sec) >= abs(next_e - self.end_sec) else next_e
        self.start_sec = next_s
        self.end_sec = next_e
        self._ensure_view_covers()
        self._seek_to(changed_target, auto_play=False)
        self.status_lbl.setText(f"↷ 已取消復原（重做）：{_fmt_ts(next_s)} ~ {_fmt_ts(next_e)}")
        self._sync_undo_redo_buttons()

    def _mark_in(self) -> None:
        self._user_modified_range = True
        new_s = max(0.0, min(self.video_dur, self.playhead_sec))
        if abs(new_s - self.start_sec) > 1e-4:
            self._push_undo_state()
        self.start_sec = new_s
        self._ensure_view_covers()
        if self.is_range_valid():
            self.status_lbl.setText(f"已設起點 (IN)：{_fmt_ts(new_s)}")
        self._sync_ui_labels()

    def _mark_out(self) -> None:
        self._user_modified_range = True
        new_e = max(0.0, min(self.video_dur, self.playhead_sec))
        if abs(new_e - self.end_sec) > 1e-4:
            self._push_undo_state()
        self.end_sec = new_e
        self._ensure_view_covers()
        if self.is_range_valid():
            self.status_lbl.setText(f"已設終點 (OUT)：{_fmt_ts(new_e)}")
        self._sync_ui_labels()

    def _nudge_start(self, delta: float) -> None:
        self._user_modified_range = True
        new_s = max(0.0, min(self.video_dur, self.start_sec + delta))
        if abs(new_s - self.start_sec) > 1e-4:
            self._push_undo_state()
        self.start_sec = new_s
        self._ensure_view_covers()
        self._seek_to(new_s, auto_play=False)

    def _nudge_end(self, delta: float) -> None:
        self._user_modified_range = True
        new_e = max(0.0, min(self.video_dur, self.end_sec + delta))
        if abs(new_e - self.end_sec) > 1e-4:
            self._push_undo_state()
        self.end_sec = new_e
        self._ensure_view_covers()
        self._seek_to(new_e, auto_play=False)

    def _ensure_view_covers(self) -> None:
        changed = False
        lo = min(self.start_sec, self.end_sec)
        hi = max(self.start_sec, self.end_sec)
        if lo < self.view_start + 5.0:
            self.view_start = max(0.0, lo - 25.0)
            changed = True
        if hi > self.view_end - 5.0:
            self.view_end = min(self.video_dur, hi + 25.0)
            changed = True
        if changed:
            self._load_waveform_async()

    def _narrow_view(self) -> None:
        """縮窄時間軸視角（聚焦放大，便於精準對齊氣口）"""
        anchor = (
            self.playhead_sec
            if (self.view_start <= self.playhead_sec <= self.view_end)
            else (self.start_sec + self.end_sec) * 0.5
        )
        self._on_timeline_zoom(anchor, 0.55)

    def _expand_view(self) -> None:
        self.view_start = max(0.0, self.view_start - 60.0)
        self.view_end = min(self.video_dur, self.view_end + 60.0)
        self._sync_ui_labels()
        self._load_waveform_async()

    def wheelEvent(self, event: QWheelEvent) -> None:
        """視窗任意處按住 Ctrl+滾輪 放大縮小視角、Alt+滾輪 左右平移時間軸"""
        ctrl_down, alt_down = _get_live_ctrl_alt(event.modifiers())
        delta = event.angleDelta().y()
        if delta == 0:
            delta = event.angleDelta().x()
        if delta != 0 and ctrl_down:
            self._on_timeline_zoom(self.playhead_sec, 0.80 if delta > 0 else 1.25)
            event.accept()
            return
        if delta != 0 and alt_down:
            span = max(1.0, self.view_end - self.view_start)
            step = span * 0.16
            self._on_timeline_pan(-step if delta > 0 else step)
            event.accept()
            return
        super().wheelEvent(event)

    def _on_timeline_zoom(self, anchor_sec: float, factor: float) -> None:
        span = max(1.0, self.view_end - self.view_start)
        min_span = min(4.0, self.video_dur)
        new_span = max(min_span, min(self.video_dur, span * factor))
        ratio = (anchor_sec - self.view_start) / span
        ratio = max(0.0, min(1.0, ratio))
        new_vs = anchor_sec - new_span * ratio
        new_ve = new_vs + new_span
        if new_vs < 0.0:
            new_vs = 0.0
            new_ve = min(self.video_dur, new_span)
        if new_ve > self.video_dur:
            new_ve = self.video_dur
            new_vs = max(0.0, self.video_dur - new_span)
        self.view_start = new_vs
        self.view_end = max(new_vs + 1.0, new_ve)
        self._sync_ui_labels()
        self.status_lbl.setText(f"視角縮放：{_fmt_ts(self.view_start)} ~ {_fmt_ts(self.view_end)}（寬 {self.view_end - self.view_start:.0f}s）")
        self._wave_debounce_timer.start()

    def _on_timeline_pan(self, delta_sec: float) -> None:
        span = max(1.0, self.view_end - self.view_start)
        new_vs = self.view_start + delta_sec
        if new_vs < 0.0:
            new_vs = 0.0
        if new_vs + span > self.video_dur:
            new_vs = max(0.0, self.video_dur - span)
        self.view_start = new_vs
        self.view_end = min(self.video_dur, new_vs + span)
        self._sync_ui_labels()
        self.status_lbl.setText(f"平移時間軸：{_fmt_ts(self.view_start)} ~ {_fmt_ts(self.view_end)}")
        self._wave_debounce_timer.start()

    def build_result_payload(self, action: str) -> Dict[str, Any]:
        return {
            "action": action,
            "start_sec": round(self.start_sec, 2),
            "end_sec": round(self.end_sec, 2),
            "title": self.title_edit.text().strip(),
            "shortcut_preset": self.shortcut_preset,
            "custom_shortcuts": dict(self.custom_shortcuts),
        }

    def _save_result(self, action: str) -> None:
        self.result_payload = self.build_result_payload(action)
        if self.result_path is not None:
            tmp_path = self.result_path.with_name(f"{self.result_path.name}.{os.getpid()}.tmp")
            try:
                tmp_path.write_text(
                    json.dumps(self.result_payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                os.replace(str(tmp_path), str(self.result_path))
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _apply_only(self) -> None:
        if not self.is_range_valid():
            self._sync_ui_labels()
            return
        self._save_result("apply")
        self.close()

    def _apply_and_export(self) -> None:
        if self.pick_range_only or not self.is_range_valid():
            self._sync_ui_labels()
            return
        self._save_result("apply_and_export")
        self.close()

    def closeEvent(self, event: Any) -> None:
        self._ui_timer.stop()
        self._wave_debounce_timer.stop()
        app_inst = QApplication.instance()
        if app_inst is not None:
            try:
                app_inst.removeEventFilter(self)
            except Exception:
                pass
        try:
            self.player.stop()
            self.player.setSource(QUrl())
        except Exception:
            pass
        if self.result_payload.get("action") not in ("apply", "apply_and_export"):
            self.result_payload = self.build_result_payload("cancel")
            if self.result_path is not None and (not self.result_path.is_file() or self._shortcuts_modified):
                self._save_result("cancel")
        super().closeEvent(event)


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2:
        print("Usage: python trim_qt.py <job_json> <result_json>", file=sys.stderr)
        return 2

    job_path = Path(args[0])
    res_path = Path(args[1])
    job = json.loads(job_path.read_text(encoding="utf-8"))

    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("VTPulse.DesktopApp.1")
        except Exception:
            pass

    app = QApplication.instance() or QApplication(sys.argv)
    app_icon = None
    try:
        from PySide6.QtGui import QIcon
        ico_p = Path(__file__).resolve().parent / "assets" / "vtpulse.ico"
        png_p = Path(__file__).resolve().parent / "assets" / "vtpulse.png"
        icon_file = ico_p if ico_p.is_file() else (png_p if png_p.is_file() else None)
        if icon_file is not None:
            app_icon = QIcon(str(icon_file))
            app.setWindowIcon(app_icon)
    except Exception:
        app_icon = None

    win = QtTrimWindow(job, result_path=res_path)
    if app_icon is not None:
        win.setWindowIcon(app_icon)
    # 置中顯示於螢幕正中央
    try:
        screen = app.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            win.move(
                avail.x() + max(0, (avail.width() - win.width()) // 2),
                avail.y() + max(0, (avail.height() - win.height()) // 2),
            )
    except Exception:
        pass
    win.show()
    ready_file_str = str(job.get("ready_file") or "").strip()
    if ready_file_str:
        try:
            Path(ready_file_str).write_text("ready", encoding="ascii")
        except OSError:
            pass
    if "--auto-close-ms" in args:
        idx = args.index("--auto-close-ms")
        ms = int(args[idx + 1]) if idx + 1 < len(args) else 300
        QTimer.singleShot(ms, win._apply_only)
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())

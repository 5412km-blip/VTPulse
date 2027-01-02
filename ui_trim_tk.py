"""ui_trim_tk.py - Tkinter 剪裁視窗（ClipTrimDialog）與快捷鍵設定視窗"""



from __future__ import annotations



import os
from i18n import (
    canonicalize_builtin_name,
    localize_builtin_name,
    t,
    tr_log,
    tr_text,
)
import queue

import shutil

import subprocess
import sys

import tempfile

import threading

import time

import tkinter as tk



from bot import (

    format_seconds,

    get_ffmpeg_bin,

)

from media_ops import (

    _find_ffplay_bin,

    _no_win_popen_kwargs,

    cut_audio_clip_lossless,

    cut_clip_lossless,

    estimate_clips_output_bytes,

    extract_waveform_peaks,

    get_video_duration,

    grab_video_frame_ppm,

)
from models import HighlightClip

from nle_export import build_clip_comment

from pathlib import Path

from tkinter import (

    colorchooser,

    filedialog,

    messagebox,

    scrolledtext,

    ttk,

)

from trim_shortcuts import (

    ALL_PRESET_NAMES,

    PRESET_CUSTOM,

    PRESET_DAVINCI,

    SHORTCUT_PRESETS,

    TRIM_ACTIONS,

    WinImeGuard,

    format_hms_clock,
    format_shortcut_hint,

    get_effective_keymap,

    is_valid_trim_range,

    match_shortcut_action,
    clamp_trim_range,

    normalize_event_to_combo,

)

from typing import (

    Any,

    Callable,

    List,

    Optional,

    Sequence,

)


def _calculate_trim_window_layout(work_area: tuple[int, int, int, int]) -> tuple[int, int, int, int, int, int]:
    """依工作區計算完整視窗幾何與約 16:9 的大型預覽畫布尺寸。"""
    left, top, right, bottom = work_area
    area_w = max(1, int(right - left))
    area_h = max(1, int(bottom - top))
    width = min(max(940, int(area_w * 0.68)), max(320, area_w - 24))
    height = min(max(750, int(area_h * 0.94)), max(320, area_h - 24))
    width = min(area_w, max(320, width))
    height = min(area_h, max(320, height))
    x = left + max(0, (area_w - width) // 2)
    y = top + max(0, (area_h - height) // 2)
    preview_h = max(90, min(480, int(height * 0.48)))
    preview_w = min(max(160, area_w - 48), int(preview_h * 16 / 9))
    preview_h = min(preview_h, int(preview_w * 9 / 16))
    return width, height, x, y, max(160, preview_w), max(90, preview_h)



class ShortcutConfigDialog(tk.Toplevel):

    """自訂剪裁快捷鍵對話框（支援點選錄製按鍵、防中文輸入法干擾、套用達芬奇／PR／FCP 基底預設）"""



    def __init__(

        self,

        parent: tk.Misc,

        current_keymap: dict[str, str],

        on_save: Callable[[dict[str, str]], None],

    ) -> None:

        super().__init__(parent)

        self.withdraw()

        self.title(t("trim.shortcut_dialog_title"))

        self.transient(parent)

        self.grab_set()



        self._keymap: dict[str, str] = dict(current_keymap)
        self._initial_keymap: dict[str, str] = dict(current_keymap)

        self._on_save = on_save

        self._recording_action: Optional[str] = None

        self._ime_guard = WinImeGuard()

        self._key_vars: dict[str, tk.StringVar] = {}

        self._row_btns: dict[str, ttk.Button] = {}



        self._build_ui()
        self._update_dirty_state()
        self.protocol("WM_DELETE_WINDOW", self._request_close)
        self.bind("<Escape>", self._on_escape_key)

        self.bind("<KeyPress>", self._on_record_keypress)

        self.update_idletasks()
        if hasattr(self, "_list_canvas") and hasattr(self, "_list_inner"):
            self._list_canvas.configure(
                width=520,
                height=min(360, max(240, self._list_inner.winfo_reqheight() + 8)),
            )
        fit_fn = getattr(parent, "_fit_dialog_to_content", None) or getattr(
            getattr(parent, "app", None), "_fit_dialog_to_content", None
        )
        if callable(fit_fn):
            fit_fn(self, min_w=520, max_w=680, min_h=420, max_h=680)
        else:
            w = max(520, min(680, self.winfo_reqwidth() + 24))
            h = max(420, min(680, self.winfo_reqheight() + 24))
            self.geometry(f"{w}x{h}")
            self.minsize(500, 420)
            self.deiconify()

        self._ime_guard.disable_ime(self)

        self.focus_set()



    def _build_ui(self) -> None:

        top = ttk.Frame(self)

        top.pack(fill="x", padx=12, pady=(10, 6))

        ttk.Label(top, text="快速載入基底預設：").pack(side="left")

        for preset_name in SHORTCUT_PRESETS:

            short_lbl = preset_name.split("（")[0]

            ttk.Button(

                top,

                text=short_lbl,

                command=lambda p=preset_name: self._load_base_preset(p),

            ).pack(side="left", padx=3)



        self.status_var = tk.StringVar(value="點擊任一「設定按鍵」按鈕，再直接按下鍵盤按鍵（不受中文輸入法影響；按 Esc 取消錄製）")

        ttk.Label(self, textvariable=self.status_var, foreground="#1a5fb4", wraplength=520).pack(

            anchor="w", padx=12, pady=(0, 6)

        )



        bottom = ttk.Frame(self)

        bottom.pack(side="bottom", fill="x", padx=12, pady=(8, 10))

        # 可捲動動作清單

        list_wrap = ttk.Frame(self)

        list_wrap.pack(side="top", fill="both", expand=True, padx=12, pady=2)

        canvas = tk.Canvas(list_wrap, highlightthickness=0)

        sb = ttk.Scrollbar(list_wrap, orient="vertical", command=canvas.yview)

        inner = ttk.Frame(canvas)

        self._list_canvas = canvas

        self._list_inner = inner

        inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))

        canvas.create_window((0, 0), window=inner, anchor="nw")

        canvas.configure(yscrollcommand=sb.set)

        wheel_bindings = []
        def _scroll_shortcuts(event: tk.Event) -> str:
            units = int(-getattr(event, "delta", 0) / 120)
            if getattr(event, "num", None) == 4:
                units = -3
            elif getattr(event, "num", None) == 5:
                units = 3
            if units:
                canvas.yview_scroll(units, "units")
            return "break"
        def _enter_shortcuts(_event: Optional[tk.Event] = None) -> None:
            if not wheel_bindings:
                root = list_wrap._root()
                for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                    wheel_bindings.append((root, seq, root.bind_all(seq, _scroll_shortcuts, add="+")))
        def _leave_shortcuts(_event: Optional[tk.Event] = None) -> None:
            while wheel_bindings:
                root, seq, funcid = wheel_bindings.pop()
                try:
                    root._unbind(("bind", "all", seq), funcid)
                except Exception:
                    pass
        list_wrap.bind("<Enter>", _enter_shortcuts, add="+")
        list_wrap.bind("<Leave>", _leave_shortcuts, add="+")
        list_wrap.bind("<Destroy>", lambda event: _leave_shortcuts() if event.widget is list_wrap else None, add="+")
        canvas.pack(side="left", fill="both", expand=True)

        sb.pack(side="right", fill="y")



        for row_idx, (act_id, label, _boost) in enumerate(TRIM_ACTIONS):

            ttk.Label(inner, text=label, width=30, anchor="w").grid(row=row_idx, column=0, padx=(4, 8), pady=3, sticky="w")

            kv = tk.StringVar(value=self._keymap.get(act_id, ""))

            self._key_vars[act_id] = kv

            ttk.Label(

                inner,

                textvariable=kv,

                width=14,

                anchor="center",

                font=("Consolas", 10, "bold"),

                relief="groove",

            ).grid(row=row_idx, column=1, padx=6, pady=3)

            btn = ttk.Button(

                inner,

                text="設定按鍵",

                width=10,

                command=lambda a=act_id: self._start_record(a),

            )

            btn.grid(row=row_idx, column=2, padx=4, pady=3)

            self._row_btns[act_id] = btn



        self.reset_btn = ttk.Button(
            bottom,
            text=t("trim.shortcut_reset_btn"),
            command=lambda: self._load_base_preset(PRESET_DAVINCI),
        )
        self.reset_btn.pack(side="left", padx=(0, 8))

        self.save_btn = ttk.Button(bottom, text=t("trim.shortcut_save_btn"), command=self._save_and_close, state="disabled")
        self.save_btn.pack(side="left")

        self.cancel_btn = ttk.Button(bottom, text=t("trim.shortcut_cancel_btn"), command=self._request_close)
        self.cancel_btn.pack(side="right")



    def _load_base_preset(self, preset_name: str) -> None:

        self._cancel_record()

        self._keymap = dict(SHORTCUT_PRESETS[preset_name])

        for act_id, kv in self._key_vars.items():

            kv.set(self._keymap.get(act_id, ""))

        self._update_dirty_state()
        self.status_var.set(tr_log(f"已載入「{preset_name}」基底設定，可繼續微調後按「儲存並套用」。"))



    def _start_record(self, act_id: str) -> None:

        self._cancel_record()

        self._recording_action = act_id

        self._row_btns[act_id].configure(text=tr_text("請按按鍵..."))

        self.status_var.set(tr_log("正在等待按鍵...（支援單鍵或 Ctrl/Shift/Alt 組合鍵；按 Esc 取消）"))

        self._ime_guard.disable_ime(self)

        self.focus_set()



    def _cancel_record(self) -> None:

        if self._recording_action and self._recording_action in self._row_btns:

            self._row_btns[self._recording_action].configure(text=tr_text("設定按鍵"))

        self._recording_action = None



    def _on_record_keypress(self, event: tk.Event) -> Optional[str]:

        if not self._recording_action:

            return None

        combo = normalize_event_to_combo(event)

        if not combo:

            return "break"

        if combo == "Esc":

            self._cancel_record()

            self.status_var.set(tr_log("已取消本次錄製。"))

            return "break"



        act_id = self._recording_action

        # 若其他動作已使用相同按鍵，自動清空舊衝突並提示

        conflict_act: Optional[str] = None

        for other_id, val in list(self._keymap.items()):

            if other_id != act_id and val.strip().lower() == combo.lower():

                self._keymap[other_id] = ""

                if other_id in self._key_vars:

                    self._key_vars[other_id].set("")

                conflict_act = other_id



        self._keymap[act_id] = combo

        self._key_vars[act_id].set(combo)

        self._cancel_record()
        self._update_dirty_state()

        if conflict_act:

            c_lbl = next((lbl for a, lbl, _b in TRIM_ACTIONS if a == conflict_act), conflict_act)

            self.status_var.set(tr_log(f"已設定為 [{combo}]（原重複項目「{c_lbl}」已清空，請視需要重設）"))

        else:

            self.status_var.set(tr_log(f"已設定為 [{combo}]"))

        return "break"



    def _is_dirty(self) -> bool:
        return dict(self._keymap) != dict(self._initial_keymap)

    def _update_dirty_state(self) -> None:
        if hasattr(self, "save_btn") and self.save_btn.winfo_exists():
            self.save_btn.configure(state="normal" if self._is_dirty() else "disabled")

    def _on_escape_key(self, _event: object = None) -> Optional[str]:
        if self._recording_action:
            return None
        self._request_close()
        return "break"

    def _request_close(self, _event: object = None) -> None:
        if self._is_dirty():
            from ui_theme import ask_unsaved_changes_three_way

            ans = ask_unsaved_changes_three_way(self)
            if ans is None:
                return
            if ans is True:
                self._save_and_close()
                return
        self.destroy()

    def _save_and_close(self) -> None:

        self._on_save(dict(self._keymap))

        self.destroy()



_AUDIO_ONLY_EXTS = {
    ".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".mka", ".m4b",
}


class ClipTrimDialog(tk.Toplevel):

    """互動式內嵌聲畫同步畫面預覽＋音訊波形時間軸剪裁視窗（零額外套件，拖曳把柄即時看幀）"""



    PB_FPS = 15.0

    AUDIO_LAG = 0.25  # ffplay 音訊管線啟動延遲補償秒數



    def __init__(self, app: "ClipperApp", clip_idx: int, initial_playhead_sec: Optional[float] = None,
                 clip_override: Optional[HighlightClip] = None, on_apply: Optional[Callable[[HighlightClip], None]] = None,
                 video_path: Optional[Path] = None, *, pick_range_only: bool = False,
                 window_title: str = "", range_tip: str = "", apply_btn_text: str = "",
                 on_cancel: Optional[Callable[[], None]] = None) -> None:

        super().__init__(app)

        self.app = app

        self._pending_apply = on_apply
        self._on_cancel = on_cancel
        self._applied = False
        self._pick_range_only = bool(pick_range_only)
        self._custom_window_title = str(window_title or "").strip()
        self._range_tip = str(range_tip or "").strip()
        self._apply_btn_text = str(apply_btn_text or "").strip()
        self._is_pending_preview = on_apply is not None
        self.clip_idx = max(0, len(app.clips)) if self._is_pending_preview else clip_idx
        self.clip = clip_override if clip_override is not None else app.clips[clip_idx]

        self.video_path = Path(video_path) if video_path is not None else Path(app.video_var.get().strip())
        self._is_audio_only = self.video_path.suffix.lower() in _AUDIO_ONLY_EXTS

        probed_dur = get_video_duration(self.video_path)
        self.video_dur = (
            float(probed_dur)
            if (probed_dur is not None and float(probed_dur) > 0.0 and float(probed_dur) == float(probed_dur))
            else max(self.clip.end_time + 120.0, 300.0)
        )



        self.start_sec, self.end_sec, init_ph, self.trim_range_out_of_bounds = clamp_trim_range(
            self.clip.start_time, self.clip.end_time, initial_playhead_sec, self.video_dur
        )
        self.trim_range_warning_text: str = (
            t(
                "trim.out_of_segment_warn",
                start=format_hms_clock(self.clip.start_time),
                end=format_hms_clock(self.clip.end_time),
            )
            if self.trim_range_out_of_bounds
            else ""
        )
        self.warning_lbl: Optional[tk.Label] = None

        # 時間範圍已依實際片長夾限。

        # 播放位置由 clamp_trim_range 一併限制。

        self.view_start = max(0.0, min(self.start_sec, init_ph) - 35.0)

        self.view_end = min(self.video_dur, max(self.end_sec, init_ph) + 35.0)



        self.waveform: List[float] = []
        self._timeline_range_color: str = "green" if is_valid_trim_range(self.start_sec, self.end_sec) else "red"

        self._dragging: Optional[str] = None

        self._playhead_sec: float = init_ph

        self._closed = False

        self._undo_stack: List[tuple[float, float]] = []

        self._redo_stack: List[tuple[float, float]] = []



        # 內嵌聲畫同步播放與單幀擷取狀態（參考 gui_script.py 音訊時鐘同步架構）

        self._tmp_dir = Path(tempfile.mkdtemp(prefix="vtclip_trim_"))

        self._pgen: int = 0

        self._pb: Optional[dict[str, Any]] = None

        self._pb_job: Optional[str] = None

        self._playing: bool = False

        self._photo: Optional[tk.PhotoImage] = None

        self._frame_gen: int = 0

        self._scrub_job: Optional[str] = None

        self._last_tl_draw: float = 0.0

        self._last_mon_size: tuple[int, int] = (0, 0)

        self._ime_guard = WinImeGuard()

        self.shortcut_preset_var = tk.StringVar(
            value=localize_builtin_name("shortcut_preset", self.app.trim_shortcut_preset)
        )

        self._keymap: dict[str, str] = get_effective_keymap(

            self.app.trim_shortcut_preset,

            self.app.trim_custom_shortcuts,

        )



        if self._custom_window_title:
            self.title(self._custom_window_title)
        elif self._is_pending_preview:
            self.title(t("keyword_search.preview_title"))
        else:
            self.title(tr_text(f"聲畫同步預覽與剪裁 - 第 {clip_idx + 1:02d} 支精華"))

        from ui_theme import get_screen_work_area

        dw, dh, dx, dy, preview_w, preview_h = _calculate_trim_window_layout(get_screen_work_area(self))
        self._initial_monitor_size = (preview_w, preview_h)

        self.geometry(f"{dw}x{dh}+{dx}+{dy}")

        self.minsize(min(780, dw), min(640, dh))

        self.transient(app)



        self._build_ui()

        self._bind_shortcuts()

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._load_waveform_async()

        # 等視窗完成排版並取得真實監視器尺寸後再擷取首幀，同時關閉視窗層級 IME 防注音卡鍵

        self.update_idletasks()

        self._ime_guard.disable_ime(self)

        self.focus_set()

        self.after(60, lambda: self._request_static_frame(self._playhead_sec, immediate=True))



    def _build_ui(self) -> None:

        top = ttk.Frame(self)

        self.title_var = tk.StringVar(value=self.clip.title)

        self.title_entry = ttk.Entry(top, textvariable=self.title_var)

        if not self._pick_range_only:
            top.pack(fill="x", padx=12, pady=(10, 4))

            ttk.Label(top, text="片段標題：").pack(side="left")

            self.title_entry.pack(side="left", fill="x", expand=True, padx=(4, 0))

            self.title_entry.bind("<FocusIn>", lambda _e: self._ime_guard.enable_ime(self))

            self.title_entry.bind("<FocusOut>", lambda _e: self._ime_guard.disable_ime(self))



        summary_txt = self._range_tip if (self._pick_range_only and self._range_tip) else (build_clip_comment(self.clip) or "（無摘要）")

        ttk.Label(
            self,
            text=summary_txt,
            foreground="#0369a1" if self._pick_range_only else "#444",
            wraplength=880,
            justify="left",
        ).pack(

            anchor="w", padx=12, pady=(10 if self._pick_range_only else 2, 4)

        )



        if self.trim_range_out_of_bounds:
            warn_frame = tk.Frame(
                self,
                bg="#fef3c7",
                highlightbackground="#f59e0b",
                highlightthickness=1,
            )
            warn_frame.pack(fill="x", padx=12, pady=(0, 8))
            self.warning_lbl = tk.Label(
                warn_frame,
                text=f"⚠️ {self.trim_range_warning_text}",
                bg="#fef3c7",
                fg="#92400e",
                font=("Microsoft JhengHei UI", 9, "bold"),
                wraplength=860,
                justify="left",
                anchor="w",
                padx=10,
                pady=6,
            )
            self.warning_lbl.pack(fill="x")

        # 內嵌 16:9 畫面預覽監視器（拖曳把柄／點擊時間軸即時顯示該秒畫面，播放時聲畫同步）

        mon_frame = ttk.LabelFrame(self, text="畫面預覽（聲畫同步｜拖曳綠／紅線或使用快捷鍵即時看幀）")

        mon_frame.pack(fill="both", expand=True, padx=12, pady=(2, 4))

        preview_w, preview_h = self._initial_monitor_size
        self.monitor_canvas = tk.Canvas(mon_frame, width=preview_w, height=preview_h, bg="#080b12", highlightthickness=0)

        self.monitor_canvas.pack(expand=True, padx=6, pady=6)

        mon_frame.bind("<Configure>", self._resize_monitor_canvas)

        self.monitor_canvas.bind("<Configure>", self._on_monitor_configure)



        # 互動式深色波形時間軸畫布

        tl_frame = ttk.LabelFrame(

            self,

            text="互動波形時間軸（拖曳綠線＝起點、紅線＝終點；Ctrl+滾輪＝縮放視角；Alt+滾輪＝平移時間軸）",

        )

        tl_frame.pack(fill="x", padx=12, pady=4)



        self._wave_wheel_job: Optional[str] = None

        self.canvas = tk.Canvas(tl_frame, height=118, bg="#181c24", highlightthickness=0, cursor="hand2")

        self.canvas.pack(fill="x", padx=6, pady=6)

        self.canvas.bind("<Configure>", lambda _e: self._redraw_timeline())

        self.canvas.bind("<ButtonPress-1>", self._on_canvas_press)

        self.canvas.bind("<B1-Motion>", self._on_canvas_drag)

        self.canvas.bind("<ButtonRelease-1>", self._on_canvas_release)

        self.bind("<Control-MouseWheel>", self._on_ctrl_wheel)

        self.bind("<Alt-MouseWheel>", self._on_alt_wheel)



        # 時間微調控制列（所有按鈕 takefocus=False，避免滑鼠點過後按 Space 重複觸發）

        tune = ttk.Frame(self)

        tune.pack(fill="x", padx=12, pady=3)



        self.start_lbl_var = tk.StringVar()

        self.end_lbl_var = tk.StringVar()

        self.dur_lbl_var = tk.StringVar()



        ttk.Label(tune, text="起點：", foreground="#1b7a3d").pack(side="left")

        ttk.Label(tune, textvariable=self.start_lbl_var, font=("Consolas", 10, "bold"), width=11).pack(side="left")

        for delta in (-5.0, -1.0, 1.0, 5.0):

            sign = "+" if delta > 0 else ""

            ttk.Button(

                tune, text=f"{sign}{int(delta)}s", width=4, takefocus=False, command=lambda d=delta: self._nudge_start(d)

            ).pack(side="left", padx=1)



        ttk.Label(tune, text="   終點：", foreground="#b82525").pack(side="left")

        ttk.Label(tune, textvariable=self.end_lbl_var, font=("Consolas", 10, "bold"), width=11).pack(side="left")

        for delta in (-5.0, -1.0, 1.0, 5.0):

            sign = "+" if delta > 0 else ""

            ttk.Button(

                tune, text=f"{sign}{int(delta)}s", width=4, takefocus=False, command=lambda d=delta: self._nudge_end(d)

            ).pack(side="left", padx=1)



        self.dur_lbl = ttk.Label(tune, textvariable=self.dur_lbl_var, foreground="#1b7a3d")
        self.dur_lbl.pack(side="right", padx=(6, 0))

        ttk.Button(tune, text="縮窄視角", width=10, takefocus=False, command=self._narrow_view).pack(side="right", padx=(0, 2))

        ttk.Button(tune, text="拉寬視角", width=10, takefocus=False, command=self._widen_view).pack(side="right", padx=4)



        # 聲畫同步播放控制列（對齊 Qt 版拆成兩列，補上設起點／設終點按鈕並確保窄視窗不裁字）

        play_bar = ttk.Frame(self)

        play_bar.pack(fill="x", padx=12, pady=(4, 2))



        self.btn_play = ttk.Button(

            play_bar,

            text="▶ 聲畫同步播放選取區間",

            takefocus=False,

            command=self._toggle_play_selection,

        )

        self.btn_play.pack(side="left", padx=(0, 6))

        ttk.Button(

            play_bar,

            text="▶ 看開頭前 5 秒",

            takefocus=False,

            command=lambda: self._play_range(

                max(0.0, self.start_sec - 5.0),

                min(self.video_dur, self.start_sec + 5.0),

            ),

        ).pack(side="left", padx=4)

        ttk.Button(

            play_bar,

            text="▶ 看結尾後 5 秒",

            takefocus=False,

            command=lambda: self._play_range(

                self.end_sec,

                min(self.video_dur, self.end_sec + 5.0),

            ),

        ).pack(side="left", padx=4)

        self.btn_mark_in = ttk.Button(

            play_bar,

            text=self._format_mark_btn_text("mark_in"),

            takefocus=False,

            command=self._on_mark_in,

        )

        self.btn_mark_in.pack(side="left", padx=(8, 2))

        self.btn_mark_out = ttk.Button(

            play_bar,

            text=self._format_mark_btn_text("mark_out"),

            takefocus=False,

            command=self._on_mark_out,

        )

        self.btn_mark_out.pack(side="left", padx=2)



        aux_bar = ttk.Frame(self)

        aux_bar.pack(fill="x", padx=12, pady=(0, 4))

        self.btn_undo = ttk.Button(

            aux_bar,

            text="↶ 復原",

            takefocus=False,

            state="disabled",

            command=self._undo,

        )

        self.btn_undo.pack(side="left", padx=(0, 2))

        self.btn_redo = ttk.Button(

            aux_bar,

            text="↷ 重做",

            takefocus=False,

            state="disabled",

            command=self._redo,

        )

        self.btn_redo.pack(side="left", padx=2)

        self._snapshot_busy: bool = False
        self.btn_snapshot = ttk.Button(
            aux_bar,
            text=t("trim.snapshot_btn"),
            takefocus=False,
            command=self._save_paused_snapshot,
        )
        if self._is_audio_only:
            self.btn_snapshot.configure(state="disabled")
        self.btn_snapshot.pack(side="left", padx=(8, 4))

        self.btn_open_screenshots = ttk.Button(
            aux_bar,
            text=t("trim.open_screenshots_btn"),
            takefocus=False,
            command=self._open_screenshots_dir,
        )
        self.btn_open_screenshots.pack(side="left", padx=(0, 4))



        self.play_status_var = tk.StringVar(value="波形與畫面載入中...")

        self.play_status_lbl = ttk.Label(aux_bar, textvariable=self.play_status_var, foreground="#555")
        self.play_status_lbl.pack(side="right")



        # 快捷鍵提示列（依所選方案或自訂按鍵即時更新，並標註目前切片精度模式）

        if self._pick_range_only:
            self._acc_tip = ""
        else:
            self._acc_tip = (

                " ｜ ✅ 已啟用精準影格切片（硬體加速）"

                if (hasattr(self.app, "accurate_cut_var") and bool(self.app.accurate_cut_var.get()))

                else " ｜ 提示：無損模式實際起點可能受關鍵影格影響差 1~4 秒（需幀精準請勾選主頁「精準影格切片」）"

            )

        self.shortcut_hint_var = tk.StringVar(

            value=tr_log(self._format_shortcut_hint_text())

        )

        ttk.Label(

            self,

            textvariable=self.shortcut_hint_var,

            foreground="#4a5568",

            font=("Microsoft JhengHei UI", 8),

        ).pack(anchor="w", padx=12, pady=(0, 2))



        # 底部動作列（對齊 Qt 主力版：左＝快捷鍵方案與自訂；右＝取消、套用回清單、★ 套用並立即輸出這支 Clip）

        act = ttk.Frame(self)

        act.pack(fill="x", padx=12, pady=(4, 10))

        ttk.Label(act, text="快捷鍵：").pack(side="left")

        self.preset_cb = ttk.Combobox(

            act,

            textvariable=self.shortcut_preset_var,

            values=[localize_builtin_name("shortcut_preset", p) for p in ALL_PRESET_NAMES],

            state="readonly",

            width=18,

            takefocus=False,

        )
        self.preset_cb._vtp_i18n_skip = True

        self.preset_cb.pack(side="left", padx=(2, 4))

        self.preset_cb.bind("<<ComboboxSelected>>", self._on_shortcut_preset_changed)

        self.btn_custom_shortcuts = ttk.Button(

            act,

            text=t("trim.custom_shortcuts_btn"),

            takefocus=False,

            command=self._open_shortcut_config,

        )

        self.btn_custom_shortcuts.pack(side="left", padx=(0, 6))



        self.btn_apply_export = ttk.Button(

            act,

            text="★ 套用並立即輸出這支 Clip",

            style="Primary.TButton",

            takefocus=False,

            command=self._apply_and_export,

        )

        if self._pick_range_only:
            self.btn_apply_export.configure(state="disabled")
        else:
            self.btn_apply_export.pack(side="right")

        self.btn_apply_only = ttk.Button(

            act,

            text=self._apply_btn_text if (self._pick_range_only and self._apply_btn_text) else "套用回清單",

            style="Primary.TButton" if self._pick_range_only else "TButton",

            takefocus=False,

            command=self._apply_only,

        )

        self.btn_apply_only.pack(side="right", padx=(0, 6) if not self._pick_range_only else (0, 0))

        self.btn_cancel = ttk.Button(

            act,

            text=t("common.cancel"),

            takefocus=False,

            command=self._on_close,

        )

        self.btn_cancel.pack(side="right", padx=(0, 6))



        self._update_time_labels()
        self._redraw_timeline()



    def _format_mark_btn_text(self, action_key: str) -> str:
        if action_key == "mark_in":
            key_lbl = self._keymap.get("mark_in", "I")
            return t("trim.mark_in_btn", key=key_lbl)
        key_lbl = self._keymap.get("mark_out", "O")
        return t("trim.mark_out_btn", key=key_lbl)

    def _sync_mark_button_labels(self) -> None:
        if hasattr(self, "btn_mark_in"):
            self.btn_mark_in.configure(text=self._format_mark_btn_text("mark_in"))
        if hasattr(self, "btn_mark_out"):
            self.btn_mark_out.configure(text=self._format_mark_btn_text("mark_out"))

    def _format_shortcut_hint_text(self) -> str:

        return (

            format_shortcut_hint(self._keymap)

            + " ｜ Ctrl+Z 復原 ｜ Ctrl+Y/Ctrl+Shift+Z 重做"

            + getattr(self, "_acc_tip", "")

        )



    def _is_typing_title(self) -> bool:

        return self.focus_get() is self.title_entry



    def _on_shortcut_preset_changed(self, _event: object = None) -> None:

        preset = canonicalize_builtin_name("shortcut_preset", self.shortcut_preset_var.get().strip()) or PRESET_DAVINCI

        self.app.trim_shortcut_preset = preset

        self._keymap = get_effective_keymap(preset, self.app.trim_custom_shortcuts)

        self.shortcut_hint_var.set(tr_log(self._format_shortcut_hint_text()))

        self._sync_mark_button_labels()

        self.app._save_config()

        self.play_status_var.set(tr_log(f"已切換快捷鍵方案：{preset}"))

        # 切完立刻把焦點移回視窗並關閉 IME，避免後續按方向鍵誤改下拉選單

        self.focus_set()

        self._ime_guard.disable_ime(self)



    def _open_shortcut_config(self) -> None:

        def _on_saved(new_map: dict[str, str]) -> None:

            self.app.trim_custom_shortcuts = dict(new_map)

            self.app.trim_shortcut_preset = PRESET_CUSTOM

            self.shortcut_preset_var.set(localize_builtin_name("shortcut_preset", PRESET_CUSTOM))

            self._keymap = get_effective_keymap(PRESET_CUSTOM, self.app.trim_custom_shortcuts)

            self.shortcut_hint_var.set(tr_log(self._format_shortcut_hint_text()))

            self._sync_mark_button_labels()

            self.app._save_config()

            self.play_status_var.set(tr_log("已套用並儲存自訂快捷鍵！"))

            self.focus_set()

            self._ime_guard.disable_ime(self)



        ShortcutConfigDialog(self, self._keymap, _on_saved)



    def _bind_shortcuts(self) -> None:

        """統一以實體鍵碼（Virtual-Key Code）分派所有快捷鍵，完全不受中文注音輸入法影響"""

        self.bind("<KeyPress>", self._on_global_keypress)



    def _on_global_keypress(self, event: tk.Event) -> Optional[str]:

        combo = normalize_event_to_combo(event)

        if not combo:

            return None



        # 游標在標題欄輸入文字時：允許正常中文輸入，僅處理 Esc/Enter 退出編輯與套用鍵（如 Ctrl+S）

        if self._is_typing_title():

            if combo in ("Enter", "Esc"):

                self.focus_set()

                self._ime_guard.disable_ime(self)

                return "break"

            if combo.lower() == (self._keymap.get("apply", "Ctrl+S") or "").strip().lower() and "+" in combo:

                self._apply_only()

                return "break"

            return None



        if combo == "Esc":

            return self._on_escape(event)



        combo_low = combo.lower()

        if combo_low == "ctrl+z":

            self._undo()

            return "break"

        if combo_low in ("ctrl+y", "ctrl+shift+z"):

            self._redo()

            return "break"



        matched = match_shortcut_action(combo, self._keymap)

        if not matched:

            return None



        action, boosted = matched

        step = 5.0 if boosted else 1.0

        if action in ("play_pause", "play_pause_alt"):

            self._toggle_play_selection()

        elif action == "mark_in":

            self._on_mark_in(event)

        elif action == "mark_out":

            self._on_mark_out(event)

        elif action == "seek_back":

            self._on_seek_delta(-step)

        elif action == "seek_fwd":

            self._on_seek_delta(step)

        elif action == "start_back":

            self._nudge_start(-step)

        elif action == "start_fwd":

            self._nudge_start(step)

        elif action == "end_back":

            self._nudge_end(-step)

        elif action == "end_fwd":

            self._nudge_end(step)

        elif action == "preview_head":

            self._on_preview_head(event)

        elif action == "preview_tail":

            self._on_preview_tail(event)

        elif action == "jump_start":

            self._on_jump_start(event)

        elif action == "jump_end":

            self._on_jump_end(event)

        elif action == "apply":

            self._apply_only()

        else:

            return None

        return "break"



    def _sync_undo_redo_buttons(self) -> None:

        if hasattr(self, "btn_undo"):

            self.btn_undo.configure(state="normal" if self._undo_stack else "disabled")

        if hasattr(self, "btn_redo"):

            self.btn_redo.configure(state="normal" if self._redo_stack else "disabled")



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

            self.play_status_var.set(tr_log("沒有可復原的步驟"))

            return

        self._stop_playback()

        prev_s, prev_e = self._undo_stack.pop()

        self._redo_stack.append((round(self.start_sec, 4), round(self.end_sec, 4)))

        if len(self._redo_stack) > 50:

            del self._redo_stack[:-50]

        target = prev_s if abs(prev_s - self.start_sec) >= abs(prev_e - self.end_sec) else prev_e

        self.start_sec = prev_s

        self.end_sec = prev_e

        self._playhead_sec = target

        need_reload = False
        lo = min(self.start_sec, self.end_sec)
        hi = max(self.start_sec, self.end_sec)
        if lo < self.view_start + 5.0:

            self.view_start = max(0.0, lo - 20.0)

            need_reload = True

        if hi > self.view_end - 5.0:

            self.view_end = min(self.video_dur, hi + 20.0)

            need_reload = True

        if need_reload:

            self._load_waveform_async()

        if self.is_range_valid():
            self.play_status_var.set(tr_log(f"↶ 已復原上一步：{self._fmt_ts(prev_s)} ~ {self._fmt_ts(prev_e)}"))
        self._update_time_labels()

        self._redraw_timeline()

        self._request_static_frame(target)

        self._sync_undo_redo_buttons()



    def _redo(self) -> None:

        if not self._redo_stack:

            self.play_status_var.set(tr_log("沒有可重做的步驟"))

            return

        self._stop_playback()

        next_s, next_e = self._redo_stack.pop()

        self._undo_stack.append((round(self.start_sec, 4), round(self.end_sec, 4)))

        if len(self._undo_stack) > 50:

            del self._undo_stack[:-50]

        target = next_s if abs(next_s - self.start_sec) >= abs(next_e - self.end_sec) else next_e

        self.start_sec = next_s

        self.end_sec = next_e

        self._playhead_sec = target

        need_reload = False
        lo = min(self.start_sec, self.end_sec)
        hi = max(self.start_sec, self.end_sec)
        if lo < self.view_start + 5.0:

            self.view_start = max(0.0, lo - 20.0)

            need_reload = True

        if hi > self.view_end - 5.0:

            self.view_end = min(self.video_dur, hi + 20.0)

            need_reload = True

        if need_reload:

            self._load_waveform_async()

        if self.is_range_valid():
            self.play_status_var.set(tr_log(f"↷ 已取消復原（重做）：{self._fmt_ts(next_s)} ~ {self._fmt_ts(next_e)}"))
        self._update_time_labels()

        self._redraw_timeline()

        self._request_static_frame(target)

        self._sync_undo_redo_buttons()



    def _on_mark_in(self, _event: object = None) -> Optional[str]:

        if self._is_typing_title():

            return None

        new_start = max(0.0, min(self.video_dur, self._playhead_sec))

        if abs(new_start - self.start_sec) > 1e-4:

            self._push_undo_state()

        self.start_sec = new_start

        if self.is_range_valid():
            self.play_status_var.set(tr_log(f"已設起點 (In)：{self._fmt_ts(self.start_sec)}"))
        self._update_time_labels()

        self._redraw_timeline()

        return "break"



    def _on_mark_out(self, _event: object = None) -> Optional[str]:

        if self._is_typing_title():

            return None

        new_end = max(0.0, min(self.video_dur, self._playhead_sec))

        if abs(new_end - self.end_sec) > 1e-4:

            self._push_undo_state()

        self.end_sec = new_end

        if self.is_range_valid():
            self.play_status_var.set(tr_log(f"已設終點 (Out)：{self._fmt_ts(self.end_sec)}"))
        self._update_time_labels()

        self._redraw_timeline()

        return "break"



    def _on_seek_delta(self, delta: float) -> Optional[str]:

        if self._is_typing_title():

            return None

        self._stop_playback()

        self._playhead_sec = max(0.0, min(self.video_dur, self._playhead_sec + delta))

        if self._playhead_sec < self.view_start + 3.0:

            self.view_start = max(0.0, self._playhead_sec - 20.0)

            self._load_waveform_async()

        elif self._playhead_sec > self.view_end - 3.0:

            self.view_end = min(self.video_dur, self._playhead_sec + 20.0)

            self._load_waveform_async()

        self._redraw_timeline()

        self._request_static_frame(self._playhead_sec)

        self.play_status_var.set(tr_log(f"游標位置：{self._fmt_ts(self._playhead_sec)}"))

        return "break"



    def _on_preview_head(self, _event: object = None) -> Optional[str]:

        if self._is_typing_title():

            return None

        self._play_range(max(0.0, self.start_sec - 5.0), min(self.video_dur, self.start_sec + 5.0))

        return "break"



    def _on_preview_tail(self, _event: object = None) -> Optional[str]:

        if self._is_typing_title():

            return None

        self._play_range(self.end_sec, min(self.video_dur, self.end_sec + 5.0))

        return "break"



    def _on_jump_start(self, _event: object = None) -> Optional[str]:

        if self._is_typing_title():

            return None

        self._stop_playback()

        self._playhead_sec = self.start_sec

        self._redraw_timeline()

        self._request_static_frame(self._playhead_sec, immediate=True)

        return "break"



    def _on_jump_end(self, _event: object = None) -> Optional[str]:

        if self._is_typing_title():

            return None

        self._stop_playback()

        self._playhead_sec = self.end_sec

        self._redraw_timeline()

        self._request_static_frame(self._playhead_sec, immediate=True)

        return "break"



    def _on_escape(self, _event: object = None) -> str:

        if self._playing:

            self._stop_playback()

        else:

            self._on_close()

        return "break"



    def _on_monitor_configure(self, event: tk.Event) -> None:

        self._draw_monitor()

        if self._closed or self._playing:

            return

        w, h = int(event.width), int(event.height)

        if w < 120 or h < 80:

            return

        lw, lh = self._last_mon_size

        if abs(w - lw) >= 24 or abs(h - lh) >= 24:

            self._request_static_frame(self._playhead_sec)

    def _resize_monitor_canvas(self, _event: Optional[tk.Event] = None) -> None:
        """讓畫布維持 16:9 並盡量填滿可用預覽區，避免寬畫布造成大片黑邊。"""
        if self._closed or not hasattr(self, "monitor_canvas"):
            return
        parent = self.monitor_canvas.master
        avail_w = max(160, parent.winfo_width() - 24)
        avail_h = max(90, parent.winfo_height() - 38)
        height = max(90, min(480, avail_h, int(avail_w * 9 / 16)))
        width = max(160, int(height * 16 / 9))
        try:
            if (self.monitor_canvas.winfo_width(), self.monitor_canvas.winfo_height()) != (width, height):
                self.monitor_canvas.configure(width=width, height=height)
        except tk.TclError:
            pass



    def is_range_valid(self) -> bool:
        return is_valid_trim_range(self.start_sec, self.end_sec)

    def _toggle_play_selection(self) -> None:

        if self._playing:

            self._stop_playback()

        else:

            if self.is_range_valid():
                start_at = self._playhead_sec if (self.start_sec <= self._playhead_sec < self.end_sec - 0.3) else self.start_sec
                self._play_range(start_at, self.end_sec)
            else:
                start_at = max(0.0, min(self.video_dur, self._playhead_sec))
                end_at = min(self.video_dur, max(start_at + 15.0, self.view_end))
                self._play_range(start_at, end_at)



    def _draw_monitor(self) -> None:

        if self._closed or not hasattr(self, "monitor_canvas") or not self.monitor_canvas.winfo_exists():

            return

        m = self.monitor_canvas

        m.delete("all")

        w = max(160, m.winfo_width())

        h = max(90, m.winfo_height())

        if self._photo is not None:

            m.create_image(w // 2, h // 2, image=self._photo, anchor="center")

        else:

            m.create_text(w // 2, h // 2, text="畫面載入中...", fill="#8b95b5", font=("Microsoft JhengHei", 11))

        # 左上角即時時間碼浮水印

        tc = self._fmt_ts(self._playhead_sec)

        m.create_rectangle(8, 8, 122, 30, fill="#000000", outline="#2b3555")

        m.create_text(65, 19, text=tc, fill="#f6e05e", font=("Consolas", 10, "bold"))



    def _request_static_frame(self, sec: float, immediate: bool = False) -> None:

        """非播放狀態下防抖動擷取單幀畫面（拖曳把柄時約 90ms 更新一次，流暢不卡頓；純音訊顯示安全佔位）"""

        if self._closed or self._playing:

            return

        if self._is_audio_only:
            try:
                mw = max(160, self.monitor_canvas.winfo_width())
                mh = max(90, self.monitor_canvas.winfo_height())
                self.monitor_canvas.delete("all")
                self.monitor_canvas.create_text(
                    mw // 2,
                    mh // 2,
                    text=f"🎵 {self.video_path.name}",
                    fill="#cbd5e1",
                    font=("Microsoft JhengHei UI", 12, "bold"),
                )
            except Exception:
                pass
            return

        if self._scrub_job is not None:

            try:

                self.after_cancel(self._scrub_job)

            except Exception:

                pass

            self._scrub_job = None



        def _launch() -> None:

            self._scrub_job = None

            if self._closed or self._playing:

                return

            self._frame_gen += 1

            gen = self._frame_gen

            mw = max(160, self.monitor_canvas.winfo_width())

            mh = max(90, self.monitor_canvas.winfo_height())

            self._last_mon_size = (mw, mh)



            def _worker() -> None:

                ppm = grab_video_frame_ppm(self.video_path, sec, width=mw, height=mh)

                if not ppm or self._closed or gen != self._frame_gen or self._playing:

                    return

                def _apply() -> None:

                    if self._closed or gen != self._frame_gen or self._playing:

                        return

                    try:

                        self._photo = tk.PhotoImage(data=ppm, format="PPM")

                    except tk.TclError:

                        return

                    self._draw_monitor()

                try:

                    self.after(0, _apply)

                except Exception:

                    pass



            threading.Thread(target=_worker, daemon=True).start()



        if immediate:

            _launch()

        else:

            self._scrub_job = self.after(90, _launch)



    def _fmt_ts(self, sec: float) -> str:

        s_int = max(0, int(sec))

        frac = int((max(0.0, sec) - s_int) * 10)

        return f"{format_seconds(s_int)}.{frac}"



    def _update_time_labels(self) -> None:

        valid = self.is_range_valid()
        self._timeline_range_color = "green" if valid else "red"
        self.start_lbl_var.set(self._fmt_ts(self.start_sec))
        self.end_lbl_var.set(self._fmt_ts(self.end_sec))
        warn_txt = t("trim.invalid_range_hint")
        if valid:
            self.dur_lbl_var.set(f"長度：{max(0.0, self.end_sec - self.start_sec):.1f}s")
            if hasattr(self, "dur_lbl"):
                self.dur_lbl.configure(foreground="#1b7a3d")
            if hasattr(self, "play_status_lbl"):
                self.play_status_lbl.configure(foreground="#555")
            if self.play_status_var.get() == warn_txt:
                self.play_status_var.set(tr_log("就緒（拖曳綠／紅線即時看幀，按空白鍵播放）"))
        else:
            self.dur_lbl_var.set(warn_txt)
            if hasattr(self, "dur_lbl"):
                self.dur_lbl.configure(foreground="#dc2626")
            self.play_status_var.set(warn_txt)
            if hasattr(self, "play_status_lbl"):
                self.play_status_lbl.configure(foreground="#dc2626")
        if hasattr(self, "btn_apply_only"):
            self.btn_apply_only.configure(state="normal" if valid else "disabled")
        if hasattr(self, "btn_apply_export"):
            self.btn_apply_export.configure(state="normal" if (valid and not self._pick_range_only) else "disabled")



    def _sec_to_x(self, sec: float, width: float) -> float:

        span = max(1.0, self.view_end - self.view_start)

        pad_x = 14.0

        usable = max(10.0, width - pad_x * 2)

        return pad_x + ((sec - self.view_start) / span) * usable



    def _x_to_sec(self, x: float, width: float) -> float:

        span = max(1.0, self.view_end - self.view_start)

        pad_x = 14.0

        usable = max(10.0, width - pad_x * 2)

        ratio = max(0.0, min(1.0, (x - pad_x) / usable))

        return self.view_start + ratio * span



    def _load_waveform_async(self) -> None:

        self._wave_wheel_job = None

        if self._closed or not self.winfo_exists():

            return

        vs, ve = self.view_start, self.view_end

        self.play_status_var.set(tr_log("正在載入音訊波形..."))



        def _worker() -> None:

            peaks = extract_waveform_peaks(self.video_path, vs, ve - vs, num_bars=220)

            if not self._closed:

                def _done() -> None:

                    if self._closed or not self.winfo_exists():

                        return

                    self.waveform = peaks

                    if not self._playing and self.is_range_valid():

                        self.play_status_var.set(tr_log("就緒（拖曳綠／紅線即時看幀，按空白鍵播放）"))

                    self._redraw_timeline()

                try:

                    self.after(0, _done)

                except Exception:

                    pass



        threading.Thread(target=_worker, daemon=True).start()



    def _narrow_view(self) -> None:

        span = max(1.0, self.view_end - self.view_start)

        min_span = min(6.0, self.video_dur)

        new_span = max(min_span, span * 0.55)

        center = (self.start_sec + self.end_sec) * 0.5

        new_vs = max(0.0, center - new_span * 0.5)

        new_ve = min(self.video_dur, new_vs + new_span)

        if new_ve - new_vs < new_span:

            new_vs = max(0.0, new_ve - new_span)

        self.view_start = new_vs

        self.view_end = max(new_vs + 1.0, new_ve)

        self._redraw_timeline()

        self._load_waveform_async()



    def _widen_view(self) -> None:

        self.view_start = max(0.0, self.view_start - 30.0)

        self.view_end = min(self.video_dur, self.view_end + 30.0)

        self._redraw_timeline()

        self._load_waveform_async()



    def _schedule_waveform_reload(self) -> None:

        if self._wave_wheel_job is not None:

            try:

                self.after_cancel(self._wave_wheel_job)

            except Exception:

                pass

        self._wave_wheel_job = self.after(260, self._load_waveform_async)



    def _on_ctrl_wheel(self, event: tk.Event) -> str:

        delta = getattr(event, "delta", 0)

        if delta == 0:

            return "break"

        span = max(1.0, self.view_end - self.view_start)

        min_span = min(4.0, self.video_dur)

        factor = 0.78 if delta > 0 else 1.28

        new_span = max(min_span, min(self.video_dur, span * factor))

        w = max(200.0, float(self.canvas.winfo_width()))

        anchor = self._x_to_sec(float(event.x), w) if event.widget is self.canvas else self._playhead_sec

        ratio = max(0.0, min(1.0, (anchor - self.view_start) / span))

        new_vs = anchor - new_span * ratio

        new_ve = new_vs + new_span

        if new_vs < 0.0:

            new_vs = 0.0

            new_ve = min(self.video_dur, new_span)

        if new_ve > self.video_dur:

            new_ve = self.video_dur

            new_vs = max(0.0, self.video_dur - new_span)

        self.view_start = new_vs

        self.view_end = max(new_vs + 1.0, new_ve)

        self._redraw_timeline()

        self._schedule_waveform_reload()

        return "break"



    def _on_alt_wheel(self, event: tk.Event) -> str:

        delta = getattr(event, "delta", 0)

        if delta == 0:

            return "break"

        span = max(1.0, self.view_end - self.view_start)

        step = span * 0.18

        delta_sec = -step if delta > 0 else step

        new_vs = self.view_start + delta_sec

        if new_vs < 0.0:

            new_vs = 0.0

        if new_vs + span > self.video_dur:

            new_vs = max(0.0, self.video_dur - span)

        self.view_start = new_vs

        self.view_end = min(self.video_dur, new_vs + span)

        self._redraw_timeline()

        self._schedule_waveform_reload()

        return "break"



    def _nudge_start(self, delta: float) -> None:

        self._stop_playback()

        new_start = max(0.0, min(self.video_dur, self.start_sec + delta))

        if abs(new_start - self.start_sec) > 1e-4:

            self._push_undo_state()

        self.start_sec = new_start

        self._playhead_sec = self.start_sec

        need_reload = False
        if self.start_sec < self.view_start + 5.0:
            self.view_start = max(0.0, self.start_sec - 20.0)
            need_reload = True
        if self.start_sec > self.view_end - 5.0:
            self.view_end = min(self.video_dur, self.start_sec + 20.0)
            need_reload = True
        if need_reload:
            self._load_waveform_async()

        self._update_time_labels()

        self._redraw_timeline()

        self._request_static_frame(self.start_sec)



    def _nudge_end(self, delta: float) -> None:

        self._stop_playback()

        new_end = max(0.0, min(self.video_dur, self.end_sec + delta))

        if abs(new_end - self.end_sec) > 1e-4:

            self._push_undo_state()

        self.end_sec = new_end

        self._playhead_sec = self.end_sec

        need_reload = False
        if self.end_sec < self.view_start + 5.0:
            self.view_start = max(0.0, self.end_sec - 20.0)
            need_reload = True
        if self.end_sec > self.view_end - 5.0:
            self.view_end = min(self.video_dur, self.end_sec + 20.0)
            need_reload = True
        if need_reload:
            self._load_waveform_async()

        self._update_time_labels()

        self._redraw_timeline()

        self._request_static_frame(self.end_sec)



    def _redraw_timeline(self) -> None:

        c = self.canvas

        c.delete("all")

        w = max(200.0, float(c.winfo_width()))

        h = max(90.0, float(c.winfo_height()))

        ruler_h = 22.0

        mid_y = ruler_h + (h - ruler_h) / 2.0

        max_bar_h = (h - ruler_h) * 0.44

        valid = self.is_range_valid()
        self._timeline_range_color = "green" if valid else "red"

        # 選取區間高亮背景（有效＝綠色；開頭晚於／等於結尾＝醒目紅燈警示）

        x1 = self._sec_to_x(self.start_sec, w)

        x2 = self._sec_to_x(self.end_sec, w)
        lo_x = min(x1, x2)
        hi_x = max(x1, x2)
        lo_s = min(self.start_sec, self.end_sec)
        hi_s = max(self.start_sec, self.end_sec)

        if valid:
            c.create_rectangle(lo_x, ruler_h, hi_x, h, fill="#1b4332", outline="")
        else:
            c.create_rectangle(lo_x, ruler_h, max(lo_x + 2.0, hi_x), h, fill="#5c1d1d", outline="#e53935", width=2)



        # 時間刻度尺

        c.create_line(0, ruler_h, w, ruler_h, fill="#333b4a")

        span = max(1.0, self.view_end - self.view_start)

        step = 10 if span <= 120 else (30 if span <= 360 else 60)

        first_tick = int(self.view_start // step) * step

        for tick in range(first_tick, int(self.view_end) + 1, step):

            if tick < self.view_start:

                continue

            tx = self._sec_to_x(float(tick), w)

            c.create_line(tx, ruler_h - 6, tx, ruler_h, fill="#7b879c")

            c.create_text(tx, 10, text=format_seconds(tick), fill="#9aa5b8", font=("Consolas", 8))



        # 音訊波形柱

        if self.waveform:

            n = len(self.waveform)
            sel_wave_color = "#48bb78" if valid else "#f87171"

            for i, amp in enumerate(self.waveform):

                sec = self.view_start + (i + 0.5) * (span / n)

                bx = self._sec_to_x(sec, w)

                bh = max(2.0, amp * max_bar_h)

                in_sel = lo_s <= sec <= hi_s

                color = sel_wave_color if in_sel else "#4a5568"

                c.create_line(bx, mid_y - bh, bx, mid_y + bh, fill=color, width=2)

        else:

            c.create_line(14, mid_y, w - 14, mid_y, fill="#3a4252")



        # 黃色播放游標

        px = self._sec_to_x(self._playhead_sec, w)

        c.create_line(px, ruler_h, px, h, fill="#f6e05e", width=2)



        # 起點／終點把柄（有效＝綠起點＋紅終點；反向無效＝雙紅警示）
        in_col = "#48bb78" if valid else "#e53935"
        out_col = "#f56565" if valid else "#e53935"

        c.create_line(x1, ruler_h, x1, h, fill=in_col, width=3)

        c.create_polygon(x1 - 7, ruler_h, x1 + 7, ruler_h, x1, ruler_h + 11, fill=in_col, outline="")

        c.create_line(x2, ruler_h, x2, h, fill=out_col, width=3)

        c.create_polygon(x2 - 7, ruler_h, x2 + 7, ruler_h, x2, ruler_h + 11, fill=out_col, outline="")



    def _on_canvas_press(self, event: tk.Event) -> None:

        w = max(200.0, float(self.canvas.winfo_width()))

        x1 = self._sec_to_x(self.start_sec, w)

        x2 = self._sec_to_x(self.end_sec, w)

        if abs(event.x - x1) <= 12:

            self._stop_playback()

            self._push_undo_state()

            self._dragging = "start"

        elif abs(event.x - x2) <= 12:

            self._stop_playback()

            self._push_undo_state()

            self._dragging = "end"

        else:

            self._dragging = None

            clicked_sec = self._x_to_sec(float(event.x), w)

            self._playhead_sec = clicked_sec

            self._redraw_timeline()

            play_end = max(clicked_sec + 8.0, self.end_sec) if self.is_range_valid() else min(self.video_dur, clicked_sec + 15.0)
            self._play_range(clicked_sec, play_end)



    def _on_canvas_drag(self, event: tk.Event) -> None:

        if not self._dragging:

            return

        w = max(200.0, float(self.canvas.winfo_width()))

        sec = self._x_to_sec(float(event.x), w)

        if self._dragging == "start":

            self.start_sec = max(0.0, min(self.video_dur, sec))

            self._playhead_sec = self.start_sec

        elif self._dragging == "end":

            self.end_sec = max(0.0, min(self.video_dur, sec))

            self._playhead_sec = self.end_sec

        self._update_time_labels()

        self._redraw_timeline()

        self._request_static_frame(self._playhead_sec)



    def _on_canvas_release(self, _event: tk.Event) -> None:

        if self._dragging:

            self._dragging = None

            self._request_static_frame(self._playhead_sec, immediate=True)



    def _stop_playback(self) -> None:

        self._pgen += 1

        self._playing = False

        pb, self._pb = self._pb, None

        if pb:

            for p in pb.get("procs") or []:

                try:

                    p.kill()

                except Exception:

                    pass

                try:

                    p_out = getattr(p, "stdout", None)

                    if p_out is not None:

                        p_out.close()

                except Exception:

                    pass

                try:

                    p.wait(timeout=1.5)

                except Exception:

                    pass

        if self._pb_job is not None:

            try:

                self.after_cancel(self._pb_job)

            except Exception:

                pass

            self._pb_job = None

        if os.name == "nt":

            try:

                import winsound

                winsound.PlaySound(None, winsound.SND_PURGE)

            except Exception:

                pass

        if not self._closed:

            if hasattr(self, "btn_play"):

                self.btn_play.configure(text=tr_text("▶ 聲畫同步播放選取區間"))
            if hasattr(self, "btn_snapshot"):
                self.btn_snapshot.configure(
                    state="disabled" if (self._is_audio_only or getattr(self, "_snapshot_busy", False)) else "normal"
                )
            if self.is_range_valid():
                self.play_status_var.set(tr_log("已停止播放"))

    def _get_screenshots_dir(self) -> Path:
        out = Path(__file__).resolve().parent / "screenshots"
        out.mkdir(parents=True, exist_ok=True)
        return out

    def _open_screenshots_dir(self) -> None:
        folder = self._get_screenshots_dir()
        try:
            resolved = folder.resolve()
            if os.name == "nt":
                c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                subprocess.Popen(["explorer", str(resolved)], creationflags=c_flags)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(resolved)])
            else:
                subprocess.Popen(["xdg-open", str(resolved)])
        except Exception as exc:
            self.play_status_var.set(str(exc))

    def _capture_paused_frame_snapshot(
        self,
        playhead_sec: float,
        output_dir: Optional[Path] = None,
    ) -> Path:
        """於影片暫停時間點以 FFmpeg 擷取單張 PNG 截圖至專用 screenshots/ 目錄（Windows 強制 CREATE_NO_WINDOW，防同名覆寫）。"""
        src = Path(self.video_path)
        if not src.is_file():
            raise FileNotFoundError(str(src))
        ff = str(getattr(self, "ffmpeg_bin", "") or "").strip() or shutil.which("ffmpeg")
        if not ff:
            raise RuntimeError(t("trim.snapshot_no_ffmpeg"))
        sec = max(0.0, float(playhead_sec))
        total_ms = int(round(sec * 1000.0))
        hh = total_ms // 3600000
        mm = (total_ms % 3600000) // 60000
        ss = (total_ms % 60000) // 1000
        ms = total_ms % 1000

        out_root = Path(output_dir) if output_dir is not None else self._get_screenshots_dir()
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

    def _save_paused_snapshot(self) -> None:
        """影片暫停時下載目前時間點截圖並回報檔名；播放中禁用並提示先暫停。"""
        if self._is_audio_only or self._closed:
            return
        if self._playing:
            self.play_status_var.set(t("trim.snapshot_pause_hint"))
            return
        if getattr(self, "_snapshot_busy", False):
            return
        self._snapshot_busy = True
        if hasattr(self, "btn_snapshot"):
            self.btn_snapshot.configure(state="disabled")
        self.play_status_var.set(t("trim.snapshot_busy"))
        target_sec = float(self._playhead_sec)

        def _worker() -> None:
            try:
                out_path = self._capture_paused_frame_snapshot(target_sec)
                ok, detail = True, out_path.name
            except Exception as exc:
                ok, detail = False, str(exc)

            def _done() -> None:
                self._snapshot_busy = False
                if self._closed:
                    return
                if hasattr(self, "btn_snapshot"):
                    self.btn_snapshot.configure(
                        state="disabled" if (self._playing or self._is_audio_only) else "normal"
                    )
                if ok:
                    self.play_status_var.set(t("trim.snapshot_saved_dir", dirname="screenshots", filename=detail))
                else:
                    self.play_status_var.set(t("trim.snapshot_failed", error=detail))

            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                self._snapshot_busy = False

        threading.Thread(target=_worker, daemon=True).start()



    def _start_pb_audio(self, pb: dict[str, Any]) -> None:

        """等第一幀畫面解碼就緒後才啟動聲音，並於聲音真正起播瞬間記錄 wall0 達成精準聲畫同步"""

        pb["astarted"] = True

        src = str(self.video_path)



        def _audio_job() -> None:

            try:

                if pb["ffplay"]:

                    ply = subprocess.Popen(

                        [

                            pb["ffplay"], "-nodisp", "-autoexit", "-loglevel", "quiet",

                            "-vn", "-sn", "-ss", f"{pb['start_s']:.3f}", "-t", f"{pb['dur']:.3f}", "-i", src,

                        ],

                        stdout=subprocess.DEVNULL,

                        stderr=subprocess.DEVNULL,

                        **_no_win_popen_kwargs(),

                    )

                    pb["procs"].append(ply)

                    pb["a_t0"] = time.perf_counter()

                    if pb["gen"] != self._pgen:

                        try:

                            ply.kill()

                        except Exception:

                            pass

                else:

                    import winsound

                    wav = self._tmp_dir / f"a{pb['gen']}.wav"

                    r = subprocess.run(

                        [

                            get_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error", "-nostdin",

                            "-ss", f"{pb['start_s']:.3f}", "-i", src, "-t", f"{pb['dur']:.3f}",

                            "-vn", "-ac", "1", "-ar", "22050", "-c:a", "pcm_s16le", str(wav),

                        ],

                        stdout=subprocess.DEVNULL,

                        stderr=subprocess.DEVNULL,

                        **_no_win_popen_kwargs(),

                    )

                    if r.returncode == 0 and pb["gen"] == self._pgen and wav.is_file():

                        winsound.PlaySound(str(wav), winsound.SND_FILENAME | winsound.SND_ASYNC)

                        pb["a_t0"] = time.perf_counter()

                    else:

                        pb["audio"] = False

            except Exception:

                pb["audio"] = False

            finally:

                if pb["a_t0"] is None:

                    pb["a_t0"] = time.perf_counter()



        threading.Thread(target=_audio_job, daemon=True).start()



    def _pb_reader(self, pb: dict[str, Any]) -> None:

        """背景以 FFmpeg image2pipe 持續輸出 15fps PPM 影格至有界佇列"""

        cmd = [

            get_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error", "-nostdin",

            "-ss", f"{pb['start_s']:.3f}", "-i", str(self.video_path), "-t", f"{pb['dur']:.3f}",

            "-an", "-sn",

            "-vf", f"fps={pb['fps']},scale=w={pb['w']}:h={pb['h']}:force_original_aspect_ratio=decrease",

            "-f", "image2pipe", "-vcodec", "ppm", "-",

        ]

        try:

            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **_no_win_popen_kwargs())

        except OSError:

            pb["q"].put("eof")

            return

        pb["procs"].append(p)

        idx = 0

        try:

            out = p.stdout

            assert out is not None

            while pb["gen"] == self._pgen:

                l1 = out.readline()

                if not l1:

                    break

                dims, l3 = out.readline(), out.readline()

                try:

                    fw, fh = (int(v) for v in dims.split())

                except ValueError:

                    break

                body = out.read(fw * fh * 3)

                if len(body) < fw * fh * 3:

                    break

                while pb["gen"] == self._pgen:

                    try:

                        pb["q"].put((idx, l1 + dims + l3 + body), timeout=0.2)

                        break

                    except queue.Full:

                        continue

                idx += 1

        except Exception:

            pass

        finally:

            try:

                p.kill()

            except Exception:

                pass

            try:

                if p.stdout is not None:

                    p.stdout.close()

            except Exception:

                pass

            try:

                p.wait(timeout=1.5)

            except Exception:

                pass

        try:

            pb["q"].put("eof", timeout=0.2)

        except Exception:

            pass



    def _play_range(self, start_s: float, end_s: float) -> None:

        """以音訊時鐘為主時基，內嵌畫面與聲音精準同步播放指定區間"""

        self._stop_playback()

        dur = max(0.5, end_s - start_s)

        self._pgen += 1

        mw = max(160, self.monitor_canvas.winfo_width())

        mh = max(90, self.monitor_canvas.winfo_height())

        ffp = _find_ffplay_bin()

        # Windows 30 秒內（或無 ffplay 時）優先用內建 winsound，零管線延遲、聲畫最準；長段則用 ffplay

        use_ffplay = None if (os.name == "nt" and (dur <= 30.0 or not ffp)) else ffp

        pb: dict[str, Any] = {

            "gen": self._pgen,

            "start_s": start_s,

            "end_s": end_s,

            "dur": dur,

            "fps": self.PB_FPS,

            "w": mw,

            "h": mh,

            "q": queue.Queue(maxsize=8),

            "procs": [],

            "wall0": None,

            "nxt": None,

            "eof": False,

            "ffplay": use_ffplay,

            "audio": bool(use_ffplay) or os.name == "nt",

            "audio_only": bool(self._is_audio_only),

            "astarted": False,

            "a_t0": None,

            "t0": time.perf_counter(),

        }

        self._pb = pb

        self._playing = True

        self._playhead_sec = start_s

        self.btn_play.configure(text=tr_text("❚❚ 暫停"))
        if hasattr(self, "btn_snapshot"):
            self.btn_snapshot.configure(state="disabled")

        self.play_status_var.set(tr_log(f"聲畫同步播放中：{self._fmt_ts(start_s)} ~ {self._fmt_ts(end_s)}"))

        if not self._is_audio_only:
            threading.Thread(target=self._pb_reader, args=(pb,), daemon=True).start()

        self._pb_job = self.after(15, self._pb_tick)



    def _pb_tick(self) -> None:

        self._pb_job = None

        pb = self._pb

        if self._closed or not pb or pb["gen"] != self._pgen or not self._playing:

            return

        now = time.perf_counter()

        frame: Optional[bytes] = None

        if pb.get("audio_only"):
            if pb["wall0"] is None:
                if pb["audio"]:
                    if not pb["astarted"]:
                        self._start_pb_audio(pb)
                    if pb["a_t0"] is not None:
                        pb["wall0"] = pb["a_t0"] + (self.AUDIO_LAG if pb["ffplay"] else 0.0)
                else:
                    pb["wall0"] = now
        else:
            while True:

                if pb["nxt"] is None:

                    try:

                        pb["nxt"] = pb["q"].get_nowait()

                    except queue.Empty:

                        break

                if isinstance(pb["nxt"], str):

                    pb["eof"] = True

                    pb["nxt"] = None

                    break

                if pb["wall0"] is None:

                    if pb["audio"]:

                        if not pb["astarted"]:

                            self._start_pb_audio(pb)

                        if pb["a_t0"] is None:

                            break  # 等聲音真正開始播，畫面才開始計時

                        pb["wall0"] = pb["a_t0"] + (self.AUDIO_LAG if pb["ffplay"] else 0.0)

                    else:

                        pb["wall0"] = now

                idx, data = pb["nxt"]

                if pb["wall0"] + (idx / pb["fps"]) <= now:

                    frame = data

                    pb["nxt"] = None

                else:

                    break



        if pb["wall0"] is not None:

            self._playhead_sec = min(pb["end_s"], pb["start_s"] + max(0.0, now - pb["wall0"]))

        if frame is not None:

            try:

                self._photo = tk.PhotoImage(data=frame, format="PPM")

            except tk.TclError:

                self._photo = None

            self._draw_monitor()

        if now - self._last_tl_draw > 0.08:

            self._last_tl_draw = now

            self._redraw_timeline()



        ended = (not pb.get("audio_only")) and pb["eof"] and pb["nxt"] is None and pb["q"].empty()

        stalled = pb["wall0"] is None and (now - pb["t0"]) > 30.0

        if ended or stalled or (pb["wall0"] is not None and (now - pb["wall0"]) >= pb["dur"] + 0.25):

            self._stop_playback()

            self.play_status_var.set(tr_log("播放結束"))

            self._redraw_timeline()

            return

        self._pb_job = self.after(15, self._pb_tick)



    def _apply_to_clip(self) -> None:
        if hasattr(self, "start_sec") and hasattr(self, "end_sec") and not is_valid_trim_range(self.start_sec, self.end_sec):
            if hasattr(self, "_update_time_labels"):
                self._update_time_labels()
            return

        self.clip.start_time = round(self.start_sec, 2)

        self.clip.end_time = round(self.end_sec, 2)

        new_title = self.title_var.get().strip()

        if new_title:

            self.clip.title = new_title

        self.clip.selected = True

        self.clip.manual_trimmed = True
        self._applied = True
        if self._pending_apply is not None:
            callback, self._pending_apply = self._pending_apply, None
            callback(self.clip)
            if not self._pick_range_only:
                self.app._learn_from_clip_trim(self.clip)
            return

        self.app._learn_from_clip_trim(self.clip)

        self.app._refresh_clip_tree()

        self.app.clip_tree.selection_set(str(self.clip_idx))

        self.app._on_clip_select()

        self.app.log(

            tr_log(f"[時間軸剪裁] 已更新第 {self.clip_idx + 1:02d} 支精華：{self.clip.title} "

            f"({self._fmt_ts(self.clip.start_time)} ~ {self._fmt_ts(self.clip.end_time)})")

        )



    def _apply_only(self) -> None:
        if hasattr(self, "start_sec") and hasattr(self, "end_sec") and not is_valid_trim_range(self.start_sec, self.end_sec):
            if hasattr(self, "_update_time_labels"):
                self._update_time_labels()
            return

        self._apply_to_clip()

        self._on_close()



    def _apply_and_export(self) -> None:
        if getattr(self, "_pick_range_only", False):
            return
        if hasattr(self, "start_sec") and hasattr(self, "end_sec") and not is_valid_trim_range(self.start_sec, self.end_sec):
            if hasattr(self, "_update_time_labels"):
                self._update_time_labels()
            return

        self._stop_playback()

        self._apply_to_clip()

        out_dir = self.clip.source_clip_path.parent if self.clip.source_clip_path else self.app._get_target_clip_dir()

        idx = self.clip.original_index if self.clip.original_index is not None else (self.clip_idx + 1)

        is_overwrite = self.clip.source_clip_path is not None

        is_audio_source = self.video_path.suffix.lower() in {".mp3", ".m4a", ".wav", ".opus", ".m4b", ".aac", ".flac"}



        est_bytes = estimate_clips_output_bytes(self.video_path, [self.clip], self.video_dur)

        if not self.app._ensure_disk_space(out_dir, est_bytes, "單支輸出／更新 Clip", parent=self):

            return



        use_acc = bool(self.app.accurate_cut_var.get()) if hasattr(self.app, "accurate_cut_var") else False



        def _export_worker() -> None:

            try:

                if is_audio_source:

                    out_file = cut_audio_clip_lossless(

                        audio_path=self.video_path,

                        output_dir=out_dir,

                        clip=self.clip,

                        index=idx,

                        audio_duration=self.video_dur,

                    )

                else:

                    out_file = cut_clip_lossless(

                        video_path=self.video_path,

                        output_dir=out_dir,

                        clip=self.clip,

                        global_offset_sec=0.0,

                        padding_sec=0.0,

                        index=idx,

                        video_duration=self.video_dur,

                        use_silence_snap=False,

                        accurate_reencode=use_acc,

                    )

                tag = "已覆蓋更新既有 Clip" if is_overwrite else "已依手動剪裁範圍無損輸出"

                self.app._learn_from_clip_kept(self.clip)

                self.app.log(tr_log(f"[單支輸出] {tag}：{out_file}"))

                if not self._closed:

                    ok_msg = tr_log(f"✓ {tag}：{out_file.name}")

                    def _show_ok(msg: str = ok_msg) -> None:
                        if not self._closed and self.winfo_exists():
                            self.play_status_var.set(msg)
                        if hasattr(self.app, "status_var"):
                            self.app.status_var.set(msg)

                    self.after(0, _show_ok)

            except Exception as exc:

                err_msg = str(exc)

                self.app.log(tr_log(f"[錯誤] 單支輸出失敗：{err_msg}"))

                if not self._closed:

                    def _show_err(msg: str = err_msg) -> None:
                        if not self._closed and self.winfo_exists():
                            messagebox.showerror(tr_log("輸出失敗"), msg, parent=self)

                    self.after(0, _show_err)



        threading.Thread(target=_export_worker, daemon=True).start()



    def _on_close(self) -> None:

        self._closed = True

        self._stop_playback()

        if self._scrub_job is not None:

            try:

                self.after_cancel(self._scrub_job)

            except Exception:

                pass

            self._scrub_job = None

        if getattr(self, "_wave_wheel_job", None) is not None:

            try:

                self.after_cancel(self._wave_wheel_job)

            except Exception:

                pass

            self._wave_wheel_job = None

        shutil.rmtree(self._tmp_dir, ignore_errors=True)

        owner_app = getattr(self, "app", None)
        if owner_app is not None and getattr(owner_app, "_active_tk_trim_dialog", None) is self:
            owner_app._active_tk_trim_dialog = None
            owner_app._active_tk_trim_key = None

        if not getattr(self, "_applied", False) and getattr(self, "_on_cancel", None) is not None:
            cb_cancel = self._on_cancel
            self._on_cancel = None
            try:
                cb_cancel()
            except Exception:
                pass

        self.destroy()


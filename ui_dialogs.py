"""ui_dialogs.py - 系統設定、主播記憶庫與批次排程視窗"""



from __future__ import annotations



import copy
import json
import os
import re
import stat
import subprocess
import sys
import time
import webbrowser
from i18n import (
    apply_i18n_to_widget_tree,
    canonicalize_builtin_name,
    canonicalize_builtin_path,
    localize_builtin_name,
    localize_builtin_path,
    t,
    to_canonical_zh,
    tr_log,
    tr_text,
)
import threading

import tkinter as tk
from ui_theme import (
    FONT_BODY,
    FONT_TITLE,
    calculate_centered_geometry,
    create_scrollable_frame,
    create_scrollable_readonly_text,
    enable_drag_multi_select,
    get_screen_work_area,
    style_toplevel_window,
)

from auth_cdp import is_symlink_or_reparse_point, sanitize_cdp_log_text

from mcp_client import (
    McpTestResult,
    _sanitize_error_text as _sanitize_mcp_error_text,
    test_mcp_connection,
)

from models import (

    AUTO_GROUP_PRIORITY_HINTS,

    AUTO_GROUP_PRIORITY_KEY_TO_LABEL,

    AUTO_GROUP_PRIORITY_LABEL_TO_KEY,

    BATCH_PRESET_AUTO,

    BATCH_PRESET_CURRENT,

    BatchJob,

    PRESETS,

    SONG_SPLIT_MODES,

    format_vod_group_key,

    parse_urls_from_text,

)

from pathlib import Path

from tkinter import (

    colorchooser,

    filedialog,

    messagebox,

    scrolledtext,

    ttk,

)

from typing import (

    Any,

    Callable,

    Dict,

    List,

    Optional,

    Sequence,

    Tuple,

)

_EASTER_EGG_SFX_DIR = Path(__file__).resolve().parent / "assets" / "sfx"
_PENGUIN_EASTER_EGG_SFX_FILES: Tuple[Path, Path, Path] = (
    _EASTER_EGG_SFX_DIR / "penguin_01.wav",
    _EASTER_EGG_SFX_DIR / "penguin_02.wav",
    _EASTER_EGG_SFX_DIR / "penguin_03.wav",
)


def _play_easter_egg_sfx_safe(sfx_path: Path) -> bool:
    """非同步播放彩蛋音效（缺檔、非 Windows 或連點例外一律安全靜默防呆，不拋錯）。"""
    try:
        p = Path(sfx_path)
        if not p.is_file():
            return False
        if sys.platform != "win32":
            return False
        import winsound

        winsound.PlaySound(str(p), winsound.SND_FILENAME | winsound.SND_ASYNC)
        return True
    except Exception:
        return False


def _stop_easter_egg_sfx_safe() -> None:
    """停止正在播放的彩蛋音效（例外安全防呆）。"""
    try:
        if sys.platform != "win32":
            return
        import winsound

        winsound.PlaySound(None, winsound.SND_PURGE)
    except Exception:
        pass

from whisper_engine import (

    COHERE_ENGINES,

    ENGINE_AUTO,

    ENGINE_KEY_TO_LABEL,

    ENGINE_LABEL_TO_KEY,

    _is_known_asr_engine_label,

    _resolve_asr_engine_key,

)

from ui_tags_groups import (

    VodGroupManagerDialog,

)



class BatchQueueWindow(tk.Toplevel):

    """多網址批次排程佇列管理視窗"""



    def __init__(self, app: "ClipperApp") -> None:

        super().__init__(app)

        self.app = app

        self.title(tr_text("多網址批次排程佇列"))

        self.geometry("940x560")

        self.transient(app)



        self._preset_choices = [BATCH_PRESET_AUTO, BATCH_PRESET_CURRENT] + list(PRESETS.keys())

        self._song_mode_choices = [BATCH_PRESET_CURRENT] + list(SONG_SPLIT_MODES)

        self.add_preset_var = tk.StringVar(value=BATCH_PRESET_AUTO)

        self.edit_preset_var = tk.StringVar(value=BATCH_PRESET_AUTO)

        self.add_song_mode_var = tk.StringVar(value=BATCH_PRESET_CURRENT)

        self.edit_song_mode_var = tk.StringVar(value=BATCH_PRESET_CURRENT)

        self._undo_stack: List[List[BatchJob]] = []



        # 若上次程式中途關閉留下執行中狀態，自動標為待處理（上次中斷）方便直接續跑或清除

        changed_stale = False

        if not self.app._batch_running:

            for job in self.app.batch_jobs:

                if job.status in ("執行中", "下載中", "分析中", "切片中") or job.status.endswith("..."):

                    job.status = "待處理"

                    job.note = "上次中斷(待續)"

                    changed_stale = True



        self._build_ui()
        self.app._fit_dialog_to_content(self, min_w=760, max_w=1100, min_h=420, max_h=760)

        if changed_stale:

            self.app._on_batch_jobs_changed()

        else:

            self.refresh_tree()

        self.bind("<Control-z>", self._undo_jobs)

        self.bind("<Control-Z>", self._undo_jobs)

        self.protocol("WM_DELETE_WINDOW", self._on_close)



    def _build_ui(self) -> None:

        input_frame = ttk.LabelFrame(self, text="新增直播網址（每行一個 YouTube 網址，支援 # 註解行）")

        input_frame.pack(side="top", fill="x", padx=10, pady=(8, 4))



        self.url_text = scrolledtext.ScrolledText(input_frame, height=4, font=("Consolas", 9))

        self.url_text.pack(fill="x", padx=6, pady=(4, 4))



        add_bar = ttk.Frame(input_frame)

        add_bar.pack(fill="x", padx=6, pady=(0, 6))

        ttk.Label(add_bar, text="情境預設：").pack(side="left", padx=(0, 4))

        ttk.Combobox(

            add_bar,

            textvariable=self.add_preset_var,

            values=self._preset_choices,

            state="readonly",

            width=20,

        ).pack(side="left", padx=(0, 8))

        ttk.Label(add_bar, text="拆歌：").pack(side="left", padx=(0, 4))

        ttk.Combobox(

            add_bar,

            textvariable=self.add_song_mode_var,

            values=self._song_mode_choices,

            state="readonly",

            width=16,

        ).pack(side="left", padx=(0, 8))

        ttk.Button(add_bar, text="加入佇列", command=self._add_from_text).pack(side="left", padx=(0, 6))

        ttk.Button(add_bar, text="從 .txt 匯入...", command=self._import_from_txt).pack(side="left")



        ctrl_bar = ttk.Frame(self)

        ctrl_bar.pack(side="bottom", fill="x", padx=10, pady=(4, 10))

        list_frame = ttk.LabelFrame(self, text="排程佇列清單（可個別指定每支直播的情境預設與拆歌模式）")

        list_frame.pack(side="top", fill="both", expand=True, padx=10, pady=4)



        tree_box = ttk.Frame(list_frame)

        tree_box.pack(fill="both", expand=True, padx=6, pady=4)



        cols = ("idx", "status", "preset", "song_mode", "url", "title", "clips", "note")

        self.tree = ttk.Treeview(tree_box, columns=cols, show="headings", selectmode="extended")
        enable_drag_multi_select(self.tree)

        self.tree.heading("idx", text="#")

        self.tree.heading("status", text="狀態")

        self.tree.heading("preset", text="情境預設")

        self.tree.heading("song_mode", text="拆歌模式")

        self.tree.heading("url", text="直播網址")

        self.tree.heading("title", text="直播標題")

        self.tree.heading("clips", text="精華數")

        self.tree.heading("note", text="備註")



        self.tree.column("idx", width=34, anchor="center", stretch=False)

        self.tree.column("status", width=66, anchor="center", stretch=False)

        self.tree.column("preset", width=136, anchor="center", stretch=False)

        self.tree.column("song_mode", width=116, anchor="center", stretch=False)

        self.tree.column("url", width=190, anchor="w")

        self.tree.column("title", width=180, anchor="w")

        self.tree.column("clips", width=52, anchor="center", stretch=False)

        self.tree.column("note", width=155, anchor="w")



        scroll = ttk.Scrollbar(tree_box, orient="vertical", command=self.tree.yview)

        self.tree.configure(yscrollcommand=scroll.set)

        self.tree.pack(side="left", fill="both", expand=True)

        scroll.pack(side="right", fill="y")

        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        self.tree.bind("<Button-3>", self._on_tree_right_click)

        self.tree.bind("<Control-a>", lambda _e: (self.tree.selection_set(self.tree.get_children()), "break")[1])

        self.tree.bind("<Control-A>", lambda _e: (self.tree.selection_set(self.tree.get_children()), "break")[1])

        self.tree.bind("<Delete>", lambda _e: self._remove_selected())

        self.tree.bind("<BackSpace>", lambda _e: self._remove_selected())



        preset_bar = ttk.Frame(list_frame)

        preset_bar.pack(fill="x", padx=6, pady=(0, 6))

        ttk.Label(preset_bar, text="修改選取項目的情境預設：").pack(side="left", padx=(0, 4))

        ttk.Combobox(

            preset_bar,

            textvariable=self.edit_preset_var,

            values=self._preset_choices,

            state="readonly",

            width=20,

        ).pack(side="left", padx=(0, 8))

        ttk.Label(preset_bar, text="拆歌：").pack(side="left", padx=(0, 4))

        ttk.Combobox(

            preset_bar,

            textvariable=self.edit_song_mode_var,

            values=self._song_mode_choices,

            state="readonly",

            width=16,

        ).pack(side="left", padx=(0, 6))

        ttk.Button(preset_bar, text="套用到選取項目", command=self._apply_preset_to_selected).pack(side="left")



        ttk.Button(ctrl_bar, text="移除選取", command=self._remove_selected).pack(side="left", padx=3)

        ttk.Button(ctrl_bar, text="🧹 清除剩餘進度", command=self._clear_remaining_jobs).pack(side="left", padx=3)

        ttk.Button(ctrl_bar, text="清空佇列", command=self._clear_all).pack(side="left", padx=3)

        ttk.Button(ctrl_bar, text="重設為待處理", command=self._reset_jobs).pack(side="left", padx=3)



        self.stop_btn = ttk.Button(

            ctrl_bar,

            text="⏹ 停止排程",

            command=self.app.stop_batch_queue,

            state="normal" if self.app._batch_running else "disabled",

            style="Danger.TButton",

        )

        self.stop_btn.pack(side="right", padx=4)

        self.start_btn = ttk.Button(

            ctrl_bar,

            text="★ 開始執行批次佇列",

            command=self.app.start_batch_queue,

            state="disabled" if self.app._batch_running else "normal",

        )

        self.start_btn.pack(side="right", padx=4)

        ttk.Checkbutton(

            ctrl_bar,

            text="免載完整直播檔",

            variable=self.app.cloud_cut_mode_var,

            command=self.app._on_toggle_cloud_cut_mode,

        ).pack(side="right", padx=(4, 8))

        ttk.Checkbutton(

            ctrl_bar,

            text="僅下載影片（不抓彈幕、不分析切片）",

            variable=self.app.batch_video_only_var,

        ).pack(side="right", padx=(8, 4))



    def _on_select(self, _event: object = None) -> None:

        sel = self.tree.selection()

        if not sel:

            return

        idx = int(sel[0])

        if 0 <= idx < len(self.app.batch_jobs):

            self.edit_preset_var.set(self.app.batch_jobs[idx].preset)

            self.edit_song_mode_var.set(getattr(self.app.batch_jobs[idx], "song_mode", BATCH_PRESET_CURRENT) or BATCH_PRESET_CURRENT)

    def _on_tree_right_click(self, event: tk.Event) -> None:
        row = self.tree.identify_row(event.y)
        if row and row not in self.tree.selection():
            self.tree.selection_set(row)
            self._on_select()
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label=tr_text("套用到選取項目"), command=self._apply_preset_to_selected)
        menu.add_command(label=tr_text("重設為待處理"), command=self._reset_jobs)
        menu.add_separator()
        menu.add_command(label=tr_text("移除選取"), command=self._remove_selected)
        menu.add_command(label=tr_text("🧹 清除剩餘進度"), command=self._clear_remaining_jobs)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()



    def _push_undo(self) -> None:

        self._undo_stack.append(copy.deepcopy(self.app.batch_jobs))

        if len(self._undo_stack) > 25:

            self._undo_stack = self._undo_stack[-25:]



    def _undo_jobs(self, _event: Optional[tk.Event] = None) -> Optional[str]:

        focused = self.focus_get()

        if focused is not None and focused.winfo_class() in ("Entry", "TEntry", "Text", "TCombobox"):

            return None

        if self.app._batch_running or not self._undo_stack:

            return None

        self.app.batch_jobs = self._undo_stack.pop()

        self.app._on_batch_jobs_changed()

        from i18n import t as _t
        self.app.log(_t("log.undo_batch", steps=len(self._undo_stack)))

        return "break"



    def _apply_preset_to_selected(self) -> None:

        sel = self.tree.selection()

        if not sel:

            messagebox.showinfo(tr_log("提示"), tr_log("請先在佇列清單中選取一或多個網址。"), parent=self)

            return

        self._push_undo()

        preset = self.edit_preset_var.get()

        song_mode = self.edit_song_mode_var.get() or BATCH_PRESET_CURRENT

        for item in sel:

            idx = int(item)

            if 0 <= idx < len(self.app.batch_jobs):

                self.app.batch_jobs[idx].preset = preset

                self.app.batch_jobs[idx].song_mode = song_mode

        self.app._on_batch_jobs_changed()



    def _add_from_text(self) -> None:

        raw = self.url_text.get("1.0", "end")

        urls = parse_urls_from_text(raw)

        if not urls:

            messagebox.showwarning(tr_log("提示"), tr_log("請輸入至少一個 YouTube 網址！"), parent=self)

            return

        preset = self.add_preset_var.get() or BATCH_PRESET_AUTO

        song_mode = self.add_song_mode_var.get() or BATCH_PRESET_CURRENT

        added = self.app.add_batch_urls(urls, preset=preset, song_mode=song_mode)

        self.url_text.delete("1.0", "end")

        self.app.log(tr_log(f"[批次佇列] 已新增 {added} 個網址（預設：{preset}｜拆歌：{song_mode}，目前佇列共 {len(self.app.batch_jobs)} 筆）。"))



    def _import_from_txt(self) -> None:

        p = filedialog.askopenfilename(

            parent=self,

            filetypes=[("文字檔 (*.txt)", "*.txt"), ("所有檔案", "*.*")],

        )

        if not p:

            return

        try:

            raw = Path(p).read_text(encoding="utf-8", errors="ignore")

            urls = parse_urls_from_text(raw)

            preset = self.add_preset_var.get() or BATCH_PRESET_AUTO

            song_mode = self.add_song_mode_var.get() or BATCH_PRESET_CURRENT

            added = self.app.add_batch_urls(urls, preset=preset, song_mode=song_mode)

            self.app.log(tr_log(f"[批次佇列] 已從 {Path(p).name} 匯入 {added} 個網址（預設：{preset}｜拆歌：{song_mode}）。"))

        except Exception as exc:

            messagebox.showerror(tr_log("錯誤"), tr_log(f"讀取網址清單失敗：{exc}"), parent=self)



    def _remove_selected(self) -> None:

        if self.app._batch_running:

            messagebox.showwarning(tr_log("提示"), tr_log("批次排程執行中，請先等待完成或停止後再移除項目。"), parent=self)

            return

        sel = self.tree.selection()

        if not sel:

            return

        self._push_undo()

        indices = sorted((int(i) for i in sel), reverse=True)

        for idx in indices:

            if 0 <= idx < len(self.app.batch_jobs):

                self.app.batch_jobs.pop(idx)

        self.app._on_batch_jobs_changed()



    def _clear_remaining_jobs(self) -> None:

        """清除所有尚未完成（待處理／中斷／失敗／略過）的剩餘排程項目，僅保留已完成紀錄"""

        if self.app._batch_running:

            messagebox.showwarning(tr_log("提示"), tr_log("批次排程執行中，請先停止排程後再清除剩餘進度。"), parent=self)

            return

        rem = [j for j in self.app.batch_jobs if j.status != "已完成"]

        if not rem:

            if hasattr(self.app, "status_var"):
                self.app.status_var.set(tr_log("目前沒有未完成的剩餘排程項目。"))

            return

        self._push_undo()

        self.app.batch_jobs = [j for j in self.app.batch_jobs if j.status == "已完成"]

        self.app._on_batch_jobs_changed()

        msg = tr_log(f"[批次排程] 已清除 {len(rem)} 筆剩餘未完成項目（按 Ctrl+Z 可復原）。")
        self.app.log(msg)
        if hasattr(self.app, "status_var"):
            self.app.status_var.set(msg)



    def _clear_all(self) -> None:

        if self.app._batch_running:

            messagebox.showwarning(tr_log("提示"), tr_log("批次排程執行中，請先停止後再清空佇列。"), parent=self)

            return

        if not self.app.batch_jobs:

            return

        cnt = len(self.app.batch_jobs)
        self._push_undo()

        self.app.batch_jobs.clear()

        self.app._on_batch_jobs_changed()
        msg = tr_log(f"[批次排程] 已清空 {cnt} 筆排程佇列（按 Ctrl+Z 可復原）。")
        self.app.log(msg)
        if hasattr(self.app, "status_var"):
            self.app.status_var.set(msg)



    def _reset_jobs(self) -> None:

        if self.app._batch_running:

            messagebox.showwarning(tr_log("提示"), tr_log("批次排程執行中，無法重設狀態。"), parent=self)

            return

        self._push_undo()

        sel = self.tree.selection()

        targets = [int(i) for i in sel] if sel else list(range(len(self.app.batch_jobs)))

        for idx in targets:

            if 0 <= idx < len(self.app.batch_jobs):

                job = self.app.batch_jobs[idx]

                if job.status != "待處理":

                    job.status = "待處理"

                    job.note = ""

                    job.clip_count = 0

        self.app._on_batch_jobs_changed()



    def refresh_tree(self) -> None:

        if not self.winfo_exists():

            return

        if hasattr(self, "stop_btn"):

            self.stop_btn.configure(state="normal" if self.app._batch_running else "disabled")

        if hasattr(self, "start_btn"):

            self.start_btn.configure(state="disabled" if self.app._batch_running else "normal")

        for item in self.tree.get_children():

            self.tree.delete(item)

        for idx, job in enumerate(self.app.batch_jobs):

            self.tree.insert(

                "",

                "end",

                iid=str(idx),

                values=(

                    f"{idx + 1:02d}",

                    job.status,

                    job.preset,

                    getattr(job, "song_mode", BATCH_PRESET_CURRENT) or BATCH_PRESET_CURRENT,

                    job.url,

                    job.title,

                    str(job.clip_count) if job.clip_count else "-",

                    job.note,

                ),

            )



    def _on_close(self) -> None:

        self.app._batch_window = None

        self.destroy()



SHEET_EXACT_POLICY_LABEL_TO_KEY = {

    "僅執行表格指定的區間": "only_specified",

    "執行指定區間 ＋ 額外 AI 全場搜尋": "specified_plus_ai",

}



SHEET_EXACT_POLICY_KEY_TO_LABEL = {v: k for k, v in SHEET_EXACT_POLICY_LABEL_TO_KEY.items()}



SHEET_APPROX_POLICY_LABEL_TO_KEY = {

    "只用 AI 精準搜尋標記的時間點附近": "ai_around_only",

    "標記時間點附近 ＋ AI 全場精華都找": "ai_around_and_all",

    "略過不處理": "skip",

}



SHEET_APPROX_POLICY_KEY_TO_LABEL = {v: k for k, v in SHEET_APPROX_POLICY_LABEL_TO_KEY.items()}



SHEET_INVALID_POLICY_LABEL_TO_KEY = {

    "自動改用 AI 全場搜尋": "ai_full",

    "標記格式錯誤並略過不下載": "skip",

}



SHEET_INVALID_POLICY_KEY_TO_LABEL = {v: k for k, v in SHEET_INVALID_POLICY_LABEL_TO_KEY.items()}



class StreamerMemoryDialog(tk.Toplevel):

    """主播專屬學習記憶檢視與編輯視窗（查看剪裁手感校準、專屬梗詞、正例／負例與自訂補充筆記）"""



    def __init__(self, app: "ClipperApp") -> None:

        super().__init__(app)

        self.app = app

        self.title(tr_text("主播專屬學習記憶（越剪越準）"))

        self.geometry("920x620")

        self.minsize(780, 520)



        self._current_streamer: str = ""

        self.enabled_var = tk.BooleanVar(value=bool(app.streamer_memory_enabled_var.get()))

        self.cal_info_var = tk.StringVar(value=t("memory.cal_init"))

        self.meme_info_var = tk.StringVar(value=t("memory.meme_init"))



        self._saved_notes_text: str = ""
        self._build_ui()

        self._refresh_streamer_list(select_name=app._get_current_streamer_name())
        self.app._fit_dialog_to_content(self, min_w=740, max_w=1080, min_h=440, max_h=760)

        self.protocol("WM_DELETE_WINDOW", self._request_close)
        self.bind("<Escape>", self._request_close)



    def _build_ui(self) -> None:

        top = ttk.Frame(self)

        top.pack(fill="x", padx=12, pady=(10, 4))

        ttk.Checkbutton(

            top,

            text="啟用主播專屬學習記憶（自動學習剪裁手感、保留／刪除品味與專屬梗詞，注入 AI 提升準確度）",

            variable=self.enabled_var,

            command=self._on_toggle_enabled,

        ).pack(side="left")



        body = ttk.Frame(self)

        body.pack(fill="both", expand=True, padx=12, pady=6)



        # 左側：主播清單

        left = ttk.LabelFrame(body, text="已學習主播")

        left.pack(side="left", fill="y", padx=(0, 8))



        self.streamer_lb = tk.Listbox(left, width=22, exportselection=False, font=("Microsoft JhengHei UI", 10))

        self.streamer_lb.pack(fill="both", expand=True, padx=6, pady=(6, 4))

        self.streamer_lb.bind("<<ListboxSelect>>", lambda _e: self._on_select_streamer())



        lbtn = ttk.Frame(left)

        lbtn.pack(fill="x", padx=6, pady=(0, 6))

        ttk.Button(lbtn, text="＋ 新增", command=self._add_streamer).pack(side="left", padx=(0, 4))

        self.delete_memory_btn = ttk.Button(lbtn, text=t("memory.delete_btn"), command=self._reset_current)
        self.delete_memory_btn.pack(side="right")



        # 右側：詳細學習記憶

        right = ttk.Frame(body)

        right.pack(side="left", fill="both", expand=True)



        # 1. 剪裁手感與專屬梗詞摘要

        stat_box = ttk.LabelFrame(right, text="自動學習狀態（剪裁手感校準＋專屬梗詞）")

        stat_box.pack(fill="x", pady=(0, 6))

        ttk.Label(stat_box, textvariable=self.cal_info_var, foreground="#1a5fb4", wraplength=640, justify="left").pack(

            anchor="w", padx=8, pady=(6, 2)

        )

        ttk.Label(stat_box, textvariable=self.meme_info_var, foreground="#444", wraplength=640, justify="left").pack(

            anchor="w", padx=8, pady=(0, 6)

        )



        # 2. 自訂補充筆記

        note_box = ttk.LabelFrame(right, text="給 AI 的專屬補充筆記（可手寫這位主播的特色與不想剪的雷區）")

        note_box.pack(fill="x", pady=(0, 6))

        self.notes_text = scrolledtext.ScrolledText(note_box, height=3, font=("Microsoft JhengHei UI", 9), wrap="word")

        self.notes_text.pack(fill="x", padx=6, pady=(6, 4))
        self.notes_text.bind("<<Modified>>", self._on_notes_modified)

        note_act = ttk.Frame(note_box)

        note_act.pack(fill="x", padx=6, pady=(0, 6))

        self.notes_status_var = tk.StringVar(value="")
        ttk.Label(note_act, textvariable=self.notes_status_var, foreground="#15803d", font=("Microsoft JhengHei UI", 8)).pack(side="left")

        self.save_notes_btn = ttk.Button(note_act, text="✓ 儲存筆記", command=self._save_notes, state="disabled")
        self.save_notes_btn.pack(side="right")



        # 3. 正例與負例清單（並排）

        lists_row = ttk.Frame(right)

        lists_row.pack(fill="both", expand=True)



        pos_box = ttk.LabelFrame(lists_row, text="保留正例（AI 會多找類似笑點｜支援 Ctrl/Shift 多選）")

        pos_box.pack(side="left", fill="both", expand=True, padx=(0, 4))

        self.pos_lb = tk.Listbox(

            pos_box,

            selectmode="extended",

            exportselection=False,

            font=("Microsoft JhengHei UI", 9),

        )
        enable_drag_multi_select(self.pos_lb)

        self.pos_lb.pack(fill="both", expand=True, padx=6, pady=(6, 4))

        self.pos_lb.bind("<Delete>", lambda _e: self._del_positive())

        self.pos_lb.bind("<BackSpace>", lambda _e: self._del_positive())

        self.pos_lb.bind("<Control-a>", lambda _e: (self.pos_lb.selection_set(0, "end"), "break")[1])

        self.pos_lb.bind("<Control-A>", lambda _e: (self.pos_lb.selection_set(0, "end"), "break")[1])

        ttk.Button(pos_box, text="移除選取正例", command=self._del_positive).pack(anchor="e", padx=6, pady=(0, 6))



        neg_box = ttk.LabelFrame(lists_row, text="排除負例（AI 會少挑這類片段｜支援 Ctrl/Shift 多選）")

        neg_box.pack(side="left", fill="both", expand=True, padx=(4, 0))

        self.neg_lb = tk.Listbox(

            neg_box,

            selectmode="extended",

            exportselection=False,

            font=("Microsoft JhengHei UI", 9),

        )
        enable_drag_multi_select(self.neg_lb)

        self.neg_lb.pack(fill="both", expand=True, padx=6, pady=(6, 4))

        self.neg_lb.bind("<Delete>", lambda _e: self._del_negative())

        self.neg_lb.bind("<BackSpace>", lambda _e: self._del_negative())

        self.neg_lb.bind("<Control-a>", lambda _e: (self.neg_lb.selection_set(0, "end"), "break")[1])

        self.neg_lb.bind("<Control-A>", lambda _e: (self.neg_lb.selection_set(0, "end"), "break")[1])

        ttk.Button(neg_box, text="移除選取負例", command=self._del_negative).pack(anchor="e", padx=6, pady=(0, 6))

        self._undo_stack: List[dict[str, Any]] = []

        self.bind("<Control-z>", self._undo_memory)

        self.bind("<Control-Z>", self._undo_memory)



    def _on_toggle_enabled(self) -> None:

        self.app.streamer_memory_enabled_var.set(bool(self.enabled_var.get()))

        self.app._save_config()



    def _refresh_streamer_list(self, select_name: str = "") -> None:

        names = self.app.streamer_memory.list_streamers()

        self.streamer_lb.delete(0, "end")

        for n in names:

            self.streamer_lb.insert("end", n)

        target = select_name if select_name in names else (names[0] if names else "")

        if target:

            idx = names.index(target)

            self.streamer_lb.selection_set(idx)

            self.streamer_lb.see(idx)

            self._current_streamer = target

            self._render_profile(target)

        else:

            self._current_streamer = ""

            self._render_profile("")



    def _on_select_streamer(self) -> None:

        sel = self.streamer_lb.curselection()

        if not sel:

            return

        name = str(self.streamer_lb.get(sel[0]))
        if name == self._current_streamer:
            return
        if self._is_notes_dirty():
            from ui_theme import ask_unsaved_changes_three_way

            ans = ask_unsaved_changes_three_way(self)
            if ans is None:
                names = list(self.streamer_lb.get(0, "end"))
                if self._current_streamer in names:
                    old_idx = names.index(self._current_streamer)
                    self.streamer_lb.selection_clear(0, "end")
                    self.streamer_lb.selection_set(old_idx)
                    self.streamer_lb.see(old_idx)
                return
            if ans is True:
                self._save_notes()

        self._current_streamer = name

        self._render_profile(name)



    def refresh_i18n(self) -> None:
        if self.winfo_exists():
            self._render_profile(self._current_streamer)

    def _render_profile(self, name: str) -> None:

        self.pos_lb.delete(0, "end")

        self.neg_lb.delete(0, "end")

        self.notes_text.delete("1.0", "end")
        if hasattr(self, "notes_status_var"):
            self.notes_status_var.set("")

        prof = self.app.streamer_memory.get_profile(name) if name else None

        if prof is None:

            self.cal_info_var.set(t("memory.no_record"))

            self.meme_info_var.set(t("memory.meme_empty_short"))
            self._saved_notes_text = ""
            self.notes_text.edit_modified(False)
            self._update_notes_dirty_state()

            return

        cal = self.app.streamer_memory.get_trim_calibration(name)

        if cal:

            ds, de, n = cal

            self.cal_info_var.set(
                t("memory.cal_active", name=prof.name, count=n, ds=ds, de=de)
            )

        else:

            self.cal_info_var.set(
                t("memory.cal_warming", name=prof.name, count=len(prof.trim_samples))
            )

        memes = self.app.streamer_memory.get_top_memes(name, limit=15, min_count=2)

        if memes:
            self.meme_info_var.set(t("memory.meme_list", items="、".join(memes)))
        else:
            self.meme_info_var.set(t("memory.meme_pending"))

        self.notes_text.insert("1.0", prof.custom_notes)
        self._saved_notes_text = str(prof.custom_notes or "")
        self.notes_text.edit_modified(False)
        self._update_notes_dirty_state()

        for item in prof.positive_clips:

            dur = int(item.get("duration", 0) or 0)

            dur_s = f"[{dur}s] " if dur > 0 else ""

            self.pos_lb.insert("end", f"{dur_s}{item.get('title', '')}")

        for item in prof.negative_clips:

            self.neg_lb.insert("end", str(item.get("title", "")))



    def _add_streamer(self) -> None:

        dlg = tk.Toplevel(self)

        dlg.title(tr_text("新增主播記憶"))

        dlg.transient(self)

        dlg.grab_set()

        btn_row = ttk.Frame(dlg)
        btn_row.pack(side="bottom", fill="x", padx=12, pady=(4, 10))

        # 範例文字拆成緊密相連的純標籤，保留完全原生靜態外觀，僅於記憶體中支援獨立 5 連擊彩蛋
        prompt_text = t("example.streamer_names")
        egg_token_1 = "熙歌180"
        egg_token_2 = "露恰可愛"
        egg_target_1 = "熙歌145"
        egg_target_2 = "露恰超可愛"
        egg_combo_threshold = 5
        egg_combo_timeout_ms = 1000

        egg1_var = tk.StringVar(value=egg_token_1)
        egg2_var = tk.StringVar(value=egg_token_2)
        egg_states: Dict[str, Dict[str, Any]] = {
            "xige": {
                "count": 0,
                "last_ts": 0.0,
                "triggered": False,
                "after_id": None,
                "var": egg1_var,
                "target": egg_target_1,
            },
            "lucha": {
                "count": 0,
                "last_ts": 0.0,
                "triggered": False,
                "after_id": None,
                "var": egg2_var,
                "target": egg_target_2,
            },
        }
        clock_fn = getattr(self, "_easter_egg_clock", time.monotonic)

        def _make_egg_click_handler(egg_key: str) -> Any:
            def _on_click(_event: object = None) -> None:
                st = egg_states[egg_key]
                if st["triggered"]:
                    return
                now = float(clock_fn())
                if st["after_id"] is not None:
                    try:
                        dlg.after_cancel(st["after_id"])
                    except Exception:
                        pass
                    st["after_id"] = None
                if st["count"] > 0 and (now - float(st["last_ts"])) * 1000.0 > egg_combo_timeout_ms:
                    st["count"] = 0
                st["count"] += 1
                st["last_ts"] = now
                if st["count"] >= egg_combo_threshold:
                    st["triggered"] = True
                    st["count"] = 0
                    st["var"].set(st["target"])
                    return

                def _reset_combo() -> None:
                    st["after_id"] = None
                    if not st["triggered"]:
                        st["count"] = 0

                try:
                    st["after_id"] = dlg.after(egg_combo_timeout_ms, _reset_combo)
                except Exception:
                    st["after_id"] = None

            return _on_click

        egg_handlers = {
            "xige": _make_egg_click_handler("xige"),
            "lucha": _make_egg_click_handler("lucha"),
        }

        prompt_row = ttk.Frame(dlg)
        prompt_row.pack(side="top", anchor="w", padx=12, pady=(12, 4))

        idx1 = prompt_text.find(egg_token_1)
        idx2 = prompt_text.find(egg_token_2, idx1 + len(egg_token_1)) if idx1 >= 0 else -1
        if idx1 >= 0 and idx2 >= 0:
            prefix_txt = prompt_text[:idx1]
            middle_txt = prompt_text[idx1 + len(egg_token_1):idx2]
            suffix_txt = prompt_text[idx2 + len(egg_token_2):]
            if prefix_txt:
                lbl_pre = ttk.Label(prompt_row, text=prefix_txt)
                lbl_pre._vtp_i18n_skip = True
                lbl_pre.pack(side="left")
            egg1_lbl = ttk.Label(prompt_row, textvariable=egg1_var)
            egg1_lbl._vtp_i18n_skip = True
            egg1_lbl.pack(side="left")
            egg1_lbl.bind("<Button-1>", egg_handlers["xige"])
            if middle_txt:
                lbl_mid = ttk.Label(prompt_row, text=middle_txt)
                lbl_mid._vtp_i18n_skip = True
                lbl_mid.pack(side="left")
            egg2_lbl = ttk.Label(prompt_row, textvariable=egg2_var)
            egg2_lbl._vtp_i18n_skip = True
            egg2_lbl.pack(side="left")
            egg2_lbl.bind("<Button-1>", egg_handlers["lucha"])
            if suffix_txt:
                lbl_suf = ttk.Label(prompt_row, text=suffix_txt)
                lbl_suf._vtp_i18n_skip = True
                lbl_suf.pack(side="left")
        else:
            fallback_lbl = ttk.Label(prompt_row, text=prompt_text)
            fallback_lbl._vtp_i18n_skip = True
            fallback_lbl.pack(side="left")
            egg1_lbl = fallback_lbl
            egg2_lbl = fallback_lbl

        dlg._easter_egg_widgets = {"xige": egg1_lbl, "lucha": egg2_lbl}
        dlg._easter_egg_vars = {"xige": egg1_var, "lucha": egg2_var}
        dlg._easter_egg_handlers = egg_handlers
        dlg._easter_egg_states = egg_states
        self._last_add_streamer_dialog = dlg

        name_var = tk.StringVar(value=self.app._get_current_streamer_name())

        ent = ttk.Entry(dlg, textvariable=name_var)

        ent.pack(side="top", fill="x", padx=12, pady=(0, 6))

        ent.focus_set()



        def _ok() -> None:

            nm = name_var.get().strip()

            if not nm:

                return

            self.app.streamer_memory.set_custom_notes(nm, "")

            dlg.destroy()

            self._refresh_streamer_list(select_name=nm)



        ttk.Button(btn_row, text="確定", command=_ok).pack(side="right")
        ttk.Button(btn_row, text="取消", command=dlg.destroy).pack(side="right", padx=(0, 6))
        ent.bind("<Return>", lambda _e: _ok())
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        if hasattr(self.app, "_fit_dialog_to_content"):
            self.app._fit_dialog_to_content(dlg, min_w=340, max_w=520, min_h=130, max_h=220)



    def _is_notes_dirty(self) -> bool:
        if not self._current_streamer:
            return False
        return self.notes_text.get("1.0", "end-1c") != self._saved_notes_text

    def _update_notes_dirty_state(self) -> None:
        if hasattr(self, "save_notes_btn") and self.save_notes_btn.winfo_exists():
            self.save_notes_btn.configure(state="normal" if self._is_notes_dirty() else "disabled")

    def _on_notes_modified(self, _event: object = None) -> None:
        try:
            if self.notes_text.edit_modified():
                self.notes_text.edit_modified(False)
        except Exception:
            pass
        if self._is_notes_dirty() and hasattr(self, "notes_status_var"):
            self.notes_status_var.set("")
        self._update_notes_dirty_state()

    def _save_notes(self) -> None:

        if not self._current_streamer:

            return

        new_notes = self.notes_text.get("1.0", "end-1c")
        self.app.streamer_memory.set_custom_notes(self._current_streamer, new_notes)
        self._saved_notes_text = new_notes
        self.notes_text.edit_modified(False)
        self._update_notes_dirty_state()
        msg = tr_log(f"✓ 已儲存「{self._current_streamer}」的專屬 AI 筆記")
        if hasattr(self, "notes_status_var"):
            self.notes_status_var.set(msg)
        self.app.log(tr_log(f"[主播記憶] {msg}"))



    def _push_undo(self) -> None:

        self._undo_stack.append(copy.deepcopy(self.app.streamer_memory.profiles))

        if len(self._undo_stack) > 20:

            self._undo_stack = self._undo_stack[-20:]



    def _undo_memory(self, _event: Optional[tk.Event] = None) -> Optional[str]:

        focused = self.focus_get()

        if focused is not None and focused.winfo_class() in ("Entry", "TEntry", "Text", "TCombobox"):

            return None

        if not self._undo_stack:

            return None

        self.app.streamer_memory.profiles = self._undo_stack.pop()

        self.app.streamer_memory.save()

        self._refresh_streamer_list(select_name=self._current_streamer)

        return "break"



    def _del_positive(self) -> None:

        sel = self.pos_lb.curselection()

        if not self._current_streamer or not sel:

            return

        self._push_undo()

        for idx in sorted({int(i) for i in sel}, reverse=True):

            self.app.streamer_memory.delete_positive(self._current_streamer, idx)

        self._render_profile(self._current_streamer)



    def _del_negative(self) -> None:

        sel = self.neg_lb.curselection()

        if not self._current_streamer or not sel:

            return

        self._push_undo()

        for idx in sorted({int(i) for i in sel}, reverse=True):

            self.app.streamer_memory.delete_negative(self._current_streamer, idx)

        self._render_profile(self._current_streamer)



    def _reset_current(self) -> None:

        if not self._current_streamer:

            return

        if not messagebox.askyesno(

            t("memory.confirm_delete_title"),

            t("memory.confirm_delete_msg", name=self._current_streamer),

            parent=self,

        ):

            return

        self._push_undo()

        self.app.streamer_memory.reset_streamer(self._current_streamer)

        self._refresh_streamer_list()



    def _request_close(self, _event: object = None) -> None:
        if self._is_notes_dirty():
            from ui_theme import ask_unsaved_changes_three_way

            ans = ask_unsaved_changes_three_way(self)
            if ans is None:
                return
            if ans is True:
                self._save_notes()
        self._on_close()

    def _on_close(self) -> None:

        self.app._memory_window = None

        self.destroy()



class AppSettingsDialog(tk.Toplevel):

    """全系統設定視窗（下載前確認檔名開關＋自動分類優先級＋MCP 連線設定與即時測試＋表格時間軸偏好設置）"""



    def __init__(self, app: "ClipperApp") -> None:

        super().__init__(app)

        # This dialog measures its complete translated content before its only visible map.
        self._vtp_manual_show = True

        self.app = app

        self.title(tr_text("⚙ 系統設定（下載確認 / 自動分類 / 偏好設置 / MCP 連線）"))

        self.transient(app)



        # 勾選＝顯示確認視窗（與 skip_download_confirm_var 反向，方便直覺操作）

        self.show_confirm_var = tk.BooleanVar(value=not bool(app.skip_download_confirm_var.get()))

        self.background_run_var = tk.BooleanVar(value=bool(app.background_run_var.get()))

        self.prefer_streamlink_twitch_var = tk.BooleanVar(
            value=bool(getattr(app, "prefer_streamlink_twitch_var", tk.BooleanVar(value=True)).get())
        )

        self.youtube_sponsorblock_var = tk.BooleanVar(
            value=bool(getattr(app, "youtube_sponsorblock_var", tk.BooleanVar(value=False)).get())
        )

        self.auto_check_updates_var = tk.BooleanVar(
            value=bool(getattr(app, "auto_check_updates_var", tk.BooleanVar(value=True)).get())
        )

        _cur_max_live = max(1, min(10, int(getattr(app, "MAX_CONCURRENT_LIVE_RECORDS", 3) or 3)))
        self.max_concurrent_live_records_var = tk.IntVar(value=_cur_max_live)

        self.plugin_stream_mode_var = tk.StringVar(

            value=app.BRIDGE_STREAM_MODE_LABELS.get(app.bridge_stream_mode_var.get(), app.BRIDGE_STREAM_MODE_LABELS["full_analyze"])

        )

        self.plugin_quality_var = tk.StringVar(value=app.bridge_video_quality_var.get())

        self.auto_group_enabled_var = tk.BooleanVar(value=bool(app.auto_group_enabled_var.get()))

        self.auto_group_create_streamer_var = tk.BooleanVar(value=bool(app.auto_group_create_streamer_var.get()))

        self.auto_group_streamer_root_var = tk.StringVar(

            value=localize_builtin_path("vod_group", app.auto_group_streamer_root_var.get().strip() or "主播")

        )

        _cur_prio = app.auto_group_priority_var.get().strip() or "uploader_first"

        self.auto_group_priority_lbl_var = tk.StringVar(

            value=AUTO_GROUP_PRIORITY_KEY_TO_LABEL.get(

                _cur_prio,

                AUTO_GROUP_PRIORITY_KEY_TO_LABEL["uploader_first"],

            )

        )

        self.auto_group_hint_var = tk.StringVar(

            value=tr_text(

                AUTO_GROUP_PRIORITY_HINTS.get(_cur_prio, AUTO_GROUP_PRIORITY_HINTS["uploader_first"])

            ).replace("\r", " ").replace("\n", " ")

        )
        self._penguin_egg_count: int = 0
        self._penguin_egg_last_sfx3_ts: Optional[float] = None
        self._penguin_egg_sfx3_cooldown_sec: float = 8.5
        self._penguin_egg_clock: Callable[[], float] = getattr(app, "_easter_egg_clock", time.monotonic)
        self._penguin_egg_sfx_files: Tuple[Path, Path, Path] = _PENGUIN_EASTER_EGG_SFX_FILES
        self._penguin_egg_player: Optional[Callable[[Path], Any]] = getattr(app, "_easter_egg_sfx_player", None)

        self.exact_policy_lbl_var = tk.StringVar(

            value=SHEET_EXACT_POLICY_KEY_TO_LABEL.get(app.sheet_exact_policy_var.get(), "僅執行表格指定的區間")

        )

        self.approx_policy_lbl_var = tk.StringVar(

            value=SHEET_APPROX_POLICY_KEY_TO_LABEL.get(app.sheet_approx_policy_var.get(), "只用 AI 精準搜尋標記的時間點附近")

        )

        self.invalid_policy_lbl_var = tk.StringVar(

            value=SHEET_INVALID_POLICY_KEY_TO_LABEL.get(app.sheet_invalid_policy_var.get(), "自動改用 AI 全場搜尋")

        )

        self.ai_chunk_size_var = tk.IntVar(value=max(1, int(app.ai_chunk_size_var.get())))
        self.ai_timeout_sec_var = tk.IntVar(value=max(20, int(app.ai_timeout_sec_var.get())))
        self.song_lyrics_fallback_var = tk.BooleanVar(value=bool(app.song_lyrics_fallback_var.get()))
        self.auto_sync_models_on_startup_var = tk.BooleanVar(
            value=bool(app.auto_sync_models_on_startup_var.get())
        )
        self.tab1_asr_engine_lbl_var = tk.StringVar(
            value=app.tab1_asr_engine_lbl_var.get() or ENGINE_KEY_TO_LABEL[ENGINE_AUTO]
        )
        self.whisper_device_lbl_var = tk.StringVar(value=t("settings.whisper_device_" + app.whisper_device_var.get()))

        self._background_run_trace_id = self.app.background_run_var.trace_add(

            "write", self._sync_background_run_setting

        )
        self._dirty_trace_records: List[Tuple[tk.Variable, str]] = []
        self._initial_snapshot: Dict[str, Any] = {}

        self._build_ui()
        self._bind_dirty_traces()

        self.protocol("WM_DELETE_WINDOW", self._request_close)
        self.bind("<Escape>", self._request_close)

        self._prepare_settings_geometry_and_show()


    def _update_cuda_runtime_status(
        self,
        status: Optional[dict[str, Any]],
        *,
        installing: bool = False,
    ) -> None:
        if not hasattr(self, "cuda_runtime_status_var"):
            return
        if status is None:
            message = t("cuda_runtime.status_checking")
            has_gpu = False
            ready = False
        elif status.get("has_nvidia") and status.get("runtime_ready"):
            message = t("cuda_runtime.status_ready")
            has_gpu = True
            ready = True
        elif status.get("has_nvidia"):
            message = t("cuda_runtime.status_missing")
            has_gpu = True
            ready = False
        else:
            message = t("cuda_runtime.status_no_gpu")
            has_gpu = False
            ready = False
        if bool(self.app.local_only_privacy_var.get()):
            message = t("cuda_runtime.status_local_only")
        self.cuda_runtime_status_var.set(message)
        self.cuda_runtime_install_btn.configure(
            state="disabled" if installing or ready or not has_gpu else "normal"
        )

    def _prepare_settings_geometry_and_show(self) -> None:
        """Measure translated sections, fit the work area, center, then show once."""
        try:
            if not getattr(self, "_vtp_styled", False):
                style_toplevel_window(self)
            if not getattr(self, "_vtp_i18n_applied", False):
                apply_i18n_to_widget_tree(self)
                self._vtp_i18n_applied = True
            if hasattr(self, "_reset_initial_snapshot"):
                self._reset_initial_snapshot()
            self.update_idletasks()
            content = self._settings_content
            footer = self._settings_button_bar
            content_h = max(content.winfo_reqheight(), content.winfo_height())
            content_w = max(content.winfo_reqwidth(), content.winfo_width())
            footer_h = max(footer.winfo_reqheight(), footer.winfo_height()) + 18
            work_area = get_screen_work_area(self)
            requested_w = max(700, content_w + 48)
            requested_h = max(480, content_h + footer_h + 18)
            parent_bounds = None
            if self.app.winfo_exists() and self.app.winfo_viewable():
                parent_bounds = (
                    self.app.winfo_rootx(), self.app.winfo_rooty(),
                    self.app.winfo_width(), self.app.winfo_height(),
                )
            width, height, x, y = calculate_centered_geometry(
                requested_w, requested_h, work_area, parent_bounds
            )
            self.minsize(min(620, width), min(480, height))
            self.geometry(f"{width}x{height}+{x}+{y}")
            self._vtp_prepared = True
        except Exception:
            pass
        self.deiconify()



    def _build_ui(self) -> None:

        # 底部動作列先固定（Fixed Footer First），確保螢幕縮放或設定項目增加時按鈕永遠可見。
        btn_bar = ttk.Frame(self)
        self._settings_button_bar = btn_bar
        btn_bar.pack(side="bottom", fill="x", padx=12, pady=(4, 10))

        # 設定項目會隨功能增加；使用共用可捲動內容區（含 Enter/Leave/Destroy 滾輪安全清理）。
        scroll_outer, content, canvas, _scrollbar = create_scrollable_frame(self)
        self._settings_canvas = canvas
        self._settings_content = content
        scroll_outer.pack(side="top", fill="both", expand=True)



        # 區塊 1：下載行為設定

        dl_frame = ttk.LabelFrame(content, text="1. 下載前確認設定")

        dl_frame.pack(fill="x", padx=12, pady=(10, 6))

        ttk.Checkbutton(

            dl_frame,

            text="下載前顯示確認檔名視窗",

            variable=self.show_confirm_var,

        ).pack(anchor="w", padx=10, pady=6)

        ttk.Checkbutton(

            dl_frame,

            text="關閉主視窗時改為背景運行（不中斷下載與插件連線）",

            variable=self.background_run_var,

            command=self._on_background_run_changed,

        ).pack(anchor="w", padx=10, pady=(0, 6))

        ttk.Checkbutton(

            dl_frame,

            text=t("settings.prefer_streamlink_twitch"),

            variable=self.prefer_streamlink_twitch_var,

        ).pack(anchor="w", padx=10, pady=(0, 6))

        ttk.Checkbutton(

            dl_frame,

            text=t("settings.youtube_sponsorblock"),

            variable=self.youtube_sponsorblock_var,

        ).pack(anchor="w", padx=10, pady=(0, 6))

        update_row = ttk.Frame(dl_frame)
        update_row.pack(fill="x", padx=10, pady=(0, 6))
        ttk.Checkbutton(
            update_row,
            text=t("settings.auto_check_updates"),
            variable=self.auto_check_updates_var,
        ).pack(side="left", anchor="w")
        self.check_update_btn = ttk.Button(
            update_row,
            text=t("settings.btn_check_update_now"),
            command=self._check_update_now,
        )
        self.check_update_btn.pack(side="right", padx=(8, 0))

        live_cap_row = ttk.Frame(dl_frame)
        live_cap_row.pack(fill="x", padx=10, pady=(0, 6))
        ttk.Label(live_cap_row, text=t("settings.max_concurrent_live_label")).pack(side="left")
        self.max_concurrent_live_spin = ttk.Spinbox(
            live_cap_row,
            from_=1,
            to=10,
            width=5,
            textvariable=self.max_concurrent_live_records_var,
        )
        self.max_concurrent_live_spin.pack(side="left", padx=(6, 8))
        ttk.Label(
            live_cap_row,
            text=t("settings.max_concurrent_live_hint"),
            style="Muted.TLabel",
            wraplength=440,
            justify="left",
        ).pack(side="left", fill="x", expand=True)

        plugin_row = ttk.Frame(dl_frame)

        plugin_row.pack(fill="x", padx=10, pady=(0, 6))

        ttk.Label(plugin_row, text="插件直播一條龍：").grid(row=0, column=0, sticky="w", pady=2)

        ttk.Combobox(

            plugin_row,

            textvariable=self.plugin_stream_mode_var,

            values=list(self.app.BRIDGE_STREAM_MODE_LABELS.values()),

            state="readonly",

            width=48,

        ).grid(row=0, column=1, sticky="ew", padx=(6, 0), pady=2)

        ttk.Label(plugin_row, text="插件影片下載畫質：").grid(row=1, column=0, sticky="w", pady=2)

        ttk.Combobox(

            plugin_row,

            textvariable=self.plugin_quality_var,

            values=list(self.app.GENERIC_QUALITY_MAP.keys()),

            state="readonly",

            width=48,

        ).grid(row=1, column=1, sticky="ew", padx=(6, 0), pady=2)

        plugin_row.columnconfigure(1, weight=1)



        # 區塊 2：自動分類優先級設定

        grp_frame = ttk.LabelFrame(content, text="2. 自動分類優先級設定（多分類資料夾同時命中時的判斷順序）")

        grp_frame.pack(fill="x", padx=12, pady=4)



        grp_top = ttk.Frame(grp_frame)

        grp_top.pack(fill="x", padx=10, pady=(6, 4))

        ttk.Checkbutton(

            grp_top,

            text="啟用自動分類",

            variable=self.auto_group_enabled_var,

        ).pack(side="left")

        ttk.Button(

            grp_top,

            text="🎨 管理分類資料夾與關鍵字...",

            command=self._open_group_manager,

        ).pack(side="right")

        ttk.Button(

            grp_top,

            text="🔄 依此優先級重算全部分類",

            command=self._reclassify_now,

        ).pack(side="right", padx=(0, 6))



        grp_row = ttk.Frame(grp_frame)

        grp_row.pack(fill="x", padx=10, pady=(0, 4))

        ttk.Label(grp_row, text="優先級策略：").pack(side="left")

        prio_cb = ttk.Combobox(

            grp_row,

            textvariable=self.auto_group_priority_lbl_var,

            values=list(AUTO_GROUP_PRIORITY_LABEL_TO_KEY.keys()),

            state="readonly",

        )

        prio_cb.pack(side="left", fill="x", expand=True, padx=(4, 0))

        prio_cb.bind("<<ComboboxSelected>>", self._on_priority_changed)



        self.auto_group_hint_lbl = ttk.Label(

            grp_frame,

            textvariable=self.auto_group_hint_var,

            foreground="#555",

            font=("Microsoft JhengHei UI", 8),

            wraplength=680,

            justify="left",

        )
        self.auto_group_hint_lbl.pack(anchor="w", fill="x", padx=10, pady=(0, 4))
        self.auto_group_hint_lbl.bind("<Button-1>", self._on_auto_group_hint_click)
        self._penguin_egg_widget = self.auto_group_hint_lbl

        def _sync_auto_group_hint_wrap(event: object = None) -> None:
            try:
                w = int(getattr(event, "width", 0) or grp_frame.winfo_width() or 0)
                if w > 40:
                    wrap_px = max(240, w - 24)
                    self.auto_group_hint_lbl.configure(wraplength=wrap_px)
                    if hasattr(self, "streamer_root_hint_lbl"):
                        self.streamer_root_hint_lbl.configure(wraplength=wrap_px)
                    if hasattr(self, "reclassify_status_lbl"):
                        self.reclassify_status_lbl.configure(wraplength=wrap_px)
            except Exception:
                pass

        self._sync_auto_group_hint_wrap = _sync_auto_group_hint_wrap
        grp_frame.bind("<Configure>", _sync_auto_group_hint_wrap, add="+")
        self.after(0, _sync_auto_group_hint_wrap)
        self.bind("<Destroy>", self._on_dialog_destroy_reset_egg, add="+")



        # 自動新增新主播子資料夾設定

        auto_new_row = ttk.Frame(grp_frame)

        auto_new_row.pack(fill="x", padx=10, pady=(2, 2))

        ttk.Checkbutton(

            auto_new_row,

            text="啟用自動新增新主播子資料夾（關閉則僅依個人設計的既有層級放入）",

            variable=self.auto_group_create_streamer_var,

        ).pack(side="left")



        root_row = ttk.Frame(grp_frame)

        root_row.pack(fill="x", padx=10, pady=(0, 2))

        ttk.Label(root_row, text="新主播自動放入母資料夾：").pack(side="left")

        _root_candidates = [format_vod_group_key(g) for g in self.app.vod_groups if g.get("name")]

        if "主播" not in _root_candidates:

            _root_candidates.insert(0, "主播")

        _root_disp = [localize_builtin_path("vod_group", k) for k in _root_candidates]

        self.streamer_root_cb = ttk.Combobox(

            root_row,

            textvariable=self.auto_group_streamer_root_var,

            values=_root_disp,

            width=44,

        )
        self.streamer_root_cb._vtp_i18n_skip = True

        self.streamer_root_cb.pack(side="left", padx=(4, 8))

        self.streamer_root_hint_lbl = ttk.Label(

            grp_frame,

            text="（例：選「主播」→ 遇見新主播自動建立「主播 / 新主播名」）",

            foreground="#555",

            font=("Microsoft JhengHei UI", 8),

            wraplength=680,

            justify="left",

        )
        self.streamer_root_hint_lbl.pack(anchor="w", fill="x", padx=10, pady=(0, 6))

        self.reclassify_status_var = tk.StringVar(value="")
        self.reclassify_status_lbl = ttk.Label(
            grp_frame,
            textvariable=self.reclassify_status_var,
            foreground="#15803d",
            font=("Microsoft JhengHei UI", 8),
            wraplength=680,
            justify="left",
        )
        # 預設空字串不 pack，避免在舉例下方佔出多餘空白行；僅於按下重算後動態顯示。



        # 區塊 3：AI 分析批次與逾時設定

        ai_cfg_frame = ttk.LabelFrame(content, text="3. AI 找精華批次與逾時設定（降低尖峰塞車時超時機率）")

        ai_cfg_frame.pack(fill="x", padx=12, pady=4)

        ai_row = ttk.Frame(ai_cfg_frame)

        ai_row.pack(fill="x", padx=10, pady=6)

        ttk.Label(ai_row, text="單批最大熱點數：").pack(side="left")

        ttk.Spinbox(ai_row, from_=1, to=30, textvariable=self.ai_chunk_size_var, width=5).pack(side="left", padx=(4, 14))

        ttk.Label(ai_row, text="單批逾時秒數：").pack(side="left")

        ttk.Spinbox(ai_row, from_=20, to=300, increment=10, textvariable=self.ai_timeout_sec_var, width=6).pack(side="left", padx=(4, 6))

        ttk.Label(ai_row, text="秒（建議：每批 5 個熱點、逾時 90 秒）", foreground="#555", font=("Microsoft JhengHei UI", 8), wraplength=180, justify="left").pack(side="left")



        asr_row = ttk.Frame(ai_cfg_frame)

        asr_row.pack(fill="x", padx=10, pady=(0, 6))

        ttk.Label(asr_row, text="分頁 1 局部轉錄引擎：").pack(side="left")

        self.tab1_asr_cb = ttk.Combobox(

            asr_row,

            textvariable=self.tab1_asr_engine_lbl_var,

            values=list(ENGINE_LABEL_TO_KEY.keys()),

            state="readonly",

            width=32,

        )

        self.tab1_asr_cb.pack(side="left", padx=(4, 6))

        self.tab1_asr_cb.bind("<<ComboboxSelected>>", self._on_tab1_asr_engine_selected)



        def _refresh_settings_asr_cb() -> None:

            if self.winfo_exists() and hasattr(self, "tab1_asr_cb"):

                vals = [tr_text(k) for k in ENGINE_LABEL_TO_KEY.keys()]

                self.tab1_asr_cb.configure(values=vals)

                if not _is_known_asr_engine_label(self.tab1_asr_engine_lbl_var.get()):

                    self.tab1_asr_engine_lbl_var.set(tr_text(ENGINE_KEY_TO_LABEL[ENGINE_AUTO]))



        ttk.Label(asr_row, text=t("settings.whisper_device")).pack(side="left", padx=(4, 2))
        self.whisper_device_cb = ttk.Combobox(
            asr_row, textvariable=self.whisper_device_lbl_var,
            values=[t("settings.whisper_device_auto"), t("settings.whisper_device_cuda"), t("settings.whisper_device_cpu")],
            state="readonly", width=13,
        )
        self.whisper_device_cb.pack(side="left", padx=(2, 4))
        self.cuda_runtime_status_var = tk.StringVar(value=t("cuda_runtime.status_checking"))
        ttk.Label(asr_row, textvariable=self.cuda_runtime_status_var).pack(side="left", padx=(4, 4))
        self.cuda_runtime_install_btn = ttk.Button(
            asr_row,
            text=t("cuda_runtime.install_button"),
            command=self.app._start_cuda_runtime_installation,
        )
        self.cuda_runtime_install_btn.pack(side="left", padx=(2, 4))
        self.app._cuda_install_buttons.append(self.cuda_runtime_install_btn)
        self._update_cuda_runtime_status(self.app._cuda_runtime_status, installing=self.app._cuda_install_in_progress)

        ttk.Button(

            asr_row,

            text="🧩 自訂模型",

            command=lambda: self.app.open_custom_asr_manager_dialog(

                parent=self,

                on_extra_refresh=_refresh_settings_asr_cb,

            ),

        ).pack(side="left", padx=(0, 6))

        ttk.Label(

            ai_cfg_frame,

            text="（可自行下載／匯入新語音模型）",

            foreground="#555",

            font=("Microsoft JhengHei UI", 8),

        ).pack(anchor="w", padx=10, pady=(0, 4))



        lyrics_row = ttk.Frame(ai_cfg_frame)

        lyrics_row.pack(fill="x", padx=10, pady=(0, 4))

        ttk.Checkbutton(

            lyrics_row,

            text=t("set.lyrics_fallback"),

            variable=self.song_lyrics_fallback_var,

        ).pack(side="left")



        sync_row = ttk.Frame(ai_cfg_frame)

        sync_row.pack(fill="x", padx=10, pady=(0, 6))

        ttk.Checkbutton(

            sync_row,

            text="開程式時背景自動同步最新 LLM 模型清單（預設關閉，勾選後才會在啟動時連網刷新）",

            variable=self.auto_sync_models_on_startup_var,

        ).pack(side="left")



        # 區塊 4：表格時間軸處理偏好設置

        pref_frame = ttk.LabelFrame(content, text="4. 表格批次「時間軸」偏好設置（有標時間點、格式錯誤或標準區間時的 AI 策略）")

        pref_frame.pack(fill="x", padx=12, pady=4)



        p_rows = [

            ("格式完全正確時：", self.exact_policy_lbl_var, list(SHEET_EXACT_POLICY_LABEL_TO_KEY.keys())),

            ("只標大概時間點時：", self.approx_policy_lbl_var, list(SHEET_APPROX_POLICY_LABEL_TO_KEY.keys())),

            ("格式錯誤／純文字時：", self.invalid_policy_lbl_var, list(SHEET_INVALID_POLICY_LABEL_TO_KEY.keys())),

        ]

        for r_i, (lbl_txt, var_obj, opts) in enumerate(p_rows):

            ttk.Label(pref_frame, text=lbl_txt).grid(row=r_i, column=0, sticky="e", padx=(10, 6), pady=4)

            ttk.Combobox(pref_frame, textvariable=var_obj, values=opts, state="readonly", width=38).grid(

                row=r_i, column=1, sticky="ew", padx=(0, 10), pady=4

            )

        pref_frame.columnconfigure(1, weight=1)

        # 區塊 5：剪輯試聽快捷鍵設定
        shortcut_frame = ttk.LabelFrame(content, text=t("settings.trim_shortcuts_section"))
        shortcut_frame.pack(fill="x", padx=12, pady=4)
        sc_row = ttk.Frame(shortcut_frame)
        sc_row.pack(fill="x", padx=10, pady=6)
        cur_preset = str(getattr(self.app, "trim_shortcut_preset", "") or "")
        self.trim_shortcut_status_var = tk.StringVar(
            value=t("settings.trim_shortcuts_current", preset=localize_builtin_name("shortcut_preset", cur_preset))
        )
        ttk.Label(sc_row, textvariable=self.trim_shortcut_status_var).pack(side="left")
        self.btn_trim_shortcuts = ttk.Button(
            sc_row,
            text=t("settings.trim_shortcuts_btn"),
            command=self._open_trim_shortcuts_dialog,
        )
        self.btn_trim_shortcuts.pack(side="right")

        # 填充底部動作列按鈕（btn_bar 已於頂部優先 pack(side="bottom") 固定）
        self.save_btn = ttk.Button(btn_bar, text="✓ 儲存設定", command=self._save_and_close, state="disabled")
        self.save_btn.pack(side="left")
        ttk.Button(btn_bar, text=t("env_check.open_btn"), command=self.app.open_env_check_dialog).pack(side="left", padx=(8, 0))
        ttk.Button(btn_bar, text=t("mcp_adv.open_btn"), command=self.app.open_advanced_mcp_dialog).pack(side="left", padx=(8, 0))
        self.cancel_btn = ttk.Button(btn_bar, text="取消", command=self._request_close)
        self.cancel_btn.pack(side="right")

    def _open_trim_shortcuts_dialog(self) -> Any:
        from trim_shortcuts import PRESET_CUSTOM, PRESET_DAVINCI, get_effective_keymap
        from ui_trim_tk import ShortcutConfigDialog

        preset = str(getattr(self.app, "trim_shortcut_preset", PRESET_DAVINCI) or PRESET_DAVINCI)
        custom_map = dict(getattr(self.app, "trim_custom_shortcuts", {}) or {})
        effective = get_effective_keymap(preset, custom_map)

        def _on_saved(new_map: Dict[str, str]) -> None:
            self.app.trim_custom_shortcuts = dict(new_map)
            self.app.trim_shortcut_preset = PRESET_CUSTOM
            if hasattr(self.app, "_save_config"):
                self.app._save_config()
            if hasattr(self, "trim_shortcut_status_var"):
                self.trim_shortcut_status_var.set(
                    t("settings.trim_shortcuts_current", preset=localize_builtin_name("shortcut_preset", PRESET_CUSTOM))
                )

        return ShortcutConfigDialog(self, effective, _on_saved)



    def _check_update_now(self) -> None:
        if hasattr(self.app, "check_for_updates_manual"):
            self.app.check_for_updates_manual(parent=self, button=getattr(self, "check_update_btn", None))

    def _on_settings_mousewheel(self, event: tk.Event) -> str:

        self._settings_canvas.yview_scroll(int(-event.delta / 120), "units")

        return "break"



    def _safe_var_raw(self, var: tk.Variable) -> Any:
        if isinstance(var, tk.BooleanVar):
            try:
                return bool(var.get())
            except Exception:
                return False
        if isinstance(var, tk.IntVar):
            try:
                return str(self.tk.globalgetvar(var._name)).strip()
            except Exception:
                try:
                    return str(var.get()).strip()
                except Exception:
                    return ""
        try:
            return str(var.get()).strip()
        except Exception:
            return ""

    def _tracked_setting_vars(self) -> Dict[str, tk.Variable]:
        return {
            "show_confirm": self.show_confirm_var,
            "background_run": self.background_run_var,
            "prefer_streamlink_twitch": self.prefer_streamlink_twitch_var,
            "youtube_sponsorblock": self.youtube_sponsorblock_var,
            "auto_check_updates": self.auto_check_updates_var,
            "max_concurrent_live_records": self.max_concurrent_live_records_var,
            "plugin_stream_mode": self.plugin_stream_mode_var,
            "plugin_quality": self.plugin_quality_var,
            "auto_group_enabled": self.auto_group_enabled_var,
            "auto_group_create_streamer": self.auto_group_create_streamer_var,
            "auto_group_streamer_root": self.auto_group_streamer_root_var,
            "auto_group_priority": self.auto_group_priority_lbl_var,
            "exact_policy": self.exact_policy_lbl_var,
            "approx_policy": self.approx_policy_lbl_var,
            "invalid_policy": self.invalid_policy_lbl_var,
            "ai_chunk_size": self.ai_chunk_size_var,
            "ai_timeout_sec": self.ai_timeout_sec_var,
            "song_lyrics_fallback": self.song_lyrics_fallback_var,
            "auto_sync_models_on_startup": self.auto_sync_models_on_startup_var,
            "tab1_asr_engine": self.tab1_asr_engine_lbl_var,
            "whisper_device": self.whisper_device_lbl_var,
        }

    def _capture_settings_snapshot(self) -> Dict[str, Any]:
        return {key: self._safe_var_raw(var) for key, var in self._tracked_setting_vars().items()}

    def _reset_initial_snapshot(self) -> None:
        self._initial_snapshot = self._capture_settings_snapshot()
        self._update_dirty_state()

    def _is_dirty(self) -> bool:
        if not self._initial_snapshot:
            return False
        return self._capture_settings_snapshot() != self._initial_snapshot

    def _update_dirty_state(self, *_args: object) -> None:
        if hasattr(self, "save_btn") and self.save_btn.winfo_exists():
            self.save_btn.configure(state="normal" if self._is_dirty() else "disabled")

    def _bind_dirty_traces(self) -> None:
        self._clear_dirty_traces()
        for var in self._tracked_setting_vars().values():
            tid = var.trace_add("write", self._update_dirty_state)
            self._dirty_trace_records.append((var, tid))

    def _clear_dirty_traces(self) -> None:
        for var, tid in self._dirty_trace_records:
            try:
                var.trace_remove("write", tid)
            except Exception:
                pass
        self._dirty_trace_records.clear()

    def _request_close(self, _event: object = None) -> None:
        if self._is_dirty():
            from ui_theme import ask_unsaved_changes_three_way

            ans = ask_unsaved_changes_three_way(self)
            if ans is None:
                return
            if ans is True:
                self._save_and_close()
                return
        self._on_close()

    def _on_background_run_changed(self) -> None:
        self._update_dirty_state()



    def _sync_background_run_setting(self, *_args: object) -> None:

        if self.winfo_exists():

            value = bool(self.app.background_run_var.get())

            if bool(self.background_run_var.get()) != value:

                self.background_run_var.set(value)



    def _on_tab1_asr_engine_selected(self, _event: object = None) -> None:

        eng_key = _resolve_asr_engine_key(self.tab1_asr_engine_lbl_var.get())

        if eng_key in COHERE_ENGINES and not self.app._is_cohere_variant_ready(eng_key):

            self.app._open_cohere_install_dialog(

                eng_key,

                parent=self,

                on_fallback_whisper=lambda: self.tab1_asr_engine_lbl_var.set(tr_text(ENGINE_KEY_TO_LABEL[ENGINE_AUTO])),

            )



    def _get_selected_auto_group_priority_key(self) -> str:
        raw_lbl = self.auto_group_priority_lbl_var.get()
        return AUTO_GROUP_PRIORITY_LABEL_TO_KEY.get(
            to_canonical_zh(raw_lbl),
            AUTO_GROUP_PRIORITY_LABEL_TO_KEY.get(raw_lbl, "uploader_first"),
        )

    def _reset_penguin_easter_egg(self, *, stop_audio: bool = False) -> None:
        self._penguin_egg_count = 0
        self._penguin_egg_last_sfx3_ts = None
        if stop_audio and self._penguin_egg_player is None:
            _stop_easter_egg_sfx_safe()

    def _on_dialog_destroy_reset_egg(self, event: object = None) -> None:
        if getattr(event, "widget", None) is self:
            self._reset_penguin_easter_egg(stop_audio=True)

    def _on_auto_group_hint_click(self, _event: object = None) -> None:
        if self._get_selected_auto_group_priority_key() != "uploader_first":
            self._reset_penguin_easter_egg(stop_audio=False)
            return
        self._penguin_egg_count += 1
        cnt = self._penguin_egg_count
        if cnt == 2:
            sfx_idx = 0
        elif cnt == 5:
            sfx_idx = 1
        elif cnt >= 10:
            now = float(self._penguin_egg_clock())
            last_ts = self._penguin_egg_last_sfx3_ts
            cooldown = float(getattr(self, "_penguin_egg_sfx3_cooldown_sec", 8.5))
            if last_ts is not None and (now - last_ts) < cooldown:
                return
            self._penguin_egg_last_sfx3_ts = now
            sfx_idx = 2
        else:
            return
        try:
            files = self._penguin_egg_sfx_files
            if sfx_idx >= len(files):
                return
            sfx_path = Path(files[sfx_idx])
            if not sfx_path.is_file():
                return
            if self._penguin_egg_player is not None:
                self._penguin_egg_player(sfx_path)
            else:
                _play_easter_egg_sfx_safe(sfx_path)
        except Exception:
            pass

    def _on_priority_changed(self, _event: object = None) -> None:

        self._reset_penguin_easter_egg(stop_audio=False)
        key = self._get_selected_auto_group_priority_key()
        self.auto_group_hint_var.set(
            tr_text(AUTO_GROUP_PRIORITY_HINTS.get(key, AUTO_GROUP_PRIORITY_HINTS["uploader_first"]))
            .replace("\r", " ")
            .replace("\n", " ")
        )



    def _open_group_manager(self) -> None:

        # 先同步策略讓管理視窗重算時套用最新優先級與自動新增設定

        self.app.auto_group_enabled_var.set(bool(self.auto_group_enabled_var.get()))

        self.app.auto_group_create_streamer_var.set(bool(self.auto_group_create_streamer_var.get()))

        self.app.auto_group_streamer_root_var.set(
            canonicalize_builtin_path("vod_group", self.auto_group_streamer_root_var.get().strip()) or "主播"
        )

        self.app.auto_group_priority_var.set(

            AUTO_GROUP_PRIORITY_LABEL_TO_KEY.get(self.auto_group_priority_lbl_var.get(), "uploader_first")

        )

        VodGroupManagerDialog(self, self.app)



    def _reclassify_now(self) -> None:

        if not self.auto_group_enabled_var.get():

            messagebox.showinfo(tr_log("提示"), tr_log("請先勾選「啟用自動分類」，再執行重新分類。"), parent=self)

            return

        total, matched = self.app.reclassify_all_vod_groups(
            auto_group_enabled_override=True,
            create_streamer_override=bool(self.auto_group_create_streamer_var.get()),
            streamer_root_override=canonicalize_builtin_path("vod_group", self.auto_group_streamer_root_var.get().strip()) or "主播",
            priority_override=self._get_selected_auto_group_priority_key(),
        )
        msg = tr_log(f"✓ 已重新分類完成：共掃描 {total} 場本機直播，成功歸類 {matched} 場。")
        if hasattr(self, "reclassify_status_var"):
            self.reclassify_status_var.set(msg)
        if hasattr(self, "reclassify_status_lbl"):
            if msg.strip():
                if not self.reclassify_status_lbl.winfo_manager():
                    self.reclassify_status_lbl.pack(anchor="w", fill="x", padx=10, pady=(0, 6))
                if hasattr(self, "_sync_auto_group_hint_wrap"):
                    self.after(0, self._sync_auto_group_hint_wrap)
            elif self.reclassify_status_lbl.winfo_manager():
                self.reclassify_status_lbl.pack_forget()
        self.app.log(tr_log(f"[自動分類] {msg}"))



    def _save_and_close(self) -> None:

        from i18n import to_canonical_zh



        self.app.skip_download_confirm_var.set(not bool(self.show_confirm_var.get()))

        self.app.background_run_var.set(bool(self.background_run_var.get()))

        if hasattr(self.app, "prefer_streamlink_twitch_var"):
            self.app.prefer_streamlink_twitch_var.set(bool(self.prefer_streamlink_twitch_var.get()))

        if hasattr(self.app, "youtube_sponsorblock_var"):
            self.app.youtube_sponsorblock_var.set(bool(self.youtube_sponsorblock_var.get()))

        if hasattr(self.app, "auto_check_updates_var"):
            self.app.auto_check_updates_var.set(bool(self.auto_check_updates_var.get()))

        try:
            raw_cap = int(str(self._safe_var_raw(self.max_concurrent_live_records_var) or "3"))
        except (TypeError, ValueError):
            raw_cap = 3
        clamped_cap = max(1, min(10, raw_cap))
        self.max_concurrent_live_records_var.set(clamped_cap)
        if hasattr(self.app, "_set_max_concurrent_live_records"):
            self.app._set_max_concurrent_live_records(clamped_cap)
        else:
            self.app.MAX_CONCURRENT_LIVE_RECORDS = clamped_cap

        mode_lookup = {label: key for key, label in self.app.BRIDGE_STREAM_MODE_LABELS.items()}

        self.app.bridge_stream_mode_var.set(

            mode_lookup.get(to_canonical_zh(self.plugin_stream_mode_var.get()), "full_analyze")

        )

        quality = to_canonical_zh(self.plugin_quality_var.get().strip())

        if quality in self.app.GENERIC_QUALITY_MAP:

            self.app.bridge_video_quality_var.set(quality)

        self.app.auto_group_enabled_var.set(bool(self.auto_group_enabled_var.get()))

        self.app.auto_group_create_streamer_var.set(bool(self.auto_group_create_streamer_var.get()))

        self.app.auto_group_streamer_root_var.set(

            canonicalize_builtin_path("vod_group", to_canonical_zh(self.auto_group_streamer_root_var.get().strip())) or "主播"

        )

        self.app.auto_group_priority_var.set(

            AUTO_GROUP_PRIORITY_LABEL_TO_KEY.get(

                to_canonical_zh(self.auto_group_priority_lbl_var.get()), "uploader_first"

            )

        )

        self.app.sheet_exact_policy_var.set(

            SHEET_EXACT_POLICY_LABEL_TO_KEY.get(

                to_canonical_zh(self.exact_policy_lbl_var.get()), "only_specified"

            )

        )

        self.app.sheet_approx_policy_var.set(

            SHEET_APPROX_POLICY_LABEL_TO_KEY.get(

                to_canonical_zh(self.approx_policy_lbl_var.get()), "ai_around_only"

            )

        )

        self.app.sheet_invalid_policy_var.set(

            SHEET_INVALID_POLICY_LABEL_TO_KEY.get(

                to_canonical_zh(self.invalid_policy_lbl_var.get()), "ai_full"

            )

        )

        try:

            self.app.ai_chunk_size_var.set(max(1, min(30, int(self.ai_chunk_size_var.get()))))

        except Exception:

            self.app.ai_chunk_size_var.set(5)

        try:

            self.app.ai_timeout_sec_var.set(max(20, min(300, int(self.ai_timeout_sec_var.get()))))

        except Exception:

            self.app.ai_timeout_sec_var.set(90)

        self.app.song_lyrics_fallback_var.set(bool(self.song_lyrics_fallback_var.get()))

        self.app.auto_sync_models_on_startup_var.set(bool(self.auto_sync_models_on_startup_var.get()))

        self.app.tab1_asr_engine_lbl_var.set(

            to_canonical_zh(self.tab1_asr_engine_lbl_var.get()) or ENGINE_KEY_TO_LABEL[ENGINE_AUTO]

        )

        device_by_label = {
            t("settings.whisper_device_auto"): "auto",
            t("settings.whisper_device_cuda"): "cuda",
            t("settings.whisper_device_cpu"): "cpu",
        }
        self.app.whisper_device_var.set(device_by_label.get(self.whisper_device_lbl_var.get(), "auto"))

        self.app._save_config()

        cur_grp = self.app.vod_group_map.get(self.app._current_vod_folder, "") if self.app._current_vod_folder else ""

        self.app._update_auto_group_badge(cur_grp)

        if self.app._library_window and self.app._library_window.winfo_exists():

            self.app._library_window._auto_classify_unassigned()

            self.app._library_window._apply_filter()

        self.app.log(

            tr_log(f"[系統設定] 已儲存（下載確認：{'顯示' if self.show_confirm_var.get() else '跳過'}｜"

            f"自動分類：{'開' if self.auto_group_enabled_var.get() else '關'} / {self.auto_group_priority_lbl_var.get()}｜"

            f"正確區間：{self.exact_policy_lbl_var.get()}｜大概時間點：{self.approx_policy_lbl_var.get()}｜"

            f"格式錯誤：{self.invalid_policy_lbl_var.get()}）")

        )

        self._on_close()



    def _on_close(self) -> None:
        self._reset_penguin_easter_egg(stop_audio=True)
        self._clear_dirty_traces()
        if self._background_run_trace_id:

            try:

                self.app.background_run_var.trace_remove("write", self._background_run_trace_id)

            except Exception:

                pass

            self._background_run_trace_id = ""

        self.app._settings_window = None

        self.destroy()


MCP_TARGET_CLAUDE = "claude_desktop"
MCP_TARGET_ANTIGRAVITY = "antigravity"
MCP_TARGET_CODEX = "chatgpt_codex"

_MCP_TARGET_LABEL_TO_ID: Dict[str, str] = {
    "Claude Desktop": MCP_TARGET_CLAUDE,
    "Google Antigravity (App / IDE / CLI)": MCP_TARGET_ANTIGRAVITY,
    "ChatGPT Desktop / Codex": MCP_TARGET_CODEX,
}
_MCP_TARGET_ID_TO_LABEL: Dict[str, str] = {v: k for k, v in _MCP_TARGET_LABEL_TO_ID.items()}
_MCP_ALL_TARGETS: Tuple[str, ...] = (MCP_TARGET_CLAUDE, MCP_TARGET_ANTIGRAVITY, MCP_TARGET_CODEX)


def _resolve_mcp_python_exe(
    python_exe: Optional[Path] = None,
    project_root: Optional[Path] = None,
) -> Path:
    """
    解析供外部 MCP 用戶端啟動 stdio 伺服器用的 Python 執行檔路徑：
    - 若為 pythonw.exe（無 console stdin/stdout，會導致 MCP 握手立刻中斷），自動改為同目錄 python.exe。
    - 未明確指定時優先採用專案 .venv\\Scripts\\python.exe（或 POSIX .venv/bin/python）。
    """
    root = Path(project_root) if project_root is not None else Path(__file__).resolve().parent
    if python_exe is not None:
        p = Path(python_exe)
        if p.name.lower() == "pythonw.exe":
            return p.with_name("python.exe")
        return p

    venv_py = (
        root / ".venv" / "Scripts" / "python.exe"
        if os.name == "nt"
        else root / ".venv" / "bin" / "python"
    )
    if venv_py.is_file():
        return venv_py

    cur = Path(sys.executable)
    if cur.name.lower() == "pythonw.exe":
        return cur.with_name("python.exe")
    return cur


def build_vtpulse_mcp_server_entry(
    *,
    python_exe: Optional[Path] = None,
    server_script: Optional[Path] = None,
    project_root: Optional[Path] = None,
    allow_stop: bool = False,
    allow_pipeline: bool = False,
) -> Dict[str, Any]:
    """組出 mcpServers.vtpulse 物件（保證使用 python.exe、含 cwd，絕不含任何 Token 或 API Key）。"""
    root = Path(project_root) if project_root is not None else Path(__file__).resolve().parent
    py_path = _resolve_mcp_python_exe(python_exe=python_exe, project_root=root)
    srv_path = Path(server_script) if server_script is not None else (root / "vtpulse_mcp_server.py")
    args: List[str] = [str(srv_path)]
    if allow_stop:
        args.append("--allow-stop")
    if allow_pipeline:
        args.append("--allow-pipeline")
    return {
        "command": str(py_path),
        "args": args,
        "cwd": str(root),
    }


def build_claude_desktop_mcp_config(
    *,
    python_exe: Optional[Path] = None,
    server_script: Optional[Path] = None,
    project_root: Optional[Path] = None,
    allow_stop: bool = False,
    allow_pipeline: bool = False,
) -> str:
    """動態組出合法的 MCP 客戶端設定 JSON 片段（保證使用 python.exe、含 cwd、絕不含任何 Token 或 API Key）。"""
    entry = build_vtpulse_mcp_server_entry(
        python_exe=python_exe,
        server_script=server_script,
        project_root=project_root,
        allow_stop=allow_stop,
        allow_pipeline=allow_pipeline,
    )
    payload = {
        "mcpServers": {
            "vtpulse": entry,
        }
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _resolve_windows_claude_desktop_config_path(
    *,
    localappdata: Optional[Path] = None,
    appdata: Optional[Path] = None,
) -> Path:
    """
    依優先順序自動定位 Windows 上實際生效的 Claude Desktop 設定檔路徑：
    1. 2026 新版 MSIX：%LOCALAPPDATA%\\Claude-Data\\claude_*\\claude_desktop_config.json
       （優先含 claude_desktop_config.json 或 Claude Extensions 之子資料夾；次之為 Claude-Data 根目錄）
    2. 舊版 MSIX：%LOCALAPPDATA%\\Packages\\Claude_*\\LocalCache\\Roaming\\Claude\\claude_desktop_config.json
       （若目錄內含 .user-data-left.* 遷移標記檔則自動略過）
    3. 標準安裝版：%APPDATA%\\Claude\\claude_desktop_config.json
    """
    local_base = (
        Path(localappdata)
        if localappdata is not None
        else Path(os.environ.get("LOCALAPPDATA", "").strip() or (Path.home() / "AppData" / "Local"))
    )
    roaming_base = (
        Path(appdata)
        if appdata is not None
        else Path(os.environ.get("APPDATA", "").strip() or (Path.home() / "AppData" / "Roaming"))
    )

    # 1. 第一優先：2026 新版 MSIX Claude-Data 目錄
    claude_data = local_base / "Claude-Data"
    if claude_data.is_dir():
        try:
            sub_dirs = sorted(
                (p for p in claude_data.iterdir() if p.is_dir() and p.name.lower().startswith("claude_")),
                key=lambda p: p.name.lower(),
            )
        except OSError:
            sub_dirs = []
        if sub_dirs:
            preferred = [
                d for d in sub_dirs
                if (d / "claude_desktop_config.json").is_file() or (d / "Claude Extensions").is_dir()
            ]
            chosen_dir = preferred[0] if preferred else sub_dirs[0]
            return chosen_dir / "claude_desktop_config.json"
        direct_cfg = claude_data / "claude_desktop_config.json"
        if direct_cfg.is_file():
            return direct_cfg

    # 2. 第二優先：舊版 MSIX Packages 目錄（排除含 .user-data-left.* 遷移標記）
    packages_dir = local_base / "Packages"
    if packages_dir.is_dir():
        try:
            pkg_dirs = sorted(
                (p for p in packages_dir.iterdir() if p.is_dir() and p.name.lower().startswith("claude_")),
                key=lambda p: p.name.lower(),
            )
        except OSError:
            pkg_dirs = []
        for pkg in pkg_dirs:
            cand_dir = pkg / "LocalCache" / "Roaming" / "Claude"
            if not cand_dir.is_dir():
                continue
            try:
                has_left_marker = any(
                    f.name.lower().startswith(".user-data-left.")
                    for f in cand_dir.iterdir()
                )
            except OSError:
                has_left_marker = False
            if not has_left_marker:
                return cand_dir / "claude_desktop_config.json"

    # 3. 第三優先：標準安裝版預設路徑
    return roaming_base / "Claude" / "claude_desktop_config.json"


def build_codex_mcp_toml_block(
    *,
    python_exe: Optional[Path] = None,
    server_script: Optional[Path] = None,
    project_root: Optional[Path] = None,
    allow_stop: bool = False,
    allow_pipeline: bool = False,
) -> str:
    """純標準庫產生 ChatGPT Desktop / Codex 用的 [mcp_servers.vtpulse] TOML 區塊（絕不含 Token 或 pythonw.exe）。"""
    entry = build_vtpulse_mcp_server_entry(
        python_exe=python_exe,
        server_script=server_script,
        project_root=project_root,
        allow_stop=allow_stop,
        allow_pipeline=allow_pipeline,
    )
    cmd_lit = json.dumps(entry["command"], ensure_ascii=False)
    args_lit = "[" + ", ".join(json.dumps(a, ensure_ascii=False) for a in entry["args"]) + "]"
    cwd_lit = json.dumps(entry["cwd"], ensure_ascii=False)
    return "\n".join([
        "[mcp_servers.vtpulse]",
        f"command = {cmd_lit}",
        f"args = {args_lit}",
        f"cwd = {cwd_lit}",
    ])


_MCP_CONFIG_MAX_BYTES = 2 * 1024 * 1024  # 外部 AI MCP 設定檔讀取上限（2 MB）
_TOML_HEADER_RE = re.compile(r"^\s*(\[{1,2})\s*(.+?)\s*(\]{1,2})\s*(?:#.*)?$")
_TOML_BARE_KEY_SEG_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _validate_mcp_path_no_reparse(path: Path) -> None:
    """檢查目標 MCP 設定檔（或其 .vtpulse.bak）與所有現存父目錄鏈是否含符號連結／NTFS 重解析點。"""
    p = Path(path)
    if is_symlink_or_reparse_point(p):
        raise OSError("Refusing to access symlink or reparse point MCP config path")
    cur = p.parent
    visited: set[str] = set()
    while True:
        key = os.path.normcase(str(cur))
        if key in visited:
            break
        visited.add(key)
        if is_symlink_or_reparse_point(cur):
            raise OSError("Refusing to traverse symlink or reparse point parent directory")
        nxt = cur.parent
        if nxt == cur:
            break
        cur = nxt


def _read_mcp_config_bytes(path: Path, max_bytes: int = _MCP_CONFIG_MAX_BYTES) -> bytes:
    """安全讀取外部 AI MCP 設定檔（拒符號連結／重解析點、非一般檔與超過 2 MB 檔案）。"""
    _validate_mcp_path_no_reparse(path)
    st = os.lstat(str(path))
    if not stat.S_ISREG(st.st_mode):
        raise OSError("Target MCP config path is not a regular file")
    if st.st_size > max_bytes:
        raise ValueError(f"MCP config file exceeds size limit ({max_bytes} bytes)")
    with open(path, "rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"MCP config file exceeds size limit ({max_bytes} bytes)")
    return raw


def _parse_toml_dotted_key(raw_key: str) -> Optional[Tuple[str, ...]]:
    """解析 TOML 點分鍵（支援裸鍵與單／雙引號鍵），非法語法回傳 None。"""
    s = raw_key.strip()
    if not s:
        return None
    parts: List[str] = []
    i = 0
    n = len(s)
    while i < n:
        while i < n and s[i] in " \t":
            i += 1
        if i >= n:
            return None
        ch = s[i]
        if ch == '"':
            i += 1
            buf: List[str] = []
            closed = False
            while i < n:
                c = s[i]
                if c == "\\":
                    if i + 1 >= n:
                        return None
                    buf.append(s[i + 1])
                    i += 2
                    continue
                if c == '"':
                    closed = True
                    i += 1
                    break
                buf.append(c)
                i += 1
            if not closed:
                return None
            parts.append("".join(buf))
        elif ch == "'":
            i += 1
            start_i = i
            end_i = s.find("'", start_i)
            if end_i < 0:
                return None
            parts.append(s[start_i:end_i])
            i = end_i + 1
        else:
            start_i = i
            while i < n and s[i] not in ". \t":
                i += 1
            seg = s[start_i:i]
            if not seg or not _TOML_BARE_KEY_SEG_RE.match(seg):
                return None
            parts.append(seg)
        while i < n and s[i] in " \t":
            i += 1
        if i < n:
            if s[i] != ".":
                return None
            i += 1
            if i >= n:
                return None
    return tuple(parts) if parts else None


def _scan_toml_line_state(
    line: str,
    ml_quote: Optional[str],
    array_depth: int,
) -> Tuple[Optional[str], int, int, Optional[int], str, bool]:
    """掃描單行 TOML，追蹤多行字串與引號／括號閉合。

    回傳 `(next_ml_quote, next_array_depth, brace_delta, eq_pos, code_part, syntax_ok)`：
    - `code_part` 為該行去除註解後之可見程式碼（多行字串內部內容以空白替代）。
    - `eq_pos` 為該行頂層（非字串／非括號內）第一個 `=` 索引。
    - `syntax_ok` 若偵測到未閉合單行引號或負括號深度則為 False。
    """
    n = len(line)
    i = 0
    in_single = False
    in_double = False
    brace_depth = 0
    eq_pos: Optional[int] = None
    code_chars: List[str] = []

    while i < n:
        if ml_quote is not None:
            if ml_quote == '"""':
                if line[i] == "\\":
                    i += 2
                    continue
                if line.startswith('"""', i):
                    ml_quote = None
                    i += 3
                    code_chars.append(" ")
                    continue
                i += 1
                continue
            else:
                if line.startswith("'''", i):
                    ml_quote = None
                    i += 3
                    code_chars.append(" ")
                    continue
                i += 1
                continue

        ch = line[i]
        if in_double:
            code_chars.append(ch)
            if ch == "\\":
                if i + 1 < n:
                    code_chars.append(line[i + 1])
                    i += 2
                    continue
                return None, array_depth, brace_depth, eq_pos, "".join(code_chars), False
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_single:
            code_chars.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue

        if ch == "#":
            break
        if line.startswith('"""', i):
            ml_quote = '"""'
            code_chars.append('""')
            i += 3
            continue
        if line.startswith("'''", i):
            ml_quote = "'''"
            code_chars.append("''")
            i += 3
            continue
        if ch == '"':
            in_double = True
            code_chars.append(ch)
            i += 1
            continue
        if ch == "'":
            in_single = True
            code_chars.append(ch)
            i += 1
            continue
        if ch == "[":
            array_depth += 1
            code_chars.append(ch)
            i += 1
            continue
        if ch == "]":
            array_depth -= 1
            if array_depth < 0:
                return ml_quote, array_depth, brace_depth, eq_pos, "".join(code_chars), False
            code_chars.append(ch)
            i += 1
            continue
        if ch == "{":
            brace_depth += 1
            code_chars.append(ch)
            i += 1
            continue
        if ch == "}":
            brace_depth -= 1
            if brace_depth < 0:
                return ml_quote, array_depth, brace_depth, eq_pos, "".join(code_chars), False
            code_chars.append(ch)
            i += 1
            continue
        if ch == "=" and array_depth == 0 and brace_depth == 0 and eq_pos is None:
            eq_pos = i
        code_chars.append(ch)
        i += 1

    if in_single or in_double or brace_depth != 0:
        return ml_quote, array_depth, brace_depth, eq_pos, "".join(code_chars), False
    return ml_quote, array_depth, brace_depth, eq_pos, "".join(code_chars), True


def _validate_codex_toml_structure(text: str) -> Tuple[bool, str]:
    """純標準庫（Python 3.9+）TOML 結構預檢與內聯表衝突偵測；Python 3.11+ 優先加驗 tomllib.loads。"""
    if "\x00" in text:
        return False, "nul byte in toml"
    try:
        import tomllib as _tomllib  # type: ignore[import-not-found]
    except ImportError:
        _tomllib = None
    if _tomllib is not None:
        try:
            _tomllib.loads(text)
        except Exception as exc:
            return False, f"tomllib decode error: {exc}"

    lines = text.splitlines()
    ml_quote: Optional[str] = None
    array_depth = 0
    current_section: Tuple[str, ...] = ()

    for line in lines:
        started_in_ml = ml_quote is not None
        started_in_array = array_depth > 0
        if not started_in_ml and not started_in_array:
            stripped = line.lstrip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.startswith("["):
                m = _TOML_HEADER_RE.match(line)
                if not m or len(m.group(1)) != len(m.group(3)):
                    return False, "invalid toml section header"
                is_array_table = len(m.group(1)) == 2
                header_parts = _parse_toml_dotted_key(m.group(2))
                if header_parts is None:
                    return False, "invalid toml section key"
                low_parts = tuple(seg.lower() for seg in header_parts)
                if is_array_table and (
                    low_parts == ("mcp_servers",)
                    or low_parts[:2] == ("mcp_servers", "vtpulse")
                ):
                    return False, "conflicting array table for mcp_servers.vtpulse"
                current_section = low_parts
                continue

        ml_quote, array_depth, _brace_d, eq_pos, code_part, ok_line = _scan_toml_line_state(
            line, ml_quote, array_depth
        )
        if not ok_line:
            return False, "unclosed quote or bracket in toml"
        if started_in_ml or started_in_array:
            continue
        code_stripped = code_part.strip()
        if not code_stripped:
            continue
        if eq_pos is None:
            return False, "invalid non-assignment toml line"
        lhs_raw = line[:eq_pos]
        rhs_code = code_part[eq_pos + 1 :].strip() if eq_pos < len(code_part) else ""
        key_parts = _parse_toml_dotted_key(lhs_raw)
        if key_parts is None or not rhs_code:
            return False, "invalid key-value assignment in toml"
        low_key = tuple(seg.lower() for seg in key_parts)
        # 偵測內聯表／頂層點分鍵衝突（Fail-Closed 拒絕覆蓋）
        if current_section == ():
            if low_key == ("mcp_servers",) or low_key[:2] == ("mcp_servers", "vtpulse"):
                return False, "conflicting inline or dotted mcp_servers definition"
        elif current_section == ("mcp_servers",):
            if low_key == ("vtpulse",) or (len(low_key) >= 1 and low_key[0] == "vtpulse"):
                return False, "conflicting inline vtpulse entry under [mcp_servers]"

    if ml_quote is not None or array_depth != 0:
        return False, "unclosed multiline string or array in toml"
    return True, ""


def _find_toml_section_spans(lines: List[str], section_name: str = "mcp_servers.vtpulse") -> List[Tuple[int, int]]:
    """找出 TOML 中指定單層區段（含其子表 section_name.*）的起訖行索引 [(start, end), ...]，略過多行字串內部行並以 [[...]] 切斷邊界。"""
    target_low = section_name.strip().lower()
    target_parts = tuple(seg.strip().lower() for seg in target_low.split(".") if seg.strip())
    headers: List[Tuple[int, Tuple[str, ...], bool]] = []
    ml_quote: Optional[str] = None
    array_depth = 0
    for idx, line in enumerate(lines):
        if ml_quote is None and array_depth == 0:
            m = _TOML_HEADER_RE.match(line)
            if m and len(m.group(1)) == len(m.group(3)):
                parsed = _parse_toml_dotted_key(m.group(2))
                if parsed is not None:
                    is_array_table = len(m.group(1)) == 2
                    headers.append((idx, tuple(seg.lower() for seg in parsed), is_array_table))
                    continue
        ml_quote, array_depth, _bd, _eq, _cp, _ok = _scan_toml_line_state(line, ml_quote, array_depth)
    spans: List[Tuple[int, int]] = []
    for pos, (start_idx, parts, is_array_table) in enumerate(headers):
        if (not is_array_table) and len(parts) >= len(target_parts) and parts[: len(target_parts)] == target_parts:
            end_idx = headers[pos + 1][0] if (pos + 1 < len(headers)) else len(lines)
            spans.append((start_idx, end_idx))
    return spans


def _atomic_write_bytes_file(path: Path, data: bytes) -> None:
    """以符號連結／重解析點檢核＋同目錄唯一暫存檔＋flush/fsync＋Windows 鎖檔短重試＋os.replace() 原子寫入位元組檔。"""
    p = Path(path)
    _validate_mcp_path_no_reparse(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    _validate_mcp_path_no_reparse(p)
    tmp_path = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.{os.urandom(4).hex()}.tmp")
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        _validate_mcp_path_no_reparse(p)
        max_attempts = 4
        for attempt in range(max_attempts):
            try:
                os.replace(str(tmp_path), str(p))
                break
            except (PermissionError, OSError):
                if attempt >= max_attempts - 1:
                    raise
                time.sleep(0.05)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_text_file(path: Path, text: str) -> None:
    """以同目錄暫存檔＋flush/fsync＋os.replace() 原子寫入 UTF-8 文字檔（含重解析點防護）。"""
    _atomic_write_bytes_file(path, text.encode("utf-8"))


def get_mcp_client_config_path(
    target_id: str,
    *,
    localappdata: Optional[Path] = None,
    appdata: Optional[Path] = None,
    home: Optional[Path] = None,
    codex_home: Optional[Path] = None,
) -> Path:
    """回傳指定外部 AI 用戶端的預設 MCP 設定檔絕對路徑。"""
    home_dir = Path(home) if home is not None else Path.home()
    if target_id == MCP_TARGET_ANTIGRAVITY:
        new_cfg = home_dir / ".gemini" / "config" / "mcp_config.json"
        old_cfg = home_dir / ".gemini" / "antigravity" / "mcp_config.json"
        if new_cfg.is_file():
            return new_cfg
        if old_cfg.is_file() or (not new_cfg.parent.is_dir() and old_cfg.parent.is_dir()):
            return old_cfg
        return new_cfg
    if target_id == MCP_TARGET_CODEX:
        if codex_home is not None:
            codex_dir = Path(codex_home)
        else:
            env_codex = os.environ.get("CODEX_HOME", "").strip()
            codex_dir = Path(env_codex) if env_codex else (home_dir / ".codex")
        return codex_dir / "config.toml"
    # 預設為 Claude Desktop
    if os.name == "nt":
        return _resolve_windows_claude_desktop_config_path(
            localappdata=localappdata,
            appdata=appdata,
        )
    if sys.platform == "darwin":
        return home_dir / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    return home_dir / ".config" / "Claude" / "claude_desktop_config.json"


def _inspect_codex_toml_registration(path: Path, info: Dict[str, Any]) -> Dict[str, Any]:
    """純標準庫唯讀檢查 Codex config.toml 是否已登錄 [mcp_servers.vtpulse]（含重解析點、大小上限與 TOML 結構預檢）。"""
    try:
        _validate_mcp_path_no_reparse(path)
    except OSError:
        info["invalid_json"] = True
        return info
    if not path.is_file():
        return info
    try:
        raw_bytes = _read_mcp_config_bytes(path)
        if b"\x00" in raw_bytes:
            info["invalid_json"] = True
            return info
        text = raw_bytes.decode("utf-8-sig")
    except Exception:
        info["invalid_json"] = True
        return info
    ok_toml, _toml_err = _validate_codex_toml_structure(text)
    if not ok_toml:
        info["invalid_json"] = True
        return info
    lines = text.splitlines()
    spans = _find_toml_section_spans(lines, "mcp_servers.vtpulse")
    if not spans:
        return info
    info["registered"] = True
    sec_lines = lines[spans[0][0] + 1 : spans[0][1]]
    sec_blob = "\n".join(sec_lines)
    has_pythonw = bool(re.search(r"(?i)pythonw\.exe", sec_blob))
    has_cwd = bool(re.search(r"(?m)^\s*cwd\s*=", sec_blob))
    info["allow_stop"] = "--allow-stop" in sec_blob
    info["allow_pipeline"] = "--allow-pipeline" in sec_blob
    info["needs_update"] = has_pythonw or (not has_cwd)
    return info


def inspect_mcp_client_registration(
    target_id: str,
    *,
    config_path: Optional[Path] = None,
    localappdata: Optional[Path] = None,
    appdata: Optional[Path] = None,
    home: Optional[Path] = None,
    codex_home: Optional[Path] = None,
) -> Dict[str, Any]:
    """唯讀檢查目標 AI 用戶端是否已安裝、是否已登錄 vtpulse（並偵測舊版 pythonw.exe／缺 cwd）。"""
    path = (
        Path(config_path)
        if config_path is not None
        else get_mcp_client_config_path(
            target_id,
            localappdata=localappdata,
            appdata=appdata,
            home=home,
            codex_home=codex_home,
        )
    )
    installed = path.parent.is_dir() or path.is_file()
    if target_id == MCP_TARGET_ANTIGRAVITY and config_path is None:
        home_dir = Path(home) if home is not None else Path.home()
        installed = (
            (home_dir / ".gemini" / "config").is_dir()
            or (home_dir / ".gemini" / "antigravity").is_dir()
            or path.is_file()
        )
    info: Dict[str, Any] = {
        "target_id": target_id,
        "label": _MCP_TARGET_ID_TO_LABEL.get(target_id, target_id),
        "path": str(path),
        "dir_exists": path.parent.is_dir(),
        "installed": installed,
        "file_exists": path.is_file(),
        "registered": False,
        "needs_update": False,
        "invalid_json": False,
        "allow_stop": False,
        "allow_pipeline": False,
    }
    if target_id == MCP_TARGET_CODEX:
        return _inspect_codex_toml_registration(path, info)
    try:
        _validate_mcp_path_no_reparse(path)
    except OSError:
        info["invalid_json"] = True
        return info
    if not path.is_file():
        return info
    try:
        raw_bytes = _read_mcp_config_bytes(path)
        raw = json.loads(raw_bytes.decode("utf-8-sig"))
    except Exception:
        info["invalid_json"] = True
        return info
    if not isinstance(raw, dict):
        info["invalid_json"] = True
        return info
    servers = raw.get("mcpServers")
    if isinstance(servers, dict) and isinstance(servers.get("vtpulse"), dict):
        entry = servers["vtpulse"]
        info["registered"] = True
        cmd_str = str(entry.get("command") or "").strip()
        cwd_str = str(entry.get("cwd") or "").strip()
        args_val = entry.get("args")
        info["allow_stop"] = isinstance(args_val, list) and ("--allow-stop" in args_val)
        info["allow_pipeline"] = isinstance(args_val, list) and ("--allow-pipeline" in args_val)
        info["needs_update"] = cmd_str.lower().endswith("pythonw.exe") or (not cwd_str)
    return info


def _atomic_write_json_file(path: Path, data: Dict[str, Any]) -> None:
    """以同目錄暫存檔＋os.replace() 原子寫入 UTF-8 JSON 設定檔。"""
    _atomic_write_text_file(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _install_vtpulse_mcp_to_codex_toml(
    path: Path,
    *,
    allow_stop: bool = False,
    allow_pipeline: bool = False,
    python_exe: Optional[Path] = None,
    server_script: Optional[Path] = None,
    project_root: Optional[Path] = None,
) -> Tuple[bool, str]:
    """純標準庫安全寫入或更新 Codex config.toml 的 [mcp_servers.vtpulse] 區塊（保留其他設定與註解）。"""
    try:
        _validate_mcp_path_no_reparse(path)
    except OSError as exc:
        return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))

    new_block = build_codex_mcp_toml_block(
        python_exe=python_exe,
        server_script=server_script,
        project_root=project_root,
        allow_stop=allow_stop,
        allow_pipeline=allow_pipeline,
    )
    orig_text = ""
    orig_bytes: Optional[bytes] = None
    if path.exists() or path.is_file():
        try:
            orig_bytes = _read_mcp_config_bytes(path)
            if b"\x00" in orig_bytes:
                return False, t("mcp_adv.install_corrupt_toml", path=str(path))
            orig_text = orig_bytes.decode("utf-8-sig")
        except OSError as exc:
            return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))
        except Exception:
            return False, t("mcp_adv.install_corrupt_toml", path=str(path))
        ok_toml, _toml_err = _validate_codex_toml_structure(orig_text)
        if not ok_toml:
            return False, t("mcp_adv.install_corrupt_toml", path=str(path))
        try:
            bak_path = path.with_name(path.name + ".vtpulse.bak")
            _atomic_write_bytes_file(bak_path, orig_bytes)
        except OSError as exc:
            return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))

    lines = orig_text.splitlines()
    spans = _find_toml_section_spans(lines, "mcp_servers.vtpulse")
    block_lines = new_block.splitlines()
    if spans:
        first_s, first_e = spans[0]
        # 替換第一個區段，並移除其餘子表或重複區段
        out_lines: List[str] = []
        skip_ranges = set()
        for s_i, e_i in spans[1:]:
            for k in range(s_i, e_i):
                skip_ranges.add(k)
        for idx, ln in enumerate(lines):
            if idx == first_s:
                out_lines.extend(block_lines)
                if first_e < len(lines) and lines[first_e].strip():
                    out_lines.append("")
            elif first_s < idx < first_e or idx in skip_ranges:
                continue
            else:
                out_lines.append(ln)
        final_text = "\n".join(out_lines).rstrip() + "\n"
    else:
        stripped = orig_text.rstrip()
        if stripped:
            final_text = stripped + "\n\n" + new_block + "\n"
        else:
            final_text = new_block + "\n"

    try:
        _atomic_write_text_file(path, final_text)
    except OSError as exc:
        return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))
    return True, t("mcp_adv.install_ok_codex", path=str(path))


def _uninstall_vtpulse_mcp_from_codex_toml(path: Path) -> Tuple[bool, str]:
    """純標準庫安全移除 Codex config.toml 的 [mcp_servers.vtpulse] 區塊（保留其他設定與註解）。"""
    try:
        _validate_mcp_path_no_reparse(path)
    except OSError as exc:
        return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))
    if not path.is_file():
        return True, t("mcp_adv.uninstall_not_found")
    try:
        orig_bytes = _read_mcp_config_bytes(path)
        if b"\x00" in orig_bytes:
            return False, t("mcp_adv.install_corrupt_toml", path=str(path))
        orig_text = orig_bytes.decode("utf-8-sig")
    except OSError as exc:
        return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))
    except Exception:
        return False, t("mcp_adv.install_corrupt_toml", path=str(path))

    ok_toml, _toml_err = _validate_codex_toml_structure(orig_text)
    if not ok_toml:
        return False, t("mcp_adv.install_corrupt_toml", path=str(path))

    lines = orig_text.splitlines()
    spans = _find_toml_section_spans(lines, "mcp_servers.vtpulse")
    if not spans:
        return True, t("mcp_adv.uninstall_not_found")

    skip_set: set[int] = set()
    for s_i, e_i in spans:
        for k in range(s_i, e_i):
            skip_set.add(k)
    kept = [ln for idx, ln in enumerate(lines) if idx not in skip_set]
    cleaned_text = "\n".join(kept).strip()
    final_text = (cleaned_text + "\n") if cleaned_text else ""

    try:
        bak_path = path.with_name(path.name + ".vtpulse.bak")
        _atomic_write_bytes_file(bak_path, orig_bytes)
        _atomic_write_text_file(path, final_text)
    except OSError as exc:
        return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))
    return True, t("mcp_adv.uninstall_ok", path=str(path))


def install_vtpulse_mcp_to_client(
    target_id: str,
    *,
    allow_stop: bool = False,
    allow_pipeline: bool = False,
    config_path: Optional[Path] = None,
    python_exe: Optional[Path] = None,
    server_script: Optional[Path] = None,
    project_root: Optional[Path] = None,
    localappdata: Optional[Path] = None,
    appdata: Optional[Path] = None,
    home: Optional[Path] = None,
    codex_home: Optional[Path] = None,
) -> Tuple[bool, str]:
    """
    安全地將 vtpulse MCP 設定寫入或更新至指定外部 AI 用戶端設定檔：
    - 支援 JSON（Claude Desktop、Google Antigravity）與 TOML（ChatGPT Desktop / Codex）。
    - 原檔損壞時立即中止，合法原檔自動建立 .vtpulse.bak 備份並保留其他所有設定與註解，採原子寫入。
    """
    path = (
        Path(config_path)
        if config_path is not None
        else get_mcp_client_config_path(
            target_id,
            localappdata=localappdata,
            appdata=appdata,
            home=home,
            codex_home=codex_home,
        )
    )
    if target_id == MCP_TARGET_CODEX:
        return _install_vtpulse_mcp_to_codex_toml(
            path,
            allow_stop=allow_stop,
            allow_pipeline=allow_pipeline,
            python_exe=python_exe,
            server_script=server_script,
            project_root=project_root,
        )

    try:
        _validate_mcp_path_no_reparse(path)
    except OSError as exc:
        return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))

    data: Dict[str, Any] = {}
    orig_bytes: Optional[bytes] = None
    if path.exists() or path.is_file():
        try:
            orig_bytes = _read_mcp_config_bytes(path)
            parsed = json.loads(orig_bytes.decode("utf-8-sig"))
        except OSError as exc:
            return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))
        except Exception:
            return False, t("mcp_adv.install_corrupt_json", path=str(path))
        if not isinstance(parsed, dict):
            return False, t("mcp_adv.install_corrupt_json", path=str(path))
        data = parsed

    existing_servers = data.get("mcpServers")
    if existing_servers is None:
        data["mcpServers"] = {}
    elif not isinstance(existing_servers, dict):
        return False, t("mcp_adv.install_corrupt_json", path=str(path))

    if orig_bytes is not None:
        try:
            bak_path = path.with_name(path.name + ".vtpulse.bak")
            _atomic_write_bytes_file(bak_path, orig_bytes)
        except OSError as exc:
            return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))

    data["mcpServers"]["vtpulse"] = build_vtpulse_mcp_server_entry(
        python_exe=python_exe,
        server_script=server_script,
        project_root=project_root,
        allow_stop=allow_stop,
        allow_pipeline=allow_pipeline,
    )
    try:
        _atomic_write_json_file(path, data)
    except OSError as exc:
        return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))

    ok_key = "mcp_adv.install_ok_antigravity" if target_id == MCP_TARGET_ANTIGRAVITY else "mcp_adv.install_ok_claude"
    return True, t(ok_key, path=str(path))


def uninstall_vtpulse_mcp_from_client(
    target_id: str,
    *,
    config_path: Optional[Path] = None,
    localappdata: Optional[Path] = None,
    appdata: Optional[Path] = None,
    home: Optional[Path] = None,
    codex_home: Optional[Path] = None,
) -> Tuple[bool, str]:
    """
    安全地從指定外部 AI 用戶端設定檔移除 vtpulse MCP 設定（保留其他設定、先建 .vtpulse.bak 並原子寫入）。
    """
    path = (
        Path(config_path)
        if config_path is not None
        else get_mcp_client_config_path(
            target_id,
            localappdata=localappdata,
            appdata=appdata,
            home=home,
            codex_home=codex_home,
        )
    )
    if target_id == MCP_TARGET_CODEX:
        return _uninstall_vtpulse_mcp_from_codex_toml(path)

    try:
        _validate_mcp_path_no_reparse(path)
    except OSError as exc:
        return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))

    if not path.is_file():
        return True, t("mcp_adv.uninstall_not_found")
    try:
        orig_bytes = _read_mcp_config_bytes(path)
        data = json.loads(orig_bytes.decode("utf-8-sig"))
    except OSError as exc:
        return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))
    except Exception:
        return False, t("mcp_adv.install_corrupt_json", path=str(path))
    if not isinstance(data, dict):
        return False, t("mcp_adv.install_corrupt_json", path=str(path))

    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or "vtpulse" not in servers:
        return True, t("mcp_adv.uninstall_not_found")

    try:
        bak_path = path.with_name(path.name + ".vtpulse.bak")
        _atomic_write_bytes_file(bak_path, orig_bytes)
        del servers["vtpulse"]
        _atomic_write_json_file(path, data)
    except OSError as exc:
        return False, t("mcp_adv.install_write_failed", error=sanitize_cdp_log_text(exc))

    return True, t("mcp_adv.uninstall_ok", path=str(path))


def detect_all_mcp_clients(
    *,
    localappdata: Optional[Path] = None,
    appdata: Optional[Path] = None,
    home: Optional[Path] = None,
    codex_home: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """一次掃描 Claude Desktop、Google Antigravity 與 ChatGPT Desktop / Codex 的安裝與登錄狀態。"""
    return [
        inspect_mcp_client_registration(
            tid,
            localappdata=localappdata,
            appdata=appdata,
            home=home,
            codex_home=codex_home,
        )
        for tid in _MCP_ALL_TARGETS
    ]


def install_vtpulse_mcp_to_all_detected(
    *,
    allow_stop: bool = False,
    allow_pipeline: bool = False,
    python_exe: Optional[Path] = None,
    server_script: Optional[Path] = None,
    project_root: Optional[Path] = None,
    localappdata: Optional[Path] = None,
    appdata: Optional[Path] = None,
    home: Optional[Path] = None,
    codex_home: Optional[Path] = None,
) -> Dict[str, Any]:
    """自動將 VTPulse MCP 一次寫入所有本機已偵測到的 AI 用戶端（未安裝者自動略過）。"""
    detected = detect_all_mcp_clients(
        localappdata=localappdata,
        appdata=appdata,
        home=home,
        codex_home=codex_home,
    )
    installed_targets = [d for d in detected if d["installed"]]
    skipped = [d for d in detected if not d["installed"]]
    if not installed_targets:
        return {
            "ok": False,
            "none_detected": True,
            "succeeded": [],
            "failed": [],
            "skipped": skipped,
            "message": t("mcp_adv.batch_none_detected"),
        }
    succeeded: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for item in installed_targets:
        ok, msg = install_vtpulse_mcp_to_client(
            item["target_id"],
            allow_stop=allow_stop,
            allow_pipeline=allow_pipeline,
            config_path=Path(item["path"]),
            python_exe=python_exe,
            server_script=server_script,
            project_root=project_root,
        )
        rec = {"target_id": item["target_id"], "label": item["label"], "path": item["path"], "message": msg}
        if ok:
            succeeded.append(rec)
        else:
            failed.append(rec)
    summary_lines: List[str] = []
    if succeeded:
        summary_lines.append(
            t("mcp_adv.batch_install_done_line", names=", ".join(x["label"] for x in succeeded))
        )
    if skipped:
        summary_lines.append(
            t("mcp_adv.batch_skipped_line", names=", ".join(x["label"] for x in skipped))
        )
    if failed:
        summary_lines.append(
            t("mcp_adv.batch_failed_line", names=", ".join(x["label"] for x in failed))
        )
    if succeeded:
        summary_lines.append(t("mcp_adv.batch_restart_hint"))
    return {
        "ok": bool(succeeded) and not failed,
        "none_detected": False,
        "succeeded": succeeded,
        "failed": failed,
        "skipped": skipped,
        "message": "\n".join(summary_lines),
    }


def uninstall_vtpulse_mcp_from_all_registered(
    *,
    localappdata: Optional[Path] = None,
    appdata: Optional[Path] = None,
    home: Optional[Path] = None,
    codex_home: Optional[Path] = None,
) -> Dict[str, Any]:
    """針對目前已登錄 vtpulse 的所有 AI 用戶端一次安全移除（各自備份 .vtpulse.bak）。"""
    detected = detect_all_mcp_clients(
        localappdata=localappdata,
        appdata=appdata,
        home=home,
        codex_home=codex_home,
    )
    registered_targets = [d for d in detected if d["registered"]]
    if not registered_targets:
        return {
            "ok": True,
            "removed": [],
            "failed": [],
            "message": t("mcp_adv.batch_uninstall_none"),
        }
    removed: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for item in registered_targets:
        ok, msg = uninstall_vtpulse_mcp_from_client(
            item["target_id"],
            config_path=Path(item["path"]),
        )
        rec = {"target_id": item["target_id"], "label": item["label"], "path": item["path"], "message": msg}
        if ok:
            removed.append(rec)
        else:
            failed.append(rec)
    lines: List[str] = []
    if removed:
        lines.append(t("mcp_adv.batch_uninstall_done_line", names=", ".join(x["label"] for x in removed)))
    if failed:
        lines.append(t("mcp_adv.batch_failed_line", names=", ".join(x["label"] for x in failed)))
    return {
        "ok": not failed,
        "removed": removed,
        "failed": failed,
        "message": "\n".join(lines),
    }


class AdvancedMcpDialog(tk.Toplevel):
    """進階／選用整合（MCP）獨立子視窗：集中管理 VTPulse MCP 伺服器範本與實驗性外部 MCP 連線測試。"""

    def __init__(self, app: "ClipperApp") -> None:
        super().__init__(app)
        self.app = app
        self.title(t("mcp_adv.title"))
        self.transient(app)

        self.target_client_var = tk.StringVar(value="Claude Desktop")
        self.target_status_var = tk.StringVar(value="")
        self.target_path_var = tk.StringVar(value="")
        self._overview_vars: Dict[str, tk.StringVar] = {
            tid: tk.StringVar(value="") for tid in _MCP_ALL_TARGETS
        }
        _app_allow_stop = getattr(app, "mcp_allow_stop_var", None)
        _allow_stop_configured = bool(getattr(app, "_mcp_allow_stop_configured", False))
        if _allow_stop_configured and _app_allow_stop is not None:
            _init_allow_stop = bool(_app_allow_stop.get())
        elif _app_allow_stop is not None and bool(_app_allow_stop.get()):
            _init_allow_stop = True
        else:
            try:
                _init_allow_stop = any(
                    bool(d.get("registered")) and bool(d.get("allow_stop"))
                    for d in detect_all_mcp_clients()
                )
            except Exception:
                _init_allow_stop = False
        self.allow_stop_var = tk.BooleanVar(value=_init_allow_stop)
        _app_allow_pipeline = getattr(app, "mcp_allow_pipeline_var", None)
        self.allow_pipeline_var = tk.BooleanVar(
            value=bool(_app_allow_pipeline.get()) if _app_allow_pipeline is not None else False
        )
        self.mcp_enabled_var = tk.BooleanVar(value=bool(app.mcp_enabled_var.get()))
        self.mcp_transport_var = tk.StringVar(value=app.mcp_transport_var.get() or "http")
        self.mcp_endpoint_var = tk.StringVar(value=app.mcp_endpoint_var.get() or "http://127.0.0.1:8000/mcp")
        self._testing = False
        self._mcp_test_cancel_event: Optional[threading.Event] = None
        self._dirty_trace_records: List[Tuple[tk.Variable, str]] = []
        self._initial_snapshot: Dict[str, Any] = {}

        # 底部固定 footer（先 pack，確保高 DPI 與低解析度下按鈕永遠可見）
        footer = ttk.Frame(self)
        footer.pack(side="bottom", fill="x", padx=14, pady=(6, 10))
        self._footer = footer
        self.save_btn = ttk.Button(
            footer,
            text=t("mcp_adv.save_client_btn"),
            command=self._save_client_settings,
            state="disabled",
        )
        self.save_btn.pack(side="left")
        self.client_save_status_var = tk.StringVar(value="")
        ttk.Label(
            footer,
            textvariable=self.client_save_status_var,
            foreground="#15803d",
            font=("Microsoft JhengHei UI", 8),
        ).pack(side="left", padx=(8, 0))
        self.close_btn = ttk.Button(
            footer,
            text=t("mcp_adv.close_btn"),
            command=self._request_close,
            style="Primary.TButton",
        )
        self.close_btn.pack(side="right")

        # 頂部選用提醒橫幅
        banner = ttk.Frame(self)
        banner.pack(side="top", fill="x", padx=14, pady=(10, 4))
        self._wrap_labels: List[Tuple[ttk.Label, int]] = []
        banner_lbl = ttk.Label(
            banner,
            text=t("mcp_adv.optional_banner"),
            wraplength=560,
            justify="left",
            font=("Microsoft JhengHei UI", 9, "bold"),
        )
        banner_lbl.pack(anchor="w", fill="x")
        self._wrap_labels.append((banner_lbl, 44))

        # 中段可捲動內容區（沿用 ui_theme.create_scrollable_frame）
        scroll_outer, content, _canvas, _scrollbar = create_scrollable_frame(self)
        self._content = content
        scroll_outer.pack(fill="both", expand=True, padx=10, pady=(4, 4))

        self._build_server_section(content)
        self._build_client_section(content)
        content.bind("<Configure>", self._sync_wraplengths, add="+")
        for var in (self.allow_pipeline_var, self.mcp_enabled_var, self.mcp_transport_var, self.mcp_endpoint_var):
            tid = var.trace_add("write", self._update_dirty_state)
            self._dirty_trace_records.append((var, tid))
        self._initial_snapshot = self._capture_client_snapshot()
        self._update_dirty_state()
        self.protocol("WM_DELETE_WINDOW", self._request_close)
        self.bind("<Escape>", self._request_close)
        self.app._fit_dialog_to_content(self, min_w=640, max_w=820, min_h=440, max_h=680)

    def _build_server_section(self, parent: ttk.Frame) -> None:
        sec_a = ttk.LabelFrame(parent, text=t("mcp_adv.server_section"))
        sec_a.pack(fill="x", padx=6, pady=(4, 8))

        srv_path = Path(__file__).resolve().parent / "vtpulse_mcp_server.py"
        srv_ok = srv_path.is_file()
        bridge_srv = getattr(self.app, "_bridge_server", None)
        bridge_ok = bool(bridge_srv is not None and getattr(bridge_srv, "running", False))
        srv_tag = t("env_check.state_ready") if srv_ok else t("env_check.state_not_installed")
        bridge_tag = t("mcp_adv.bridge_running") if bridge_ok else t("mcp_adv.bridge_stopped")

        srv_status_lbl = ttk.Label(
            sec_a,
            text=t("mcp_adv.server_status_line", server=srv_tag, bridge=bridge_tag),
            wraplength=500,
            justify="left",
            font=("Microsoft JhengHei UI", 9, "bold"),
        )
        srv_status_lbl.pack(anchor="w", padx=10, pady=(6, 4))
        self._wrap_labels.append((srv_status_lbl, 84))

        # 本機已偵測 AI 狀態總覽（3 大用戶端）
        overview_box = ttk.Frame(sec_a)
        overview_box.pack(fill="x", padx=10, pady=(2, 4))
        ov_title_lbl = ttk.Label(
            overview_box,
            text=t("mcp_adv.detected_overview_title"),
            wraplength=490,
            justify="left",
            font=("Microsoft JhengHei UI", 8, "bold"),
        )
        ov_title_lbl.pack(anchor="w", pady=(0, 2))
        self._wrap_labels.append((ov_title_lbl, 88))
        for tid in _MCP_ALL_TARGETS:
            lbl = ttk.Label(
                overview_box,
                textvariable=self._overview_vars[tid],
                wraplength=480,
                justify="left",
                font=("Microsoft JhengHei UI", 8),
            )
            setattr(lbl, "_vtp_i18n_skip", True)
            lbl.pack(anchor="w", padx=(8, 0), pady=1)
            self._wrap_labels.append((lbl, 96))

        self.allow_stop_chk = ttk.Checkbutton(
            sec_a,
            text=t("mcp_adv.allow_stop_checkbox"),
            variable=self.allow_stop_var,
            command=self._on_allow_stop_toggled,
        )
        self.allow_stop_chk.pack(anchor="w", padx=10, pady=(4, 2))
        self.allow_stop_notice_var = tk.StringVar(value="")
        self.allow_stop_notice_lbl = ttk.Label(
            sec_a,
            textvariable=self.allow_stop_notice_var,
            foreground="#b45309",
            wraplength=500,
            justify="left",
            font=("Microsoft JhengHei UI", 8, "bold"),
        )
        self._wrap_labels.append((self.allow_stop_notice_lbl, 84))

        self.allow_pipeline_chk = ttk.Checkbutton(
            sec_a,
            text=t("mcp_adv.allow_pipeline_checkbox"),
            variable=self.allow_pipeline_var,
            command=self._on_allow_pipeline_toggled,
        )
        self.allow_pipeline_chk.pack(anchor="w", padx=10, pady=(4, 0))
        self.allow_pipeline_desc_lbl = ttk.Label(
            sec_a,
            text=t("mcp_adv.allow_pipeline_desc"),
            wraplength=470,
            justify="left",
            style="Muted.TLabel",
            font=("Microsoft JhengHei UI", 8),
        )
        self.allow_pipeline_desc_lbl.pack(anchor="w", padx=26, pady=(0, 4))
        self._wrap_labels.append((self.allow_pipeline_desc_lbl, 104))
        self.allow_pipeline_notice_var = tk.StringVar(value="")
        self.allow_pipeline_notice_lbl = ttk.Label(
            sec_a,
            textvariable=self.allow_pipeline_notice_var,
            foreground="#b45309",
            wraplength=500,
            justify="left",
            font=("Microsoft JhengHei UI", 8, "bold"),
        )
        self._wrap_labels.append((self.allow_pipeline_notice_lbl, 84))

        # 主要操作列（獨立兩列避免英／日文在 800x600 下按鈕壓縮裁切）
        batch_install_row = ttk.Frame(sec_a)
        batch_install_row.pack(fill="x", padx=10, pady=(0, 4))
        self.batch_install_btn = ttk.Button(
            batch_install_row,
            text=t("mcp_adv.batch_install_btn"),
            command=self._batch_install_all_detected,
            style="Primary.TButton",
        )
        self.batch_install_btn.pack(side="left")

        batch_uninstall_row = ttk.Frame(sec_a)
        batch_uninstall_row.pack(fill="x", padx=10, pady=(0, 6))
        self.batch_uninstall_btn = ttk.Button(
            batch_uninstall_row,
            text=t("mcp_adv.batch_uninstall_btn"),
            command=self._batch_uninstall_all_registered,
        )
        self.batch_uninstall_btn.pack(side="left")

        ttk.Separator(sec_a, orient="horizontal").pack(fill="x", padx=10, pady=(2, 6))

        # 下方保留單獨目標選擇與單一寫入／移除／複製範本
        target_row = ttk.Frame(sec_a)
        target_row.pack(fill="x", padx=10, pady=(2, 2))
        ttk.Label(target_row, text=t("mcp_adv.target_client_label")).pack(side="left")
        self.target_client_cb = ttk.Combobox(
            target_row,
            textvariable=self.target_client_var,
            values=list(_MCP_TARGET_LABEL_TO_ID.keys()),
            state="readonly",
            width=30,
        )
        setattr(self.target_client_cb, "_vtp_i18n_skip", True)
        self.target_client_cb.pack(side="left", padx=(6, 8))
        self.target_client_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_target_client_selected())

        target_status_lbl = ttk.Label(
            sec_a,
            textvariable=self.target_status_var,
            wraplength=500,
            justify="left",
            font=("Microsoft JhengHei UI", 8, "bold"),
        )
        target_status_lbl.pack(anchor="w", padx=10, pady=(2, 0))
        self._wrap_labels.append((target_status_lbl, 84))
        target_path_lbl = ttk.Label(
            sec_a,
            textvariable=self.target_path_var,
            wraplength=500,
            justify="left",
            style="Muted.TLabel",
            font=("Microsoft JhengHei UI", 8),
        )
        target_path_lbl.pack(anchor="w", padx=10, pady=(0, 4))
        self._wrap_labels.append((target_path_lbl, 84))

        # 單一目標操作列（獨立一列）
        auto_row = ttk.Frame(sec_a)
        auto_row.pack(fill="x", padx=10, pady=(0, 4))
        self.auto_install_btn = ttk.Button(
            auto_row,
            text=t("mcp_adv.auto_install_btn"),
            command=self._auto_install_mcp_config,
        )
        self.auto_install_btn.pack(side="left")
        self.auto_uninstall_btn = ttk.Button(
            auto_row,
            text=t("mcp_adv.auto_uninstall_btn"),
            command=self._auto_uninstall_mcp_config,
        )
        self.auto_uninstall_btn.pack(side="left", padx=(8, 0))

        # 複製設定範本（供 Cursor 或手動貼上）
        copy_row = ttk.Frame(sec_a)
        copy_row.pack(fill="x", padx=10, pady=(0, 4))
        self.copy_cfg_btn = ttk.Button(
            copy_row,
            text=t("mcp_adv.copy_config_btn"),
            command=self._copy_claude_config,
        )
        self.copy_cfg_btn.pack(side="left")
        self.copy_status_var = tk.StringVar(value="")
        ttk.Label(
            copy_row,
            textvariable=self.copy_status_var,
            foreground="#15803d",
            font=("Microsoft JhengHei UI", 8),
        ).pack(side="left", padx=(8, 0))

        self.config_preview = tk.Text(sec_a, height=8, state="disabled", font=("Consolas", 9), wrap="none")
        self.config_preview.pack(fill="x", padx=10, pady=(2, 4))
        self._refresh_all_clients_overview()
        self._refresh_config_preview()
        self._refresh_target_registration()

        privacy_lbl = ttk.Label(
            sec_a,
            text=t("mcp_adv.server_privacy_note"),
            wraplength=500,
            justify="left",
            style="Muted.TLabel",
            font=("Microsoft JhengHei UI", 8),
        )
        privacy_lbl.pack(anchor="w", padx=10, pady=(2, 8))
        self._wrap_labels.append((privacy_lbl, 84))

    def _build_client_section(self, parent: ttk.Frame) -> None:
        sec_b = ttk.LabelFrame(parent, text=t("mcp_adv.client_section"))
        sec_b.pack(fill="x", padx=6, pady=(0, 8))

        client_exp_lbl = ttk.Label(
            sec_b,
            text=t("mcp_adv.client_experimental_note"),
            wraplength=500,
            justify="left",
            style="Muted.TLabel",
            font=("Microsoft JhengHei UI", 8),
        )
        client_exp_lbl.pack(anchor="w", padx=10, pady=(6, 4))
        self._wrap_labels.append((client_exp_lbl, 84))

        r_en = ttk.Frame(sec_b)
        r_en.pack(fill="x", padx=10, pady=(4, 4))
        ttk.Checkbutton(r_en, text="啟用 MCP 整合", variable=self.mcp_enabled_var).pack(side="left", padx=(0, 14))
        ttk.Label(r_en, text="傳輸方式：").pack(side="left")
        ttk.Radiobutton(
            r_en, text="HTTP / SSE 網址", value="http", variable=self.mcp_transport_var, command=self._on_transport_changed
        ).pack(side="left", padx=(2, 8))
        ttk.Radiobutton(
            r_en, text="Stdio 本機指令", value="stdio", variable=self.mcp_transport_var, command=self._on_transport_changed
        ).pack(side="left")

        r_ep = ttk.Frame(sec_b)
        r_ep.pack(fill="x", padx=10, pady=4)
        self.ep_lbl = ttk.Label(r_ep, text="伺服器網址：")
        self.ep_lbl.pack(side="left")
        ttk.Entry(r_ep, textvariable=self.mcp_endpoint_var).pack(side="left", fill="x", expand=True, padx=(4, 6))
        self.test_btn = ttk.Button(r_ep, text="🔌 確認連線", command=self._run_mcp_test)
        self.test_btn.pack(side="left")

        self.ep_hint_var = tk.StringVar()
        ep_hint_lbl = ttk.Label(
            sec_b,
            textvariable=self.ep_hint_var,
            wraplength=500,
            justify="left",
            style="Muted.TLabel",
            font=("Microsoft JhengHei UI", 8),
        )
        ep_hint_lbl.pack(anchor="w", padx=10, pady=(0, 6))
        self._wrap_labels.append((ep_hint_lbl, 84))

        status_row = ttk.Frame(sec_b)
        status_row.pack(fill="x", padx=10, pady=(2, 4))
        self.mcp_badge_lbl = tk.Label(
            status_row,
            text="● 尚未測試連線",
            bg="#e5e7eb",
            fg="#374151",
            font=("Microsoft JhengHei UI", 9, "bold"),
            padx=8,
            pady=2,
            relief="groove",
        )
        self.mcp_badge_lbl.pack(side="left")

        self.tools_box = scrolledtext.ScrolledText(sec_b, height=4, state="disabled", font=("Consolas", 9))
        self.tools_box.pack(fill="both", expand=True, padx=10, pady=(2, 8))
        self._on_transport_changed()

    def _current_target_id(self) -> str:
        return _MCP_TARGET_LABEL_TO_ID.get(self.target_client_var.get().strip(), MCP_TARGET_CLAUDE)

    def _on_target_client_selected(self) -> None:
        self._refresh_target_registration()
        self._refresh_config_preview()

    def _refresh_all_clients_overview(self) -> None:
        for info in detect_all_mcp_clients():
            tid = info["target_id"]
            var = self._overview_vars.get(tid)
            if var is None:
                continue
            if info["invalid_json"]:
                state = t("mcp_adv.overview_state_invalid")
            elif info["registered"] and info["needs_update"]:
                state = t("mcp_adv.overview_state_needs_update")
            elif info["registered"]:
                state = t("mcp_adv.overview_state_registered")
            elif info["installed"]:
                state = t("mcp_adv.overview_state_installed")
            else:
                state = t("mcp_adv.overview_state_not_installed")
            var.set(f"{info['label']}：{state}")

    def _refresh_target_registration(self) -> None:
        target_id = self._current_target_id()
        info = inspect_mcp_client_registration(target_id)
        if info["invalid_json"]:
            status_txt = t("mcp_adv.reg_status_invalid_json")
        elif info["registered"] and info["needs_update"]:
            status_txt = t("mcp_adv.reg_status_needs_update")
        elif info["registered"]:
            status_txt = t("mcp_adv.reg_status_registered")
        else:
            status_txt = t("mcp_adv.reg_status_not_registered")
        self.target_status_var.set(status_txt)
        self.target_path_var.set(t("mcp_adv.target_path_line", path=info["path"]))

    def _batch_install_all_detected(self) -> None:
        detected = detect_all_mcp_clients()
        installed_targets = [d for d in detected if d["installed"]]
        if not installed_targets:
            messagebox.showinfo(t("mcp_adv.install_fail_title"), t("mcp_adv.batch_none_detected"), parent=self)
            return
        target_lines = "\n".join(f"• {d['label']}\n  {d['path']}" for d in installed_targets)
        if not messagebox.askyesno(
            t("mcp_adv.batch_install_confirm_title"),
            t("mcp_adv.batch_install_confirm_msg", targets=target_lines),
            parent=self,
        ):
            return
        res = install_vtpulse_mcp_to_all_detected(
            allow_stop=bool(self.allow_stop_var.get()),
            allow_pipeline=bool(self.allow_pipeline_var.get()),
        )
        self._persist_allow_stop_setting()
        self._refresh_all_clients_overview()
        self._refresh_target_registration()
        if res["ok"]:
            self._set_notice_label(
                getattr(self, "allow_stop_notice_lbl", None),
                getattr(self, "allow_stop_notice_var", None),
                "",
                getattr(self, "allow_stop_chk", None),
            )
            self._set_notice_label(
                getattr(self, "allow_pipeline_notice_lbl", None),
                getattr(self, "allow_pipeline_notice_var", None),
                "",
                getattr(self, "allow_pipeline_desc_lbl", None),
            )
            messagebox.showinfo(t("mcp_adv.install_ok_title"), res["message"], parent=self)
        else:
            messagebox.showwarning(t("mcp_adv.install_fail_title"), res["message"], parent=self)

    def _batch_uninstall_all_registered(self) -> None:
        detected = detect_all_mcp_clients()
        registered_targets = [d for d in detected if d["registered"]]
        if not registered_targets:
            messagebox.showinfo(t("mcp_adv.uninstall_ok_title"), t("mcp_adv.batch_uninstall_none"), parent=self)
            return
        target_lines = "\n".join(f"• {d['label']}\n  {d['path']}" for d in registered_targets)
        if not messagebox.askyesno(
            t("mcp_adv.batch_uninstall_confirm_title"),
            t("mcp_adv.batch_uninstall_confirm_msg", targets=target_lines),
            parent=self,
        ):
            return
        res = uninstall_vtpulse_mcp_from_all_registered()
        self._refresh_all_clients_overview()
        self._refresh_target_registration()
        if res["ok"]:
            messagebox.showinfo(t("mcp_adv.uninstall_ok_title"), res["message"], parent=self)
        else:
            messagebox.showwarning(t("mcp_adv.install_fail_title"), res["message"], parent=self)

    def _auto_install_mcp_config(self) -> None:
        target_id = self._current_target_id()
        info = inspect_mcp_client_registration(target_id)
        extra_note = "" if info["dir_exists"] else ("\n\n" + t("mcp_adv.confirm_dir_missing_note"))
        if not messagebox.askyesno(
            t("mcp_adv.install_confirm_title"),
            t("mcp_adv.install_confirm_msg", path=info["path"]) + extra_note,
            parent=self,
        ):
            return
        ok, msg = install_vtpulse_mcp_to_client(
            target_id,
            allow_stop=bool(self.allow_stop_var.get()),
            allow_pipeline=bool(self.allow_pipeline_var.get()),
        )
        self._persist_allow_stop_setting()
        self._refresh_all_clients_overview()
        self._refresh_target_registration()
        if ok:
            self._set_notice_label(
                getattr(self, "allow_stop_notice_lbl", None),
                getattr(self, "allow_stop_notice_var", None),
                "",
                getattr(self, "allow_stop_chk", None),
            )
            self._set_notice_label(
                getattr(self, "allow_pipeline_notice_lbl", None),
                getattr(self, "allow_pipeline_notice_var", None),
                "",
                getattr(self, "allow_pipeline_desc_lbl", None),
            )
            messagebox.showinfo(t("mcp_adv.install_ok_title"), msg, parent=self)
        else:
            messagebox.showwarning(t("mcp_adv.install_fail_title"), msg, parent=self)

    def _auto_uninstall_mcp_config(self) -> None:
        target_id = self._current_target_id()
        info = inspect_mcp_client_registration(target_id)
        if not messagebox.askyesno(
            t("mcp_adv.uninstall_confirm_title"),
            t("mcp_adv.uninstall_confirm_msg", path=info["path"]),
            parent=self,
        ):
            return
        ok, msg = uninstall_vtpulse_mcp_from_client(target_id)
        self._refresh_all_clients_overview()
        self._refresh_target_registration()
        if ok:
            messagebox.showinfo(t("mcp_adv.uninstall_ok_title"), msg, parent=self)
        else:
            messagebox.showwarning(t("mcp_adv.install_fail_title"), msg, parent=self)

    def _build_current_target_preview_text(self) -> str:
        allow_stop = bool(self.allow_stop_var.get())
        allow_pipeline = bool(self.allow_pipeline_var.get())
        if self._current_target_id() == MCP_TARGET_CODEX:
            return build_codex_mcp_toml_block(allow_stop=allow_stop, allow_pipeline=allow_pipeline)
        return build_claude_desktop_mcp_config(allow_stop=allow_stop, allow_pipeline=allow_pipeline)

    def _persist_allow_stop_setting(self) -> None:
        val = bool(self.allow_stop_var.get())
        if hasattr(self.app, "mcp_allow_stop_var") and self.app.mcp_allow_stop_var is not None:
            self.app.mcp_allow_stop_var.set(val)
        setattr(self.app, "_mcp_allow_stop_configured", True)
        if hasattr(self.app, "_save_config"):
            self.app._save_config()

    def _sync_wraplengths(self, event: Any = None) -> None:
        try:
            width = int(getattr(event, "width", 0) or 0)
            if width <= 80 and hasattr(self, "_content") and self._content.winfo_exists():
                width = int(self._content.winfo_width() or 0)
            if width <= 80:
                return
            for lbl, margin in getattr(self, "_wrap_labels", ()):
                if lbl is not None and lbl.winfo_exists():
                    lbl.configure(wraplength=max(260, width - margin))
        except Exception:
            pass

    def _set_notice_label(
        self,
        lbl: Optional[ttk.Label],
        var: Optional[tk.StringVar],
        text: str,
        after_widget: Optional[tk.Misc],
    ) -> None:
        clean = str(text or "").strip()
        if var is not None:
            var.set(clean)
        if lbl is None:
            return
        try:
            if not lbl.winfo_exists():
                return
            if clean:
                if not lbl.winfo_manager():
                    pack_kw: Dict[str, Any] = {"anchor": "w", "padx": 10, "pady": (0, 4)}
                    if after_widget is not None and after_widget.winfo_exists() and after_widget.winfo_manager():
                        pack_kw["after"] = after_widget
                    lbl.pack(**pack_kw)
            else:
                if lbl.winfo_manager():
                    lbl.pack_forget()
        except Exception:
            pass

    def _on_allow_stop_toggled(self) -> None:
        self._persist_allow_stop_setting()
        self._refresh_config_preview()
        has_registered = any(d.get("registered") for d in detect_all_mcp_clients())
        self._set_notice_label(
            getattr(self, "allow_stop_notice_lbl", None),
            getattr(self, "allow_stop_notice_var", None),
            t("mcp_adv.allow_stop_reapply_hint") if has_registered else "",
            getattr(self, "allow_stop_chk", None),
        )

    def _on_allow_pipeline_toggled(self) -> None:
        self._refresh_config_preview()
        has_registered = any(d.get("registered") for d in detect_all_mcp_clients())
        self._set_notice_label(
            getattr(self, "allow_pipeline_notice_lbl", None),
            getattr(self, "allow_pipeline_notice_var", None),
            t("mcp_adv.allow_pipeline_reapply_hint") if has_registered else "",
            getattr(self, "allow_pipeline_desc_lbl", None),
        )

    def _refresh_config_preview(self) -> None:
        cfg_text = self._build_current_target_preview_text().rstrip("\r\n")
        line_cnt = max(4, min(11, len(cfg_text.splitlines()) or 1))
        self.config_preview.configure(state="normal", height=line_cnt)
        self.config_preview.delete("1.0", "end")
        self.config_preview.insert("1.0", cfg_text)
        self.config_preview.configure(state="disabled")

    def _copy_claude_config(self) -> None:
        cfg_text = self._build_current_target_preview_text()
        try:
            self.clipboard_clear()
            self.clipboard_append(cfg_text)
            self.update_idletasks()
            if hasattr(self, "copy_status_var"):
                self.copy_status_var.set("✓ " + t("mcp_adv.copy_done_title"))
        except Exception as exc:
            messagebox.showwarning(t("mcp_adv.title"), t("env_check.copy_fail_msg", error=str(exc)), parent=self)

    def _on_transport_changed(self) -> None:
        if self.mcp_transport_var.get() == "stdio":
            self.ep_lbl.configure(text=tr_text("啟動指令："))
            self.ep_hint_var.set(tr_log("例：python D:\\path\\to\\davinci_resolve_mcp.py 或 npx -y <mcp-package>"))
        else:
            self.ep_lbl.configure(text=tr_text("伺服器網址："))
            self.ep_hint_var.set(tr_log("例：http://127.0.0.1:8000/mcp（支援標準 MCP Streamable HTTP / SSE JSON-RPC）"))

    def _set_tools_text(self, text: str) -> None:
        self.tools_box.configure(state="normal")
        self.tools_box.delete("1.0", "end")
        self.tools_box.insert("1.0", text)
        self.tools_box.configure(state="disabled")

    def _run_mcp_test(self) -> None:
        if self._testing:
            return
        transport = self.mcp_transport_var.get().strip() or "http"
        endpoint = self.mcp_endpoint_var.get().strip()
        cancel_evt = threading.Event()
        self._mcp_test_cancel_event = cancel_evt
        self._testing = True
        self.test_btn.configure(state="disabled", text=tr_text("測試中..."))
        self.mcp_badge_lbl.configure(text=tr_text("● 正在測試 MCP 連線..."), bg="#fef3c7", fg="#92400e")
        self._set_tools_text(t("mcp_adv.client_testing_detail"))

        def _worker() -> None:
            try:
                res = test_mcp_connection(
                    transport,
                    endpoint,
                    timeout_sec=6.0,
                    cancel_event=cancel_evt,
                )
            except Exception as exc:
                safe_err = _sanitize_mcp_error_text(exc) or sanitize_cdp_log_text(exc) or exc.__class__.__name__
                res = McpTestResult(
                    ok=False,
                    message=tr_log(f"MCP 連線測試發生異常：{safe_err}"),
                )

            def _done() -> None:
                if self._mcp_test_cancel_event is cancel_evt:
                    self._mcp_test_cancel_event = None
                self._testing = False
                if not self.winfo_exists():
                    return
                self.test_btn.configure(state="normal", text=tr_text("🔌 確認連線"))
                if res.ok:
                    self.mcp_badge_lbl.configure(text=f"● {res.message}", bg="#dcfce7", fg="#166534")
                    srv_info = f"{res.server_name} {res.server_version}".strip()
                    if res.tools:
                        lines = [
                            t("mcp_adv.client_server_line", server=srv_info),
                            t("mcp_adv.client_tools_count", count=len(res.tools)),
                        ]
                        lines.extend(f"  • {tool_name}" for tool_name in res.tools)
                        self._set_tools_text("\n".join(lines))
                    else:
                        self._set_tools_text(t("mcp_adv.client_no_tools", server=srv_info))
                    self.app.log(tr_log(f"[MCP 連線測試] ✅ {res.message}"))
                else:
                    self.mcp_badge_lbl.configure(text=tr_text("● 連線失敗"), bg="#fee2e2", fg="#991b1b")
                    self._set_tools_text(f"❌ {res.message}")
                    self.app.log(tr_log(f"[MCP 連線測試] ❌ {res.message}"))

            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                if self._mcp_test_cancel_event is cancel_evt:
                    self._mcp_test_cancel_event = None
                self._testing = False

        threading.Thread(target=_worker, daemon=True, name="vtp-mcp-test").start()

    def _capture_client_snapshot(self) -> Dict[str, Any]:
        return {
            "mcp_allow_pipeline": bool(self.allow_pipeline_var.get()),
            "mcp_enabled": bool(self.mcp_enabled_var.get()),
            "mcp_transport": self.mcp_transport_var.get().strip() or "http",
            "mcp_endpoint": self.mcp_endpoint_var.get().strip(),
        }

    def _is_dirty(self) -> bool:
        if not self._initial_snapshot:
            return False
        return self._capture_client_snapshot() != self._initial_snapshot

    def _update_dirty_state(self, *_args: object) -> None:
        dirty = self._is_dirty()
        if hasattr(self, "save_btn") and self.save_btn.winfo_exists():
            self.save_btn.configure(state="normal" if dirty else "disabled")
        if dirty and hasattr(self, "client_save_status_var"):
            self.client_save_status_var.set("")

    def _save_client_settings(self) -> None:
        if hasattr(self.app, "mcp_allow_stop_var") and self.app.mcp_allow_stop_var is not None:
            self.app.mcp_allow_stop_var.set(bool(self.allow_stop_var.get()))
        setattr(self.app, "_mcp_allow_stop_configured", True)
        if hasattr(self.app, "mcp_allow_pipeline_var") and self.app.mcp_allow_pipeline_var is not None:
            self.app.mcp_allow_pipeline_var.set(bool(self.allow_pipeline_var.get()))
        self.app.mcp_enabled_var.set(bool(self.mcp_enabled_var.get()))
        self.app.mcp_transport_var.set(self.mcp_transport_var.get().strip() or "http")
        self.app.mcp_endpoint_var.set(self.mcp_endpoint_var.get().strip())
        self.app._save_config()
        self._initial_snapshot = self._capture_client_snapshot()
        self._update_dirty_state()
        if hasattr(self, "client_save_status_var"):
            self.client_save_status_var.set("✓ " + t("mcp_adv.save_done_title"))
        self.app.log(tr_log(f"[MCP 設定] {t('mcp_adv.save_done_msg')}"))

    def _request_close(self, _event: object = None) -> None:
        if self._is_dirty():
            from ui_theme import ask_unsaved_changes_three_way

            ans = ask_unsaved_changes_three_way(self)
            if ans is None:
                return
            if ans is True:
                self._save_client_settings()
        self._on_close()

    def _on_close(self) -> None:
        cancel_evt = getattr(self, "_mcp_test_cancel_event", None)
        if cancel_evt is not None:
            try:
                cancel_evt.set()
            except Exception:
                pass
        for var, tid in self._dirty_trace_records:
            try:
                var.trace_remove("write", tid)
            except Exception:
                pass
        self._dirty_trace_records.clear()
        self.app._advanced_mcp_window = None
        if self.winfo_exists():
            self.destroy()


class AppUpdateDialog(tk.Toplevel):
    """新手友善的「發現新版本與一鍵自動更新」視窗（固定底列優先＋內嵌進度列＋可折疊手動退路）。"""

    def __init__(
        self,
        app: "ClipperApp",
        result: Any,
        *,
        parent: Optional[tk.Misc] = None,
        app_dir: Optional[Path] = None,
        on_skip: Optional[Callable[[str], None]] = None,
    ) -> None:
        owner = parent if (parent is not None and parent.winfo_exists()) else app
        super().__init__(owner)
        self.app = app
        self._owner = owner
        self.result = result
        self.app_dir = Path(app_dir) if app_dir is not None else Path(__file__).resolve().parent
        self._on_skip = on_skip
        self._vtp_manual_show = True
        self._wrap_labels: List[ttk.Label] = []
        self._updating = False
        self._closed = False
        self._cancel_event: Optional[threading.Event] = None
        self._manual_guide_expanded = False

        self.withdraw()
        self.title(t("update_dlg.title"))
        # 若主視窗目前隱藏於系統匣（withdrawn 或不可見），不可設 transient(owner)，否則 Windows 會一併隱藏更新視窗
        owner_hidden = False
        try:
            owner_hidden = (owner.state() == "withdrawn") or (not owner.winfo_viewable())
        except tk.TclError:
            owner_hidden = True
        if not owner_hidden:
            try:
                self.transient(owner)
            except tk.TclError:
                pass
        else:
            try:
                self.attributes("-topmost", True)
            except tk.TclError:
                pass

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Escape>", lambda _e: self._on_close())
        self._prepare_geometry_and_show()

    def _has_download_archive(self) -> bool:
        url = str(getattr(self.result, "download_url", "") or "").strip()
        return url.lower().startswith("https://")

    def _build_ui(self) -> None:
        has_dl = self._has_download_archive()

        # 1. 固定底列優先（Fixed Footer First）
        self.footer_frame = ttk.Frame(self)
        self.footer_frame.pack(side="bottom", fill="x", padx=14, pady=(6, 12))

        self.auto_update_btn = ttk.Button(
            self.footer_frame,
            text=t("update_dlg.btn_auto_update"),
            command=self._start_auto_update,
            style="Primary.TButton",
            state="normal" if has_dl else "disabled",
        )
        self.auto_update_btn.pack(side="left")

        self.download_btn = ttk.Button(
            self.footer_frame,
            text=t("update_dlg.btn_download"),
            command=self._open_release_page,
        )
        self.download_btn.pack(side="left", padx=(8, 0))

        self.skip_btn = ttk.Button(
            self.footer_frame,
            text=t("update_dlg.btn_skip"),
            command=self._skip_this_version,
        )
        self.skip_btn.pack(side="right", padx=(8, 0))

        self.later_btn = ttk.Button(
            self.footer_frame,
            text=t("update_dlg.btn_later"),
            command=self._on_close,
        )
        self.later_btn.pack(side="right")

        # 2. 固定於底列上方的自動更新進度與狀態區
        self.progress_frame = ttk.Frame(self)
        self.progress_frame.pack(side="bottom", fill="x", padx=14, pady=(4, 4))

        self.status_var = tk.StringVar(
            value=t("update_dlg.status_ready") if has_dl else t("update_dlg.status_no_archive")
        )
        self.status_lbl = ttk.Label(
            self.progress_frame,
            textvariable=self.status_var,
            justify="left",
            wraplength=580,
        )
        setattr(self.status_lbl, "_vtp_i18n_skip", True)
        self.status_lbl.pack(anchor="w", fill="x", pady=(0, 4))

        prog_row = ttk.Frame(self.progress_frame)
        prog_row.pack(fill="x")
        self.progress_bar = ttk.Progressbar(
            prog_row,
            orient="horizontal",
            mode="determinate",
            maximum=100,
            value=0,
        )
        self.progress_bar.pack(side="left", fill="x", expand=True)
        self.cancel_update_btn = ttk.Button(
            prog_row,
            text=t("update_dlg.btn_cancel_update"),
            command=self._cancel_auto_update,
            state="disabled",
        )
        self.cancel_update_btn.pack(side="right", padx=(8, 0))

        # 3. 中段可捲動主內容區
        scroll_outer, body, canvas, _sb = create_scrollable_frame(self)
        scroll_outer.pack(side="top", fill="both", expand=True, padx=14, pady=(12, 4))
        self._scroll_canvas = canvas
        self._content_frame = body

        # 3a. 版本標題列
        cur_ver = str(getattr(self.result, "current_version", "") or "").lstrip("vV")
        lat_ver = str(getattr(self.result, "latest_version", "") or "").lstrip("vV")
        rel_name = str(getattr(self.result, "release_name", "") or "").strip()

        header_box = ttk.Frame(body)
        header_box.pack(fill="x", pady=(0, 8))
        banner_lbl = ttk.Label(
            header_box,
            text=t("update_dlg.version_banner", current=cur_ver, latest=lat_ver),
            font=FONT_TITLE,
            justify="left",
            wraplength=580,
        )
        banner_lbl.pack(anchor="w", fill="x")
        self._wrap_labels.append(banner_lbl)
        if rel_name and rel_name.lstrip("vV") != lat_ver:
            rel_lbl = ttk.Label(
                header_box,
                text=t("update_dlg.release_name_prefix", name=rel_name),
                justify="left",
                wraplength=580,
            )
            rel_lbl.pack(anchor="w", pady=(2, 0))
            self._wrap_labels.append(rel_lbl)

        # 3b. 本次更新重點（唯讀可捲動文字框）
        notes_lf = ttk.LabelFrame(body, text=t("update_dlg.notes_section"), padding=(10, 6))
        notes_lf.pack(fill="x", pady=(0, 8))
        raw_notes = str(getattr(self.result, "release_notes", "") or "").strip()
        notes_text = raw_notes if raw_notes else t("update_dlg.notes_empty")
        notes_outer, notes_widget, _notes_sb = create_scrollable_readonly_text(
            notes_lf,
            notes_text,
            min_lines=4,
            max_lines=7,
            width=62,
            font=FONT_BODY,
        )
        notes_outer.pack(fill="both", expand=True)
        self._notes_text = notes_widget

        # 3c. 次要手動退路列（可展開手動覆蓋教學＋開啟程式資料夾）
        fallback_row = ttk.Frame(body)
        fallback_row.pack(fill="x", pady=(0, 6))
        self.manual_guide_toggle_btn = ttk.Button(
            fallback_row,
            text=t("update_dlg.btn_manual_guide_show"),
            command=self._toggle_manual_guide,
        )
        setattr(self.manual_guide_toggle_btn, "_vtp_i18n_skip", True)
        self.manual_guide_toggle_btn.pack(side="left")

        self.open_dir_btn = ttk.Button(
            fallback_row,
            text=t("update_dlg.btn_open_app_dir"),
            command=self._open_app_dir,
        )
        self.open_dir_btn.pack(side="right")

        # 3d. 可折疊的手動 4 步驟覆蓋指引與程式路徑（預設收合以保持 800x600 清爽）
        self._manual_guide_frame = ttk.LabelFrame(body, text=t("update_dlg.guide_section"), padding=(10, 6))
        for key in ("update_dlg.step1", "update_dlg.step2", "update_dlg.step3", "update_dlg.step4"):
            lbl = ttk.Label(self._manual_guide_frame, text=t(key), justify="left", wraplength=580)
            lbl.pack(anchor="w", fill="x", pady=(2, 4))
            self._wrap_labels.append(lbl)

        dir_row = ttk.Frame(self._manual_guide_frame)
        dir_row.pack(fill="x", pady=(4, 2))
        ttk.Label(dir_row, text=t("update_dlg.app_dir_label")).pack(side="left")
        self.app_dir_var = tk.StringVar(value=str(self.app_dir))
        self.app_dir_entry = ttk.Entry(dir_row, textvariable=self.app_dir_var, state="readonly")
        self.app_dir_entry.pack(side="left", fill="x", expand=True, padx=(6, 0))

        def _sync_wrap(_event: tk.Event) -> None:
            try:
                avail = max(260, int(canvas.winfo_width()) - 46)
                for wl in self._wrap_labels:
                    if wl.winfo_exists():
                        wl.configure(wraplength=avail)
                if self.status_lbl.winfo_exists():
                    status_avail = max(260, int(self.winfo_width()) - 36)
                    self.status_lbl.configure(wraplength=status_avail)
            except Exception:
                pass

        canvas.bind("<Configure>", _sync_wrap, add="+")
        self.bind("<Configure>", _sync_wrap, add="+")

    def _toggle_manual_guide(self) -> None:
        self._manual_guide_expanded = not self._manual_guide_expanded
        if self._manual_guide_expanded:
            self._manual_guide_frame.pack(fill="x", pady=(0, 6))
            self.manual_guide_toggle_btn.configure(text=t("update_dlg.btn_manual_guide_hide"))
        else:
            self._manual_guide_frame.pack_forget()
            self.manual_guide_toggle_btn.configure(text=t("update_dlg.btn_manual_guide_show"))
        try:
            self.update_idletasks()
            self._scroll_canvas.configure(scrollregion=self._scroll_canvas.bbox("all"))
        except Exception:
            pass

    def _prepare_geometry_and_show(self) -> None:
        try:
            if not getattr(self, "_vtp_styled", False):
                style_toplevel_window(self)
            if not getattr(self, "_vtp_i18n_applied", False):
                apply_i18n_to_widget_tree(self)
                self._vtp_i18n_applied = True
            self.update_idletasks()
            work_area = get_screen_work_area(self)
            wl, wt, wr, wb = work_area
            work_w = max(320, wr - wl)
            work_h = max(240, wb - wt)
            max_w = max(320, int(work_w * 0.92))
            max_h = max(240, int(work_h * 0.88))

            content_w = max(
                self._content_frame.winfo_reqwidth(),
                self.footer_frame.winfo_reqwidth(),
                self.progress_frame.winfo_reqwidth(),
            )
            content_h = self._content_frame.winfo_reqheight()
            progress_h = self.progress_frame.winfo_reqheight() + 10
            footer_h = self.footer_frame.winfo_reqheight() + 24

            req_w = min(max(660, content_w + 48), max_w)
            req_h = min(max(430, content_h + progress_h + footer_h + 24), max_h)

            parent_bounds = None
            if self._owner is not None and self._owner.winfo_exists() and self._owner.winfo_viewable():
                parent_bounds = (
                    self._owner.winfo_rootx(),
                    self._owner.winfo_rooty(),
                    self._owner.winfo_width(),
                    self._owner.winfo_height(),
                )
            width, height, x, y = calculate_centered_geometry(req_w, req_h, work_area, parent_bounds)
            width = min(width, max_w)
            height = min(height, max_h)
            self.minsize(min(520, width), min(360, height))
            self.geometry(f"{width}x{height}+{x}+{y}")
            self.update_idletasks()
            if self.status_lbl.winfo_exists():
                self.status_lbl.configure(wraplength=max(260, width - 36))
            for wl in self._wrap_labels:
                if wl.winfo_exists():
                    wl.configure(wraplength=max(260, width - 74))
            self._vtp_prepared = True
        except Exception:
            pass
        try:
            self.deiconify()
            self.lift()
            self.focus_set()
        except tk.TclError:
            pass

    def _is_local_only_active(self) -> bool:
        from version import is_local_only_privacy_enabled

        var = getattr(self.app, "local_only_privacy_var", None)
        if var is not None:
            try:
                if bool(var.get()):
                    return True
            except Exception:
                pass
        return is_local_only_privacy_enabled()

    def _set_updating_ui_state(self, active: bool) -> None:
        self._updating = bool(active)
        if not self.winfo_exists():
            return
        if active:
            self.auto_update_btn.configure(state="disabled")
            self.skip_btn.configure(state="disabled")
            self.later_btn.configure(state="disabled")
            self.cancel_update_btn.configure(state="normal")
        else:
            try:
                self.progress_bar.stop()
            except Exception:
                pass
            self.progress_bar.configure(mode="determinate", value=0)
            self.auto_update_btn.configure(state="normal" if self._has_download_archive() else "disabled")
            self.skip_btn.configure(state="normal")
            self.later_btn.configure(state="normal")
            self.cancel_update_btn.configure(state="disabled")

    def _start_auto_update(self) -> None:
        if self._updating:
            return
        # 0. 防並發重開互踩同一個 staging_dir：確認前次背景更新執行緒已結束
        prev_worker = getattr(self.app, "_auto_update_worker_thread", None)
        if prev_worker is not None and callable(getattr(prev_worker, "is_alive", None)) and prev_worker.is_alive():
            messagebox.showinfo(
                t("update_dlg.title"),
                t("update_dlg.err_update_already_running"),
                parent=self,
            )
            return

        # 1. 僅本機模式立即攔截
        if self._is_local_only_active():
            messagebox.showinfo(
                t("update_dlg.title"),
                t("update_dlg.err_local_only"),
                parent=self,
            )
            return

        download_url = str(getattr(self.result, "download_url", "") or "").strip()
        if not download_url.lower().startswith("https://"):
            self._open_release_page()
            return

        # 2. 偵測活動背景任務（錄影／轉錄／下載／分析）時跳確認提醒
        has_active_fn = getattr(self.app, "_has_active_background_tasks", None)
        if callable(has_active_fn):
            try:
                if bool(has_active_fn()):
                    if not messagebox.askyesno(
                        t("update_dlg.confirm_busy_title"),
                        t("update_dlg.confirm_busy_msg"),
                        parent=self,
                    ):
                        return
            except Exception:
                pass

        # 3. 偵測 .git 工作區時跳開發者防呆確認
        import app_updater
        from version import sanitize_update_error_message

        if app_updater.is_git_checkout(self.app_dir):
            if not messagebox.askyesno(
                t("update_dlg.confirm_git_title"),
                t("update_dlg.confirm_git_msg"),
                parent=self,
            ):
                return

        # 4. 通過阻塞確認彈窗後再次確認未切換為僅本機模式，且視窗尚未關閉
        if self._closed or not self.winfo_exists():
            return
        if self._is_local_only_active():
            messagebox.showinfo(
                t("update_dlg.title"),
                t("update_dlg.err_local_only"),
                parent=self,
            )
            return

        tag_raw = (
            str(getattr(self.result, "tag_name", "") or "").strip()
            or str(getattr(self.result, "latest_version", "") or "").strip()
            or "latest"
        )
        asset_name = str(getattr(self.result, "asset_name", "") or "").strip() or "update.zip"
        try:
            asset_size = max(0, int(getattr(self.result, "asset_size", 0) or 0))
        except (TypeError, ValueError):
            asset_size = 0
        sha256_url = str(getattr(self.result, "sha256_url", "") or "").strip()
        staging_dir = self.app_dir / "cache" / "update_staging" / app_updater.sanitize_staging_tag(tag_raw)

        cancel_evt = threading.Event()
        self._cancel_event = cancel_evt
        self._set_updating_ui_state(True)
        self.progress_bar.configure(mode="determinate", maximum=100, value=0)
        self.status_var.set(t("update_dlg.status_downloading_init"))

        def _post_ui(fn: Callable[[], None]) -> None:
            if self._closed:
                return
            try:
                self.after(0, fn)
            except (tk.TclError, RuntimeError):
                pass

        last_progress_state: List[Any] = [-2, 0.0]

        def _on_progress(downloaded: int, total: int) -> None:
            now_mono = time.monotonic()
            pct = min(100, max(0, int(downloaded * 100 // total))) if total > 0 else -1
            is_boundary = downloaded <= 0 or (total > 0 and downloaded >= total)
            last_pct, last_ts = last_progress_state[0], last_progress_state[1]
            if not is_boundary:
                if pct >= 0:
                    if pct == last_pct and (now_mono - last_ts) < 0.25:
                        return
                    if (now_mono - last_ts) < 0.08:
                        return
                elif (now_mono - last_ts) < 0.12:
                    return
            last_progress_state[0] = pct
            last_progress_state[1] = now_mono

            dl_txt = app_updater.format_bytes_human(downloaded)
            if total > 0:
                tot_txt = app_updater.format_bytes_human(total)
                msg = t("update_dlg.status_downloading_pct", downloaded=dl_txt, total=tot_txt, pct=pct)
            else:
                msg = t("update_dlg.status_downloading_mb", downloaded=dl_txt)

            def _apply() -> None:
                if self._closed or not self.winfo_exists() or not self._updating:
                    return
                if pct >= 0:
                    if str(self.progress_bar.cget("mode")) != "determinate":
                        self.progress_bar.stop()
                        self.progress_bar.configure(mode="determinate", maximum=100)
                    self.progress_bar.configure(value=pct)
                else:
                    if str(self.progress_bar.cget("mode")) != "indeterminate":
                        self.progress_bar.configure(mode="indeterminate")
                        self.progress_bar.start(12)
                self.status_var.set(msg)

            _post_ui(_apply)

        def _on_status(msg: str) -> None:
            def _apply() -> None:
                if self._closed or not self.winfo_exists() or not self._updating:
                    return
                self.status_var.set(msg)

            _post_ui(_apply)

        def _enter_indeterminate(msg: str) -> None:
            def _apply() -> None:
                if self._closed or not self.winfo_exists() or not self._updating:
                    return
                self.progress_bar.configure(mode="indeterminate")
                self.progress_bar.start(12)
                self.status_var.set(msg)

            _post_ui(_apply)

        def _worker() -> None:
            try:
                zip_path, sha_ok = app_updater.download_update_archive(
                    download_url,
                    staging_dir,
                    asset_name=asset_name,
                    expected_size=asset_size,
                    sha256_url=sha256_url,
                    local_only=None,
                    cancel_event=cancel_evt,
                    progress_cb=_on_progress,
                    status_cb=_on_status,
                )
                _enter_indeterminate(t("update_dlg.status_extracting"))
                staged = app_updater.stage_update_zip(
                    zip_path,
                    staging_dir / "payload",
                    tag=tag_raw,
                    sha256_verified=sha_ok,
                    cancel_event=cancel_evt,
                )
                if cancel_evt.is_set():
                    raise app_updater.UpdateCancelledError(t("update_dlg.status_cancelled"))

                def _handoff() -> None:
                    if self._closed or not self.winfo_exists():
                        return
                    if cancel_evt.is_set():
                        self._set_updating_ui_state(False)
                        self.status_var.set(t("update_dlg.status_cancelled"))
                        return
                    quit_fn = getattr(self.app, "_quit_for_auto_update", None)
                    fallback_quit = getattr(self.app, "_shutdown_and_exit", None)
                    effective_quit = (
                        quit_fn
                        if callable(quit_fn)
                        else (fallback_quit if callable(fallback_quit) else None)
                    )
                    if effective_quit is None:
                        self._set_updating_ui_state(False)
                        err_s = "quit callback unavailable"
                        self.status_var.set(t("update_dlg.status_failed", error=err_s))
                        messagebox.showwarning(
                            t("update_dlg.title"),
                            t("update_dlg.failed_msg", error=err_s),
                            parent=self,
                        )
                        return

                    self.status_var.set(t("update_dlg.status_restarting"))
                    self.cancel_update_btn.configure(state="disabled")
                    try:
                        helper_proc = app_updater.launch_detached_updater(
                            staged,
                            app_dir=self.app_dir,
                            parent_pid=os.getpid(),
                        )
                    except Exception as launch_exc:
                        self._set_updating_ui_state(False)
                        err_s = sanitize_update_error_message(launch_exc)
                        self.status_var.set(t("update_dlg.status_failed", error=err_s))
                        messagebox.showwarning(
                            t("update_dlg.title"),
                            t("update_dlg.failed_msg", error=err_s),
                            parent=self,
                        )
                        return
                    try:
                        effective_quit()
                    except Exception as quit_exc:
                        try:
                            if helper_proc is not None and helper_proc.poll() is None:
                                helper_proc.terminate()
                        except Exception:
                            pass
                        self._set_updating_ui_state(False)
                        err_s = sanitize_update_error_message(quit_exc)
                        self.status_var.set(t("update_dlg.status_failed", error=err_s))
                        messagebox.showwarning(
                            t("update_dlg.title"),
                            t("update_dlg.failed_msg", error=err_s),
                            parent=self,
                        )

                _post_ui(_handoff)
            except app_updater.UpdateCancelledError:
                def _cancelled() -> None:
                    if self._closed or not self.winfo_exists():
                        return
                    self._set_updating_ui_state(False)
                    self.status_var.set(t("update_dlg.status_cancelled"))

                _post_ui(_cancelled)
            except Exception as exc:
                err_text = sanitize_update_error_message(str(exc) or exc.__class__.__name__)

                def _failed() -> None:
                    if self._closed or not self.winfo_exists():
                        return
                    self._set_updating_ui_state(False)
                    self.status_var.set(t("update_dlg.status_failed", error=err_text))
                    messagebox.showwarning(
                        t("update_dlg.title"),
                        t("update_dlg.failed_msg", error=err_text),
                        parent=self,
                    )

                _post_ui(_failed)
            finally:
                if getattr(self.app, "_auto_update_worker_thread", None) is threading.current_thread():
                    try:
                        self.app._auto_update_worker_thread = None
                    except Exception:
                        pass

        worker_thread = threading.Thread(target=_worker, name="vtp-auto-updater", daemon=True)
        try:
            self.app._auto_update_worker_thread = worker_thread
        except Exception:
            pass
        worker_thread.start()

    def _cancel_auto_update(self) -> None:
        if not self._updating:
            return
        if self._cancel_event is not None:
            self._cancel_event.set()
        if self.winfo_exists():
            self.cancel_update_btn.configure(state="disabled")
            self.status_var.set(t("update_dlg.status_cancelling"))

    def _open_release_page(self) -> None:
        from version import (
            ALLOWED_GITHUB_PAGE_HOSTS,
            GITHUB_RELEASES_PAGE_URL,
            is_official_github_url,
        )

        url = str(getattr(self.result, "release_url", "") or "").strip()
        target_url = (
            url
            if is_official_github_url(url, allowed_hosts=ALLOWED_GITHUB_PAGE_HOSTS)
            else GITHUB_RELEASES_PAGE_URL
        )
        try:
            webbrowser.open(target_url)
        except Exception:
            pass

    def _open_app_dir(self) -> None:
        target = str(self.app_dir)
        try:
            if os.name == "nt":
                subprocess.Popen(
                    ["explorer.exe", target],
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            elif sys.platform == "darwin":
                subprocess.Popen(["open", target])
            else:
                subprocess.Popen(["xdg-open", target])
        except Exception as exc:
            messagebox.showwarning(
                t("update_dlg.title"),
                t("update_dlg.open_dir_error", error=str(exc)),
                parent=self,
            )

    def _skip_this_version(self) -> None:
        if self._updating:
            return
        ver = str(getattr(self.result, "latest_version", "") or "").strip()
        if ver and callable(self._on_skip):
            try:
                self._on_skip(ver)
            except Exception:
                pass
        self._on_close()

    def _on_close(self) -> None:
        if self._updating:
            if not messagebox.askyesno(
                t("update_dlg.confirm_cancel_close_title"),
                t("update_dlg.confirm_cancel_close_msg"),
                parent=self,
            ):
                return
            if self._cancel_event is not None:
                self._cancel_event.set()
            self._updating = False
        self._closed = True
        if getattr(self.app, "_update_dialog_window", None) is self:
            self.app._update_dialog_window = None
        if self.winfo_exists():
            self.destroy()


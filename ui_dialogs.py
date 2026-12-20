"""ui_dialogs.py - 系統設定、主播記憶庫與批次排程視窗"""



from __future__ import annotations



import copy
from i18n import apply_i18n_to_widget_tree, t, tr_log

from i18n import tr_text
import threading

import tkinter as tk
from ui_theme import calculate_centered_geometry, create_scrollable_frame, enable_drag_multi_select, get_screen_work_area, style_toplevel_window



from mcp_client import test_mcp_connection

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

    List,

    Optional,

    Sequence,

)

from whisper_engine import (

    COHERE_ENGINES,

    ENGINE_AUTO,

    ENGINE_KEY_TO_LABEL,

    ENGINE_LABEL_TO_KEY,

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

        input_frame.pack(fill="x", padx=10, pady=(8, 4))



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



        list_frame = ttk.LabelFrame(self, text="排程佇列清單（可個別指定每支直播的情境預設與拆歌模式）")

        list_frame.pack(fill="both", expand=True, padx=10, pady=4)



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



        ctrl_bar = ttk.Frame(self)

        ctrl_bar.pack(fill="x", padx=10, pady=(4, 10))

        ttk.Button(ctrl_bar, text="移除選取", command=self._remove_selected).pack(side="left", padx=3)

        ttk.Button(ctrl_bar, text="🧹 清除剩餘進度", command=self._clear_remaining_jobs).pack(side="left", padx=3)

        ttk.Button(ctrl_bar, text="清空佇列", command=self._clear_all).pack(side="left", padx=3)

        ttk.Button(ctrl_bar, text="重設為待處理", command=self._reset_jobs).pack(side="left", padx=3)



        self.stop_btn = ttk.Button(

            ctrl_bar,

            text="停止排程",

            command=self.app.stop_batch_queue,

            state="normal" if self.app._batch_running else "disabled",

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

            messagebox.showinfo(tr_log("提示"), tr_log("目前沒有未完成的剩餘排程項目。"), parent=self)

            return

        if not messagebox.askyesno(

            tr_log("清除剩餘進度"),

            tr_log(f"確定要清除 {len(rem)} 筆尚未完成／中斷的剩餘排程嗎？（已完成的紀錄會保留，誤按可按 Ctrl+Z 復原）"),

            parent=self,

        ):

            return

        self._push_undo()

        self.app.batch_jobs = [j for j in self.app.batch_jobs if j.status == "已完成"]

        self.app._on_batch_jobs_changed()

        self.app.log(tr_log(f"[批次排程] 已清除 {len(rem)} 筆剩餘未完成項目（按 Ctrl+Z 可復原）。"))



    def _clear_all(self) -> None:

        if self.app._batch_running:

            messagebox.showwarning(tr_log("提示"), tr_log("批次排程執行中，請先停止後再清空佇列。"), parent=self)

            return

        if not self.app.batch_jobs:

            return

        if messagebox.askyesno(tr_log("確認"), tr_log("確定要清空全部批次排程佇列嗎？（誤按可按 Ctrl+Z 復原）"), parent=self):

            self._push_undo()

            self.app.batch_jobs.clear()

            self.app._on_batch_jobs_changed()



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

        self.cal_info_var = tk.StringVar(value="請從左側選擇一位主播，或剪完幾支精華後將自動建立記憶。")

        self.meme_info_var = tk.StringVar(value="（尚無累積專屬梗詞）")



        self._build_ui()

        self._refresh_streamer_list(select_name=app._get_current_streamer_name())
        self.app._fit_dialog_to_content(self, min_w=740, max_w=1080, min_h=440, max_h=760)

        self.protocol("WM_DELETE_WINDOW", self._on_close)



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

        ttk.Button(lbtn, text="重置記憶", command=self._reset_current).pack(side="right")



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

        note_act = ttk.Frame(note_box)

        note_act.pack(fill="x", padx=6, pady=(0, 6))

        ttk.Button(note_act, text="儲存筆記", command=self._save_notes).pack(side="right")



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

        ttk.Button(pos_box, text="刪除選中正例", command=self._del_positive).pack(anchor="e", padx=6, pady=(0, 6))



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

        ttk.Button(neg_box, text="刪除選中負例", command=self._del_negative).pack(anchor="e", padx=6, pady=(0, 6))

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

        self._current_streamer = name

        self._render_profile(name)



    def _render_profile(self, name: str) -> None:

        self.pos_lb.delete(0, "end")

        self.neg_lb.delete(0, "end")

        self.notes_text.delete("1.0", "end")

        prof = self.app.streamer_memory.get_profile(name) if name else None

        if prof is None:

            self.cal_info_var.set(tr_log("目前尚無這位主播的學習紀錄（正常剪片、微調、刪掉不要的片段就會自動累積）。"))

            self.meme_info_var.set(tr_log("專屬梗詞：（尚無）"))

            return

        cal = self.app.streamer_memory.get_trim_calibration(name)

        if cal:

            ds, de, n = cal

            self.cal_info_var.set(

                tr_log(f"主播「{prof.name}」｜已累積 {n} 次剪裁微調 → AI 新切片段自動校準：起點 {ds:+.1f}s、終點 {de:+.1f}s")

            )

        else:

            self.cal_info_var.set(

                tr_log(f"主播「{prof.name}」｜已累積 {len(prof.trim_samples)}/3 次剪裁微調（滿 3 次即自動啟用起訖秒數校準）")

            )

        memes = self.app.streamer_memory.get_top_memes(name, limit=15, min_count=2)

        self.meme_info_var.set(tr_log("專屬梗詞：" + ("、".join(memes) if memes else "（累積更多保留精華後自動萃取）")))

        self.notes_text.insert("1.0", prof.custom_notes)

        for item in prof.positive_clips:

            dur = int(item.get("duration", 0) or 0)

            dur_s = f"[{dur}s] " if dur > 0 else ""

            self.pos_lb.insert("end", f"{dur_s}{item.get('title', '')}")

        for item in prof.negative_clips:

            self.neg_lb.insert("end", str(item.get("title", "")))



    def _add_streamer(self) -> None:

        dlg = tk.Toplevel(self)

        dlg.title(tr_text("新增主播記憶"))

        dlg.geometry("320x120")

        dlg.transient(self)

        dlg.grab_set()

        ttk.Label(dlg, text="請輸入主播名稱（例如：熙歌145、露恰可愛）：").pack(anchor="w", padx=12, pady=(12, 4))

        name_var = tk.StringVar(value=self.app._get_current_streamer_name())

        ent = ttk.Entry(dlg, textvariable=name_var)

        ent.pack(fill="x", padx=12, pady=(0, 10))

        ent.focus_set()



        def _ok() -> None:

            nm = name_var.get().strip()

            if not nm:

                return

            self.app.streamer_memory.set_custom_notes(nm, "")

            dlg.destroy()

            self._refresh_streamer_list(select_name=nm)



        ttk.Button(dlg, text="確定", command=_ok).pack(side="right", padx=12, pady=(0, 8))



    def _save_notes(self) -> None:

        if not self._current_streamer:

            return

        self.app.streamer_memory.set_custom_notes(self._current_streamer, self.notes_text.get("1.0", "end-1c"))

        messagebox.showinfo(tr_log("已儲存"), tr_log(f"已儲存「{self._current_streamer}」的專屬 AI 筆記！"), parent=self)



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

            tr_log("確認重置"),

            tr_log(f"確定要清除「{self._current_streamer}」的所有學習記憶（含手感校準、梗詞、正負例與筆記）嗎？（誤刪可按 Ctrl+Z 復原）"),

            parent=self,

        ):

            return

        self._push_undo()

        self.app.streamer_memory.reset_streamer(self._current_streamer)

        self._refresh_streamer_list()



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

        self.plugin_stream_mode_var = tk.StringVar(

            value=app.BRIDGE_STREAM_MODE_LABELS.get(app.bridge_stream_mode_var.get(), app.BRIDGE_STREAM_MODE_LABELS["full_analyze"])

        )

        self.plugin_quality_var = tk.StringVar(value=app.bridge_video_quality_var.get())

        self.auto_group_enabled_var = tk.BooleanVar(value=bool(app.auto_group_enabled_var.get()))

        self.auto_group_create_streamer_var = tk.BooleanVar(value=bool(app.auto_group_create_streamer_var.get()))

        self.auto_group_streamer_root_var = tk.StringVar(

            value=app.auto_group_streamer_root_var.get().strip() or "主播"

        )

        _cur_prio = app.auto_group_priority_var.get().strip() or "uploader_first"

        self.auto_group_priority_lbl_var = tk.StringVar(

            value=AUTO_GROUP_PRIORITY_KEY_TO_LABEL.get(

                _cur_prio,

                AUTO_GROUP_PRIORITY_KEY_TO_LABEL["uploader_first"],

            )

        )

        self.auto_group_hint_var = tk.StringVar(

            value=AUTO_GROUP_PRIORITY_HINTS.get(_cur_prio, AUTO_GROUP_PRIORITY_HINTS["uploader_first"])

        )

        self.exact_policy_lbl_var = tk.StringVar(

            value=SHEET_EXACT_POLICY_KEY_TO_LABEL.get(app.sheet_exact_policy_var.get(), "僅執行表格指定的區間")

        )

        self.approx_policy_lbl_var = tk.StringVar(

            value=SHEET_APPROX_POLICY_KEY_TO_LABEL.get(app.sheet_approx_policy_var.get(), "只用 AI 精準搜尋標記的時間點附近")

        )

        self.invalid_policy_lbl_var = tk.StringVar(

            value=SHEET_INVALID_POLICY_KEY_TO_LABEL.get(app.sheet_invalid_policy_var.get(), "自動改用 AI 全場搜尋")

        )

        self.mcp_enabled_var = tk.BooleanVar(value=bool(app.mcp_enabled_var.get()))

        self.mcp_transport_var = tk.StringVar(value=app.mcp_transport_var.get() or "http")

        self.mcp_endpoint_var = tk.StringVar(value=app.mcp_endpoint_var.get() or "http://127.0.0.1:8000/mcp")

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

        self._testing = False

        self._background_run_trace_id = self.app.background_run_var.trace_add(

            "write", self._sync_background_run_setting

        )



        self._build_ui()

        self.protocol("WM_DELETE_WINDOW", self._on_close)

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

        # 設定項目會隨功能增加；使用可捲動內容區，避免螢幕較小時下方設定被裁掉。

        body = ttk.Frame(self)

        body.pack(fill="both", expand=True)

        self._settings_canvas = tk.Canvas(body, highlightthickness=0, borderwidth=0)

        scrollbar = ttk.Scrollbar(body, orient="vertical", command=self._settings_canvas.yview)

        self._settings_canvas.configure(yscrollcommand=scrollbar.set)

        self._settings_canvas.pack(side="left", fill="both", expand=True)

        scrollbar.pack(side="right", fill="y")

        content = ttk.Frame(self._settings_canvas)

        self._settings_content = content

        self._settings_canvas_window = self._settings_canvas.create_window(

            (0, 0), window=content, anchor="nw"

        )

        content.bind(

            "<Configure>",

            lambda _event: self._settings_canvas.configure(

                scrollregion=self._settings_canvas.bbox("all")

            ),

        )

        self._settings_canvas.bind(

            "<Configure>",

            lambda event: self._settings_canvas.itemconfigure(

                self._settings_canvas_window, width=event.width

            ),

        )

        self.bind("<MouseWheel>", self._on_settings_mousewheel, add="+")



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



        ttk.Label(

            grp_frame,

            textvariable=self.auto_group_hint_var,

            foreground="#555",

            font=("Microsoft JhengHei UI", 8),

            wraplength=620,

            justify="left",

        ).pack(anchor="w", padx=10, pady=(0, 4))



        # 自動新增新主播子資料夾設定

        auto_new_row = ttk.Frame(grp_frame)

        auto_new_row.pack(fill="x", padx=10, pady=(2, 2))

        ttk.Checkbutton(

            auto_new_row,

            text="啟用自動新增新主播子資料夾（關閉則僅依個人設計的既有層級放入）",

            variable=self.auto_group_create_streamer_var,

        ).pack(side="left")



        root_row = ttk.Frame(grp_frame)

        root_row.pack(fill="x", padx=10, pady=(0, 6))

        ttk.Label(root_row, text="新主播自動放入母資料夾：").pack(side="left")

        _root_candidates = [format_vod_group_key(g) for g in self.app.vod_groups if g.get("name")]

        if "主播" not in _root_candidates:

            _root_candidates.insert(0, "主播")

        self.streamer_root_cb = ttk.Combobox(

            root_row,

            textvariable=self.auto_group_streamer_root_var,

            values=_root_candidates,

            width=44,

        )

        self.streamer_root_cb.pack(side="left", padx=(4, 8))

        ttk.Label(

            grp_frame,

            text="（例：選「主播」→ 遇見新主播自動建立「主播 / 新主播名」）",

            foreground="#555",

            font=("Microsoft JhengHei UI", 8),

        ).pack(anchor="w", padx=10, pady=(0, 6))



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

                vals = list(ENGINE_LABEL_TO_KEY.keys())

                self.tab1_asr_cb.configure(values=vals)

                if self.tab1_asr_engine_lbl_var.get() not in ENGINE_LABEL_TO_KEY:

                    self.tab1_asr_engine_lbl_var.set(ENGINE_KEY_TO_LABEL[ENGINE_AUTO])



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



        # 區塊 5：MCP 連線設定與測試

        mcp_frame = ttk.LabelFrame(content, text="5. MCP (Model Context Protocol) 連線設定與測試")

        mcp_frame.pack(fill="x", padx=12, pady=4)



        r_en = ttk.Frame(mcp_frame)

        r_en.pack(fill="x", padx=10, pady=(8, 4))

        ttk.Checkbutton(r_en, text="啟用 MCP 整合", variable=self.mcp_enabled_var).pack(side="left", padx=(0, 14))

        ttk.Label(r_en, text="傳輸方式：").pack(side="left")

        ttk.Radiobutton(

            r_en, text="HTTP / SSE 網址", value="http", variable=self.mcp_transport_var, command=self._on_transport_changed

        ).pack(side="left", padx=(2, 8))

        ttk.Radiobutton(

            r_en, text="Stdio 本機指令", value="stdio", variable=self.mcp_transport_var, command=self._on_transport_changed

        ).pack(side="left")



        r_ep = ttk.Frame(mcp_frame)

        r_ep.pack(fill="x", padx=10, pady=4)

        self.ep_lbl = ttk.Label(r_ep, text="伺服器網址：")

        self.ep_lbl.pack(side="left")

        ttk.Entry(r_ep, textvariable=self.mcp_endpoint_var).pack(side="left", fill="x", expand=True, padx=(4, 6))

        self.test_btn = ttk.Button(r_ep, text="🔌 確認連線", command=self._run_mcp_test)

        self.test_btn.pack(side="left")



        self.ep_hint_var = tk.StringVar()

        ttk.Label(mcp_frame, textvariable=self.ep_hint_var, foreground="#555", font=("Microsoft JhengHei UI", 8)).pack(

            anchor="w", padx=10, pady=(0, 6)

        )



        # 即時連線狀態燈＋工具列表預覽

        status_row = ttk.Frame(mcp_frame)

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



        self.tools_box = scrolledtext.ScrolledText(mcp_frame, height=5, state="disabled", font=("Consolas", 9))

        self.tools_box.pack(fill="both", expand=True, padx=10, pady=(2, 8))



        # 底部動作列

        btn_bar = ttk.Frame(self)

        self._settings_button_bar = btn_bar

        btn_bar.pack(fill="x", padx=12, pady=(4, 10))

        ttk.Button(btn_bar, text="✓ 儲存設定", command=self._save_and_close).pack(side="left")
        ttk.Button(btn_bar, text=t("env_check.open_btn"), command=self.app.open_env_check_dialog).pack(side="left", padx=(8, 0))

        ttk.Button(btn_bar, text="取消", command=self._on_close).pack(side="right")



        self._on_transport_changed()



    def _on_settings_mousewheel(self, event: tk.Event) -> str:

        self._settings_canvas.yview_scroll(int(-event.delta / 120), "units")

        return "break"



    def _on_background_run_changed(self) -> None:

        """背景運行是關閉主視窗時的核心行為，勾選後立即持久化。"""

        self.app.background_run_var.set(bool(self.background_run_var.get()))

        self.app._save_config()



    def _sync_background_run_setting(self, *_args: object) -> None:

        if self.winfo_exists():

            value = bool(self.app.background_run_var.get())

            if bool(self.background_run_var.get()) != value:

                self.background_run_var.set(value)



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

        self._testing = True

        self.test_btn.configure(state="disabled", text=tr_text("測試中..."))

        self.mcp_badge_lbl.configure(text=tr_text("● 正在測試 MCP 連線..."), bg="#fef3c7", fg="#92400e")

        self._set_tools_text("正在發送 MCP JSON-RPC initialize 與 tools/list 握手請求...\n")



        def _worker() -> None:

            res = test_mcp_connection(transport, endpoint, timeout_sec=6.0)



            def _done() -> None:

                self._testing = False

                if not self.winfo_exists():

                    return

                self.test_btn.configure(state="normal", text=tr_text("🔌 確認連線"))

                if res.ok:

                    self.mcp_badge_lbl.configure(text=f"● {res.message}", bg="#dcfce7", fg="#166534")

                    if res.tools:

                        lines = [f"伺服器：{res.server_name} {res.server_version}".strip(), f"可用工具（共 {len(res.tools)} 個）："]

                        lines.extend(f"  • {t}" for t in res.tools)

                        self._set_tools_text("\n".join(lines))

                    else:

                        self._set_tools_text(f"伺服器：{res.server_name} {res.server_version}\n（已通過 initialize 握手，未回傳工具列表）")

                    self.app.log(tr_log(f"[MCP 連線測試] ✅ {res.message}"))

                else:

                    self.mcp_badge_lbl.configure(text=tr_text("● 連線失敗"), bg="#fee2e2", fg="#991b1b")

                    self._set_tools_text(f"❌ {res.message}")

                    self.app.log(tr_log(f"[MCP 連線測試] ❌ {res.message}"))



            self.after(0, _done)



        threading.Thread(target=_worker, daemon=True).start()



    def _on_tab1_asr_engine_selected(self, _event: object = None) -> None:

        eng_key = ENGINE_LABEL_TO_KEY.get(self.tab1_asr_engine_lbl_var.get(), ENGINE_AUTO)

        if eng_key in COHERE_ENGINES and not self.app._is_cohere_variant_ready(eng_key):

            self.app._open_cohere_install_dialog(

                eng_key,

                parent=self,

                on_fallback_whisper=lambda: self.tab1_asr_engine_lbl_var.set(ENGINE_KEY_TO_LABEL[ENGINE_AUTO]),

            )



    def _on_priority_changed(self, _event: object = None) -> None:

        key = AUTO_GROUP_PRIORITY_LABEL_TO_KEY.get(self.auto_group_priority_lbl_var.get(), "uploader_first")

        self.auto_group_hint_var.set(AUTO_GROUP_PRIORITY_HINTS.get(key, AUTO_GROUP_PRIORITY_HINTS["uploader_first"]))



    def _open_group_manager(self) -> None:

        # 先同步策略讓管理視窗重算時套用最新優先級與自動新增設定

        self.app.auto_group_enabled_var.set(bool(self.auto_group_enabled_var.get()))

        self.app.auto_group_create_streamer_var.set(bool(self.auto_group_create_streamer_var.get()))

        self.app.auto_group_streamer_root_var.set(self.auto_group_streamer_root_var.get().strip() or "主播")

        self.app.auto_group_priority_var.set(

            AUTO_GROUP_PRIORITY_LABEL_TO_KEY.get(self.auto_group_priority_lbl_var.get(), "uploader_first")

        )

        VodGroupManagerDialog(self, self.app)



    def _reclassify_now(self) -> None:

        if not self.auto_group_enabled_var.get():

            messagebox.showinfo(tr_log("提示"), tr_log("請先勾選「啟用自動分類」，再執行重新分類。"), parent=self)

            return

        if not messagebox.askyesno(

            tr_log("確認重新分類"),

            tr_log("確定要依目前的「優先級策略」與「資料夾階層順序」，重新計算所有本機直播的群組分類嗎？\n"

            "（只會更新分類標籤，不會移動或刪除任何影片／切片檔案）"),

            parent=self,

        ):

            return

        self.app.auto_group_enabled_var.set(True)

        self.app.auto_group_create_streamer_var.set(bool(self.auto_group_create_streamer_var.get()))

        self.app.auto_group_streamer_root_var.set(self.auto_group_streamer_root_var.get().strip() or "主播")

        self.app.auto_group_priority_var.set(

            AUTO_GROUP_PRIORITY_LABEL_TO_KEY.get(self.auto_group_priority_lbl_var.get(), "uploader_first")

        )

        total, matched = self.app.reclassify_all_vod_groups()

        messagebox.showinfo(

            tr_log("重新分類完成"),

            tr_log(f"已依新優先級重新分類完成！\n共掃描 {total} 場本機直播，成功歸類 {matched} 場。"),

            parent=self,

        )



    def _save_and_close(self) -> None:

        from i18n import to_canonical_zh



        self.app.skip_download_confirm_var.set(not bool(self.show_confirm_var.get()))

        self.app.background_run_var.set(bool(self.background_run_var.get()))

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

            to_canonical_zh(self.auto_group_streamer_root_var.get().strip()) or "主播"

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

        self.app.mcp_enabled_var.set(bool(self.mcp_enabled_var.get()))

        self.app.mcp_transport_var.set(self.mcp_transport_var.get().strip() or "http")

        self.app.mcp_endpoint_var.set(self.mcp_endpoint_var.get().strip())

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

            f"格式錯誤：{self.invalid_policy_lbl_var.get()}｜MCP：{'啟用' if self.mcp_enabled_var.get() else '停用'}）")

        )

        self._on_close()



    def _on_close(self) -> None:

        if self._background_run_trace_id:

            try:

                self.app.background_run_var.trace_remove("write", self._background_run_trace_id)

            except Exception:

                pass

            self._background_run_trace_id = ""

        self.app._settings_window = None

        self.destroy()


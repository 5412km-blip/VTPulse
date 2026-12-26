"""ui_keyword_search.py - 全場關鍵字搜尋視窗"""



from __future__ import annotations



import threading
import copy
from i18n import tr_log, t

from i18n import tr_text
import time

import tkinter as tk
from ui_theme import enable_drag_multi_select



from bot import (

    download_vod_assets,

    extract_first_url,

    format_seconds,

)

from keyword_search import (

    SearchHit,

    search_vod_source,

)

from media_ops import (

    load_clips_from_mp4_batch,

    sanitize_filename,

    scan_local_vod_library,

)

from models import HighlightClip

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

    FASTER_WHISPER_MODELS,

    LANGUAGE_LABEL_TO_CODE,

    _resolve_asr_engine_key,

    _resolve_asr_lang_code,

    transcribe_media_to_segments,

    write_segments_to_srt,

)

from ui_trim_tk import (

    ClipTrimDialog,

)



class KeywordSearchWindow(tk.Toplevel):

    """跨影片內容（字幕／逐字稿）、觀眾留言（彈幕）與既有切片的快速關鍵字搜尋視窗"""



    def __init__(self, app: "ClipperApp") -> None:

        super().__init__(app)

        self.app = app

        self.title(tr_text("🔍 關鍵字秒搜（影片內容＋觀眾留言＋自動對應現有切片）"))

        sw = self.winfo_screenwidth()

        sh = self.winfo_screenheight()

        dw = min(max(1040, int(sw * 0.72)), max(860, sw - 50))

        dh = min(max(680, int(sh * 0.78)), max(560, sh - 70))

        dx = max(10, (sw - dw) // 2)

        dy = max(10, (sh - dh) // 2)

        self.geometry(f"{dw}x{dh}+{dx}+{dy}")

        self.minsize(820, 520)

        self.transient(app)



        self.query_var = tk.StringVar()

        self.scope_var = tk.StringVar(value="library")  # current | library | url

        self.url_var = tk.StringVar()

        self.chk_content_var = tk.BooleanVar(value=True)

        self.chk_chat_var = tk.BooleanVar(value=True)

        self.chk_clips_var = tk.BooleanVar(value=True)

        self.chk_only_with_clip_var = tk.BooleanVar(value=False)

        self.status_var = tk.StringVar(

            value="輸入關鍵字按 Enter 即可秒搜（空白＝AND 同時包含；|＝OR 任一包含；免載完整直播檔也能搜彈幕與字幕）"

        )

        self._hits: List[SearchHit] = []

        self._searching = False

        self._indexing_voice = False

        self._index_stop_evt = threading.Event()

        self._clip_meta_cache: dict[Path, Optional[HighlightClip]] = {}

        self._url_assets_cache: dict[str, dict[str, Any]] = {}



        # 若主畫面已載入一場直播，預設先選「目前直播」，否則預設搜「整個本機庫」

        if (app.video_var.get().strip() or app.chat_var.get().strip() or app.sub_var.get().strip()):

            self.scope_var.set("current")



        self._build_ui()

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.after(60, lambda: self.query_entry.focus_set())



    def _build_ui(self) -> None:

        # 頂部關鍵字搜尋列

        top = ttk.Frame(self)

        top.pack(fill="x", padx=12, pady=(10, 4))

        ttk.Label(top, text="關鍵字：").pack(side="left")

        self.query_entry = ttk.Entry(top, textvariable=self.query_var, font=("Microsoft JhengHei UI", 10))

        self.query_entry.pack(side="left", fill="x", expand=True, padx=(4, 6))

        self.query_entry.bind("<Return>", lambda _e: self.run_search())

        self.search_btn = ttk.Button(top, text="🔍 開始搜尋", command=self.run_search)

        self.search_btn.pack(side="left", padx=(0, 8))

        ttk.Label(top, text="暫用引擎：").pack(side="left")

        self.index_engine_cb = ttk.Combobox(

            top,

            textvariable=self.app.tab1_temp_asr_engine_lbl_var,

            values=list(ENGINE_LABEL_TO_KEY.keys()),

            state="readonly",

            width=26,

        )

        self.index_engine_cb.pack(side="left", padx=(2, 6))

        self.index_engine_cb.bind("<<ComboboxSelected>>", self._on_index_engine_selected)

        ttk.Label(top, text="暫用模型：").pack(side="left")

        self.index_model_cb = ttk.Combobox(

            top,

            textvariable=self.app.tab1_temp_whisper_model_var,

            values=FASTER_WHISPER_MODELS,

            state="readonly",

            width=12,

        )

        self.index_model_cb.pack(side="left", padx=(2, 6))

        self._sync_index_model_state()

        self.index_voice_btn = ttk.Button(

            top,

            text="🎙️ 為本場建立完整語音索引",

            command=self._toggle_build_full_voice_index,

        )

        self.index_voice_btn.pack(side="left")



        # 範圍與來源篩選列

        opt = ttk.Frame(self)

        opt.pack(fill="x", padx=12, pady=(2, 4))

        ttk.Label(opt, text="範圍：").pack(side="left")

        ttk.Radiobutton(opt, text="目前直播", value="current", variable=self.scope_var, command=self._toggle_url_row).pack(

            side="left", padx=(2, 6)

        )

        ttk.Radiobutton(

            opt, text="整個本機庫（含所有切片）", value="library", variable=self.scope_var, command=self._toggle_url_row

        ).pack(side="left", padx=(0, 6))

        ttk.Radiobutton(

            opt, text="⚡ 貼網址免載完整直播檔搜", value="url", variable=self.scope_var, command=self._toggle_url_row

        ).pack(side="left", padx=(0, 12))



        ttk.Separator(opt, orient="vertical").pack(side="left", fill="y", padx=6, pady=2)

        ttk.Checkbutton(opt, text="影片內容（字幕／逐字稿）", variable=self.chk_content_var).pack(side="left", padx=(2, 6))

        ttk.Checkbutton(opt, text="觀眾留言（彈幕）", variable=self.chk_chat_var).pack(side="left", padx=(0, 6))

        ttk.Checkbutton(opt, text="既有切片（標題／摘要）", variable=self.chk_clips_var).pack(side="left", padx=(0, 6))

        ttk.Checkbutton(opt, text="僅看已有對應切片", variable=self.chk_only_with_clip_var).pack(side="left")



        # 免載整片網址輸入列（僅在選擇「貼網址免載整片搜」時顯示）

        self.url_row = ttk.Frame(self)

        ttk.Label(self.url_row, text="直播網址（僅抓字幕＋彈幕，不載影片）：").pack(side="left")

        self.url_entry = ttk.Entry(self.url_row, textvariable=self.url_var)

        self.url_entry.pack(side="left", fill="x", expand=True, padx=(4, 0))

        self.url_entry.bind("<Return>", lambda _e: self.run_search())

        # 狀態列＋輕量語音建索引進度條（僅在建立語音索引時顯示，不佔閒置空間）

        status_row = ttk.Frame(self)
        status_row.pack(fill="x", padx=12, pady=(2, 4))
        self.status_lbl = ttk.Label(status_row, textvariable=self.status_var, foreground="#1a5fb4")
        self.status_lbl.pack(side="left", anchor="w", fill="x", expand=True)
        self.index_prog_var = tk.DoubleVar(value=0.0)
        self._index_prog_indet = False
        self.index_prog_bar = ttk.Progressbar(
            status_row,
            variable=self.index_prog_var,
            maximum=100.0,
            length=160,
            mode="determinate",
        )

        self._toggle_url_row()



        # 結果清單（支援多選與 Ctrl+A）

        tree_wrap = ttk.Frame(self)

        tree_wrap.pack(fill="both", expand=True, padx=12, pady=2)

        cols = ("idx", "src", "vod", "time", "author", "text", "clip")

        self.tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", selectmode="extended")
        enable_drag_multi_select(self.tree)

        self.tree.heading("idx", text="#")

        self.tree.heading("src", text="來源")

        self.tree.heading("vod", text="直播 / 資料夾")

        self.tree.heading("time", text="時間")

        self.tree.heading("author", text="發言者")

        self.tree.heading("text", text="命中內容")

        self.tree.heading("clip", text="對應既有切片")



        self.tree.column("idx", width=40, anchor="center", stretch=False)

        self.tree.column("src", width=78, anchor="center", stretch=False)

        self.tree.column("vod", width=180, anchor="w")

        self.tree.column("time", width=72, anchor="center", stretch=False)

        self.tree.column("author", width=95, anchor="w", stretch=False)

        self.tree.column("text", width=360, anchor="w")

        self.tree.column("clip", width=185, anchor="w")



        sb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview)

        self.tree.configure(yscrollcommand=sb.set)

        self.tree.pack(side="left", fill="both", expand=True)

        sb.pack(side="right", fill="y")

        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        self.tree.bind("<Double-1>", lambda _e: self._on_double_click())

        self.tree.bind("<Button-3>", self._on_right_click)

        self.tree.bind("<Control-c>", lambda _e: (self._copy_selected_hits("all"), "break")[1])

        self.tree.bind("<Control-C>", lambda _e: (self._copy_selected_hits("all"), "break")[1])

        self.tree.bind("<Control-a>", lambda _e: (self.tree.selection_set(self.tree.get_children()), "break")[1])

        self.tree.bind("<Control-A>", lambda _e: (self.tree.selection_set(self.tree.get_children()), "break")[1])



        # 選中項目完整文字檢視區（支援左鍵／右鍵按住拖曳反白選字再 Ctrl+C，或右鍵點選複製）

        detail_frame = ttk.LabelFrame(

            self,

            text="選中項目完整文字（可用左鍵或右鍵按住拖曳選取任意文字再按 Ctrl+C，或直接右鍵複製）",

        )

        detail_frame.pack(fill="x", padx=12, pady=(4, 2))

        self.detail_text = tk.Text(

            detail_frame,

            height=3,

            wrap="word",

            font=("Microsoft JhengHei UI", 9),

            bg="#f8fafc",

            fg="#111827",

            relief="flat",

            padx=6,

            pady=4,

        )

        self.detail_text.pack(fill="x", expand=True, padx=4, pady=3)

        self.detail_text.configure(state="disabled")

        self._rdrag_anchor: Optional[str] = None

        self._rdrag_start_xy: tuple[int, int] = (0, 0)

        self._rdrag_active: bool = False

        self.detail_text.bind("<ButtonPress-3>", self._on_detail_rpress)

        self.detail_text.bind("<B3-Motion>", self._on_detail_rmotion)

        self.detail_text.bind("<ButtonRelease-3>", self._on_detail_rrelease)

        self.detail_text.bind("<Control-c>", self._copy_detail_selection)

        self.detail_text.bind("<Control-C>", self._copy_detail_selection)



        # 底部操作列

        act = ttk.Frame(self)

        act.pack(fill="x", padx=12, pady=(6, 10))

        self.btn_play_clip = ttk.Button(act, text="▶ 播放對應切片", command=self._play_matched_clips)

        self.btn_play_clip.pack(side="left", padx=(0, 6))

        self.btn_open_clip_dir = ttk.Button(act, text="📂 開啟切片資料夾", command=self._open_matched_clip_folder)

        self.btn_open_clip_dir.pack(side="left", padx=(0, 6))

        self.btn_add_clip = ttk.Button(act, text="＋ 加入候選精華清單", command=self._add_selected_to_clips)

        self.btn_add_clip.pack(side="left", padx=(0, 6))

        self.btn_jump_trim = ttk.Button(act, text="▶ 跳至試聽與剪裁", command=self._jump_to_trim)

        self.btn_jump_trim.pack(side="left", padx=(0, 6))

        self.btn_copy_sel = ttk.Button(act, text="📋 複製選中", command=lambda: self._copy_selected_hits("all"))

        self.btn_copy_sel.pack(side="left", padx=(0, 6))

        ttk.Label(act, text="（雙擊跳轉定位｜右鍵或 Ctrl+C 可複製時間／發言者／內容）", foreground="#555").pack(side="right")

        self._sync_search_buttons()



    def _toggle_url_row(self) -> None:

        if self.scope_var.get() == "url":

            self.url_row.pack(fill="x", padx=12, pady=(0, 4), before=self.status_lbl)

        else:

            self.url_row.pack_forget()



    def _load_clip_meta_cached(self, clip_files: Sequence[Path]) -> List[tuple[Path, Optional[HighlightClip]]]:

        uncached = [cf for cf in clip_files if cf not in self._clip_meta_cache]

        if uncached:

            for cf, meta in load_clips_from_mp4_batch(uncached):

                self._clip_meta_cache[cf] = meta

        return [(cf, self._clip_meta_cache.get(cf)) for cf in clip_files]



    def _collect_sub_files(self, folder: Optional[Path], explicit_sub: Optional[Path] = None) -> List[Path]:

        found: List[Path] = []

        if explicit_sub and explicit_sub.is_file():

            found.append(explicit_sub)

        if folder and folder.is_dir():

            for pat in ("*.vtt", "*.srt"):

                for p in sorted(folder.glob(pat)):

                    if p not in found:

                        found.append(p)

        return found



    def run_search(self) -> None:

        if self._searching:

            return

        query = self.query_var.get().strip()

        if not query:

            messagebox.showinfo(tr_log("提示"), tr_log("請先輸入要搜尋的關鍵字。"), parent=self)

            return

        scope = self.scope_var.get()

        url_input = extract_first_url(self.url_var.get().strip()) if scope == "url" else ""

        if scope == "url" and not url_input:

            messagebox.showwarning(tr_log("提示"), tr_log("請先貼上要搜尋的直播網址！"), parent=self)

            return



        self._searching = True

        self.search_btn.configure(state="disabled")

        self.status_var.set(tr_log("正在搜尋中..." if scope != "url" else "正在免載完整直播檔抓取字幕與彈幕（僅數 MB）..."))



        s_content = bool(self.chk_content_var.get())

        s_chat = bool(self.chk_chat_var.get())

        s_clips = bool(self.chk_clips_var.get())

        only_clip = bool(self.chk_only_with_clip_var.get())

        t0 = time.perf_counter()

        # 主執行緒預先快照所有 Tkinter 變數，避免背景執行緒直接讀寫 Tk 變數
        snap_clips_base = Path(self.app.out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))
        snap_video_str = self.app.video_var.get().strip()
        snap_chat_str = self.app.chat_var.get().strip()
        snap_sub_str = self.app.sub_var.get().strip()
        snap_vod_title = self.app.vod_title_var.get().strip()
        snap_target_clip_dir = self.app._get_target_clip_dir()

        def _worker() -> None:

            all_hits: List[SearchHit] = []

            total_found = 0

            err_msg = ""

            try:

                downloads_dir = Path(__file__).resolve().parent / "downloads"

                clips_base = snap_clips_base

                tr_cache = dict(self.app.transcript_cache)



                if scope == "url":

                    cached = self._url_assets_cache.get(url_input)

                    if not cached:

                        browser = self.app._get_selected_browser()

                        assets = download_vod_assets(

                            url=url_input,

                            output_dir=downloads_dir,

                            cookies_from_browser=browser or None,

                            download_video=False,

                            download_chat=True,

                            log=self.app.log,

                        )

                        chat_p = assets.get("chat")

                        sub_p = assets.get("subtitle")

                        folder = (chat_p.parent if chat_p else (sub_p.parent if sub_p else None))

                        title_lbl = folder.name if folder else url_input

                        c_dir = clips_base / title_lbl if folder else clips_base

                        c_files = sorted(c_dir.glob("*.mp4")) if c_dir.is_dir() else []

                        cached = {

                            "title": title_lbl,

                            "folder": folder,

                            "chat": chat_p,

                            "sub": sub_p,

                            "clip_dir": c_dir,

                            "clip_files": c_files,

                        }

                        self._url_assets_cache[url_input] = cached

                    subs = self._collect_sub_files(cached["folder"], cached["sub"])

                    hits, cnt = search_vod_source(

                        query=query,

                        vod_title=cached["title"],

                        video_path=None,

                        chat_path=cached["chat"],

                        sub_paths=subs,

                        clip_files=cached["clip_files"],

                        clip_dir=cached["clip_dir"],

                        vod_url=url_input,

                        transcript_cache=tr_cache,

                        clip_meta_loader=self._load_clip_meta_cached,

                        search_content=s_content,

                        search_chat=s_chat,

                        search_clips=s_clips,

                        only_with_clip=only_clip,

                    )

                    all_hits.extend(hits)

                    total_found += cnt



                elif scope == "current":

                    v_str = snap_video_str

                    c_str = snap_chat_str

                    s_str = snap_sub_str

                    vp = Path(v_str) if v_str and Path(v_str).is_file() else None

                    cp = Path(c_str) if c_str and Path(c_str).is_file() else None

                    sp = Path(s_str) if s_str and Path(s_str).is_file() else None

                    ref_dir = vp.parent if vp else (cp.parent if cp else (sp.parent if sp else None))

                    subs = self._collect_sub_files(ref_dir, sp)

                    c_dir = snap_target_clip_dir

                    c_files = sorted(c_dir.glob("*.mp4")) if c_dir.is_dir() else []

                    vod_title = snap_vod_title or (ref_dir.name if ref_dir else "目前直播")

                    hits, cnt = search_vod_source(

                        query=query,

                        vod_title=vod_title,

                        video_path=vp,

                        chat_path=cp,

                        sub_paths=subs,

                        clip_files=c_files,

                        clip_dir=c_dir,

                        vod_url=self.app._get_current_vod_source_url(),

                        transcript_cache=tr_cache,

                        clip_meta_loader=self._load_clip_meta_cached,

                        search_content=s_content,

                        search_chat=s_chat,

                        search_clips=s_clips,

                        only_with_clip=only_clip,

                    )

                    all_hits.extend(hits)

                    total_found += cnt



                else:

                    # 整個本機庫（downloads/ 所有舊直播 + clips/ 所有切片）

                    entries = scan_local_vod_library(

                        downloads_dir,

                        clips_base,

                        external_records=self.app.external_vod_records,

                        entry_overrides=self.app.vod_library_overrides,

                    )

                    remaining = 800

                    for entry in entries:

                        ref_dir = (

                            entry.video_path.parent

                            if entry.video_path

                            else (entry.chat_path.parent if entry.chat_path else None)

                        )

                        subs = self._collect_sub_files(ref_dir)

                        hits, cnt = search_vod_source(

                            query=query,

                            vod_title=entry.title,

                            video_path=entry.video_path,

                            chat_path=entry.chat_path,

                            sub_paths=subs,

                            clip_files=entry.clip_files,

                            clip_dir=entry.clip_dir,

                            vod_url=entry.source_url,

                            transcript_cache=tr_cache,

                            clip_meta_loader=self._load_clip_meta_cached,

                            search_content=s_content,

                            search_chat=s_chat,

                            search_clips=s_clips,

                            only_with_clip=only_clip,

                            max_hits=max(0, remaining),

                        )

                        all_hits.extend(hits)

                        total_found += cnt

                        remaining = max(0, 800 - len(all_hits))

            except Exception as exc:

                err_msg = str(exc)



            elapsed = time.perf_counter() - t0



            def _apply() -> None:

                self._searching = False

                if not self.winfo_exists():

                    return

                self.search_btn.configure(state="normal")

                if err_msg:

                    self.status_var.set(tr_log(f"搜尋失敗：{err_msg}"))

                    messagebox.showerror(tr_log("搜尋錯誤"), err_msg, parent=self)

                    return

                self._hits = all_hits

                for item in self.tree.get_children():

                    self.tree.delete(item)

                with_clip_cnt = 0

                for idx, h in enumerate(all_hits):

                    if h.matched_clip_path:

                        with_clip_cnt += 1

                    self.tree.insert(

                        "",

                        "end",

                        iid=str(idx),

                        values=(

                            f"{idx + 1:02d}",

                            h.source_type,

                            h.vod_title,

                            format_seconds(int(h.time_sec)),

                            h.author,

                            h.text,

                            h.matched_clip_label or "（尚未切出）",

                        ),

                    )

                if total_found == 0:

                    self.status_var.set(tr_log(f"找不到符合「{query}」的內容（耗時 {elapsed:.2f}s）"))

                else:

                    extra = f"，顯示前 {len(all_hits)} 筆" if total_found > len(all_hits) else ""

                    self.status_var.set(

                        tr_log(f"共命中 {total_found} 筆（其中 {with_clip_cnt} 筆已有對應切片{extra}，耗時 {elapsed:.2f}s）")

                    )

                self._sync_search_buttons()



            self.after(0, _apply)



        threading.Thread(target=_worker, daemon=True).start()



    def _get_selected_hits(self) -> List[SearchHit]:

        sel = self.tree.selection()

        out: List[SearchHit] = []

        for iid in sel:

            try:

                idx = int(iid)

            except ValueError:

                continue

            if 0 <= idx < len(self._hits):

                out.append(self._hits[idx])

        return out



    def _on_double_click(self) -> None:

        hits = self._get_selected_hits()

        if not hits:

            return

        first = hits[0]

        if first.matched_clip_path and first.matched_clip_path.is_file():
            self.app._open_local_file(first.matched_clip_path)
            return
        self._jump_to_trim()



    def _play_matched_clips(self) -> None:

        hits = self._get_selected_hits()

        clips = list(dict.fromkeys(h.matched_clip_path for h in hits if h.matched_clip_path and h.matched_clip_path.is_file()))

        if not clips:

            messagebox.showinfo(tr_log("提示"), tr_log("所選項目目前尚無對應的已切出切片，可點「＋ 加入候選精華清單」切出。"), parent=self)

            return

        if len(clips) > 5:

            if not messagebox.askyesno(tr_log("確認批次播放"), tr_log(f"已選取 {len(clips)} 支切片，確定全部開啟播放嗎？"), parent=self):

                return

        for cp in clips:

            self.app._open_local_file(cp)



    def _open_matched_clip_folder(self) -> None:

        hits = self._get_selected_hits()

        if not hits:

            messagebox.showinfo(tr_log("提示"), tr_log("請先點選至少一筆搜尋結果。"), parent=self)

            return

        first = hits[0]

        if first.matched_clip_path and first.matched_clip_path.is_file():

            self.app._action_open_in_folder(first.matched_clip_path)

        elif first.clip_dir and first.clip_dir.is_dir():

            self.app._action_open_in_folder(first.clip_dir)

        else:

            messagebox.showinfo(tr_log("提示"), tr_log("此場直播尚未建立切片資料夾。"), parent=self)



    def _ensure_hit_vod_loaded(self, hit: SearchHit) -> None:

        """確保主畫面已對準該筆命中結果所屬的直播（本機原片或雲端直切網址）"""

        if hit.video_path and hit.video_path.is_file():

            if self.app.video_var.get().strip() != str(hit.video_path):

                self.app.video_var.set(str(hit.video_path))

                self.app._auto_fill_companion_assets(hit.video_path)

                self.app._cloud_cut_active = False

        elif hit.vod_url:

            self.app._current_vod_url = hit.vod_url

            self.app._cloud_cut_active = True

            self.app.cloud_cut_mode_var.set(True)

            if hit.vod_title:

                self.app.vod_title_var.set(hit.vod_title)

                self.app._current_vod_folder = sanitize_filename(hit.vod_title)



    def _add_selected_to_clips(self) -> int:

        hits = self._get_selected_hits()

        if not hits:

            messagebox.showinfo(tr_log("提示"), tr_log("請先在搜尋結果中選取一或多筆項目。"), parent=self)

            return -1

        last_idx = -1
        skipped = 0
        added = 0
        undo_pushed = False
        for hit in hits:
            self.app._activate_keyword_hit_context(hit)
            clip = self._make_keyword_clip(hit)
            duplicate = self.app._find_duplicate_candidate(clip)
            if duplicate is not None:
                last_idx = duplicate
                skipped += 1
                continue
            if not undo_pushed:
                self.app._push_clip_undo()
                undo_pushed = True
            self.app.clips.append(clip)
            last_idx = len(self.app.clips) - 1
            added += 1
            self.app._refresh_clip_tree()
        if last_idx >= 0:
            self.app.clip_tree.selection_set(str(last_idx))
            self.app._selected_clip_idx = last_idx
            self.app._redraw_overview_timeline()
            self.app._save_clips_draft()
            if len(hits) == 1 and skipped:
                self.app.log(t("keyword_search.duplicate_notice"))
            else:
                self.app.log(t("keyword_search.add_summary", added=added, skipped=skipped))
        return last_idx

    @staticmethod
    def _make_keyword_clip(hit: SearchHit) -> HighlightClip:
        start = round(max(0.0, hit.time_sec - 20.0), 1)
        end = round(hit.time_sec + 25.0, 1)
        title = sanitize_filename(hit.text[:28]) or f"搜尋命中_{format_seconds(int(hit.time_sec))}"
        return HighlightClip(
            is_highlight=True, start_time=start, end_time=end, title=title,
            reason=f"關鍵字命中（{hit.source_type}）：{hit.text[:80]}",
            peak_sec=int(hit.time_sec), selected=True,
            keyword_anchor=float(hit.time_sec), keyword_text=hit.text,
        )



    def _sync_search_buttons(self) -> None:

        """依目前搜尋結果選取狀態與本機原片有無，自動反灰鎖定不可用按鈕"""

        if not hasattr(self, "btn_play_clip"):

            return

        hits = self._get_selected_hits()

        has_sel = bool(hits)

        first = hits[0] if hits else None

        has_clip = any(h.matched_clip_path and h.matched_clip_path.is_file() for h in hits)

        has_clip_dir = bool(

            first

            and (

                (first.matched_clip_path and first.matched_clip_path.is_file())

                or (first.clip_dir and first.clip_dir.is_dir())

            )

        )

        has_video = bool(first and first.video_path and first.video_path.is_file())

        can_preview = bool(has_video or (first and first.vod_url))

        can_index = self._indexing_voice or (self._resolve_target_video_for_index() is not None)

        self.btn_play_clip.configure(state="normal" if has_clip else "disabled")

        self.btn_open_clip_dir.configure(state="normal" if has_clip_dir else "disabled")

        self.btn_add_clip.configure(state="normal" if has_sel else "disabled")

        self.btn_jump_trim.configure(state="normal" if can_preview else "disabled")

        self.btn_copy_sel.configure(state="normal" if has_sel else "disabled")

        if hasattr(self, "index_voice_btn"):

            self.index_voice_btn.configure(state="normal" if can_index else "disabled")



    def _on_tree_select(self, _event: object = None) -> None:

        hits = self._get_selected_hits()

        self.detail_text.configure(state="normal")

        self.detail_text.delete("1.0", "end")

        if hits:

            lines = [

                f"時間：{format_seconds(int(h.time_sec))}　｜　發言者：{h.author}\n內容：{h.text}"

                for h in hits[:5]

            ]

            self.detail_text.insert("1.0", "\n---\n".join(lines))

        self.detail_text.configure(state="disabled")

        self._sync_search_buttons()



    def _on_detail_rpress(self, event: tk.Event) -> str:

        self.detail_text.focus_set()

        self._rdrag_anchor = self.detail_text.index(f"@{event.x},{event.y}")

        self._rdrag_start_xy = (event.x, event.y)

        self._rdrag_active = False

        return "break"



    def _on_detail_rmotion(self, event: tk.Event) -> str:

        if not self._rdrag_anchor:

            return "break"

        dx = abs(event.x - self._rdrag_start_xy[0])

        dy = abs(event.y - self._rdrag_start_xy[1])

        if not self._rdrag_active and (dx + dy) < 4:

            return "break"

        self._rdrag_active = True

        cur = self.detail_text.index(f"@{event.x},{event.y}")

        self.detail_text.tag_remove("sel", "1.0", "end")

        if self.detail_text.compare(self._rdrag_anchor, "<=", cur):

            self.detail_text.tag_add("sel", self._rdrag_anchor, cur)

        else:

            self.detail_text.tag_add("sel", cur, self._rdrag_anchor)

        return "break"



    def _on_detail_rrelease(self, event: tk.Event) -> str:

        was_drag = self._rdrag_active

        self._rdrag_anchor = None

        self._rdrag_active = False

        if was_drag:

            return "break"

        # 未拖曳＝單純右鍵點擊，彈出複製選單

        menu = tk.Menu(self, tearoff=0)

        has_sel = bool(self.detail_text.tag_ranges("sel"))

        menu.add_command(

            label=tr_text("📋 複製選取文字　Ctrl+C"),

            command=self._copy_detail_selection,

            state="normal" if has_sel else "disabled",

        )

        menu.add_command(label=tr_text("📋 複製全部顯示內容"), command=self._copy_detail_all)

        menu.add_separator()

        menu.add_command(label=tr_text("📋 僅複製時間"), command=lambda: self._copy_selected_hits("time"))

        menu.add_command(label=tr_text("📋 僅複製發言者"), command=lambda: self._copy_selected_hits("author"))

        menu.add_command(label=tr_text("📋 僅複製命中內容"), command=lambda: self._copy_selected_hits("text"))

        try:

            menu.tk_popup(event.x_root, event.y_root)

        finally:

            menu.grab_release()

        return "break"



    def _copy_detail_selection(self, _event: object = None) -> str:

        try:

            if self.detail_text.tag_ranges("sel"):

                txt = self.detail_text.get("sel.first", "sel.last")

                if txt:

                    self.clipboard_clear()

                    self.clipboard_append(txt)

                    self.update_idletasks()

                    self.status_var.set(tr_log("✅ 已複製選取文字至剪貼簿"))

                    return "break"

        except Exception:

            pass

        self._copy_selected_hits("all")

        return "break"



    def _copy_detail_all(self) -> None:

        txt = self.detail_text.get("1.0", "end-1c").strip()

        if not txt:

            return

        try:

            self.clipboard_clear()

            self.clipboard_append(txt)

            self.update_idletasks()

            self.status_var.set(tr_log("✅ 已複製完整檢視內容至剪貼簿"))

        except Exception:

            pass



    def _copy_selected_hits(self, mode: str = "all") -> None:

        """複製選中的搜尋結果至剪貼簿（mode: all | time | author | text）"""

        hits = self._get_selected_hits()

        if not hits:

            messagebox.showinfo(tr_log("提示"), tr_log("請先點選至少一筆搜尋結果。"), parent=self)

            return

        lines: List[str] = []

        for h in hits:

            ts_str = format_seconds(int(h.time_sec))

            if mode == "time":

                lines.append(ts_str)

            elif mode == "author":

                lines.append(h.author)

            elif mode == "text":

                lines.append(h.text)

            else:

                lines.append(f"[{ts_str}] {h.author}：{h.text}")

        payload = "\n".join(lines)

        try:

            self.clipboard_clear()

            self.clipboard_append(payload)

            self.update_idletasks()

            mode_lbl = {"time": "時間", "author": "發言者", "text": "命中內容"}.get(mode, "完整內容")

            self.status_var.set(tr_log(f"✅ 已複製 {len(hits)} 筆{mode_lbl}至剪貼簿"))

        except Exception as exc:

            messagebox.showwarning(tr_log("複製失敗"), tr_log(f"無法寫入系統剪貼簿：{exc}"), parent=self)



    def _on_right_click(self, event: tk.Event) -> None:

        row = self.tree.identify_row(event.y)

        if not row:

            return

        cur_sel = self.tree.selection()

        if row not in cur_sel:

            self.tree.selection_set(row)

        hits = self._get_selected_hits()

        if not hits:

            return

        suffix = f"（已選 {len(hits)} 筆）" if len(hits) > 1 else ""

        menu = tk.Menu(self, tearoff=0)

        menu.add_command(label=tr_text(f"📋 複製整列（時間 / 發言者 / 命中內容）{suffix}　Ctrl+C"), command=lambda: self._copy_selected_hits("all"))

        menu.add_command(label=tr_text(f"📋 僅複製時間{suffix}"), command=lambda: self._copy_selected_hits("time"))

        menu.add_command(label=tr_text(f"📋 僅複製發言者{suffix}"), command=lambda: self._copy_selected_hits("author"))

        menu.add_command(label=tr_text(f"📋 僅複製命中內容{suffix}"), command=lambda: self._copy_selected_hits("text"))

        menu.add_separator()

        menu.add_command(label=tr_text("▶ 跳至試聽與剪裁（定位於此秒數）"), command=self._jump_to_trim)

        menu.add_command(label=tr_text(f"＋ 加入候選精華清單{suffix}"), command=self._add_selected_to_clips)

        menu.add_command(label=tr_text("▶ 播放對應切片"), command=self._play_matched_clips)

        try:

            menu.tk_popup(event.x_root, event.y_root)

        finally:

            menu.grab_release()



    def _jump_to_trim(self) -> None:

        hits = self._get_selected_hits()

        if not hits:

            messagebox.showinfo(tr_log("提示"), tr_log("請先點選一筆搜尋結果。"), parent=self)

            return

        hit = hits[0]
        clip = self._make_keyword_clip(hit)
        hit_key = (
            hit.video_path.stem if hit.video_path and hit.video_path.parent.name.lower() == "downloads"
            else (hit.video_path.parent.name if hit.video_path else sanitize_filename(hit.vod_title or ""))
        )
        current_key = self.app._get_current_draft_key()
        same_context = bool(hit_key and current_key and hit_key.casefold() == current_key.casefold())
        target_clips = self.app.clips if same_context else self.app._load_clips_draft_for_key(hit_key)
        duplicate_idx = self.app._find_duplicate_in_candidates(target_clips, clip)
        commit_idx = duplicate_idx if same_context else None
        if duplicate_idx is not None:
            clip = copy.deepcopy(target_clips[duplicate_idx])
            clip.keyword_anchor = float(hit.time_sec)
            clip.keyword_text = hit.text

        def commit_preview(updated: HighlightClip) -> None:
            self.app._activate_keyword_hit_context(hit)
            self.app._commit_keyword_candidate(updated, preferred_idx=commit_idx)

        local_path = hit.video_path if hit.video_path and hit.video_path.is_file() else None
        video_exts = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".ts", ".flv", ".avi", ".mpg", ".mpeg", ".m2ts"}
        if local_path and local_path.suffix.lower() in video_exts:
            if hasattr(self.app, "open_local_trim_preview"):
                self.app.open_local_trim_preview(
                    -1, local_path, initial_playhead_sec=hit.time_sec,
                    clip_override=clip, on_apply=commit_preview, prefer_qt=True,
                )
            elif not self.app._launch_qt_trim_dialog(
                -1, local_path, initial_playhead_sec=hit.time_sec,
                clip_override=clip, on_apply=commit_preview,
            ):
                ClipTrimDialog(
                    self.app, -1, initial_playhead_sec=hit.time_sec,
                    clip_override=clip, on_apply=commit_preview, video_path=local_path,
                )
        elif hit.vod_url:
            self.app._open_cloud_clip_trim_dialog(
                -1, hit.vod_url, open_browser_now=True,
                pending_clip=clip, on_apply=commit_preview,
            )
        elif local_path and local_path.is_file():
            if hasattr(self.app, "open_local_trim_preview"):
                self.app.open_local_trim_preview(
                    -1, local_path, initial_playhead_sec=hit.time_sec,
                    clip_override=clip, on_apply=commit_preview, prefer_qt=False,
                )
            else:
                ClipTrimDialog(
                    self.app, -1, initial_playhead_sec=hit.time_sec,
                    clip_override=clip, on_apply=commit_preview, video_path=local_path,
                )
        else:
            messagebox.showwarning(tr_log("提示"), tr_log("找不到可預覽的本機素材或來源網址。"), parent=self)



    def _resolve_target_video_for_index(self) -> Optional[Path]:

        """取得要建立完整語音索引的本機原片（優先取選中列所屬原片，否則取主畫面已載入原片）"""

        hits = self._get_selected_hits()

        if hits and hits[0].video_path and hits[0].video_path.is_file():

            return hits[0].video_path

        v_str = self.app.video_var.get().strip()

        if v_str and Path(v_str).is_file():

            return Path(v_str)

        return None



    def _sync_index_model_state(self) -> None:

        """依關鍵字秒搜選用的暫用引擎，自動反灰鎖定不適用的 Whisper 暫用模型欄"""

        eng_key = _resolve_asr_engine_key(self.app.tab1_temp_asr_engine_lbl_var.get())

        use_w_model = eng_key in (ENGINE_AUTO, "faster_whisper", "openai_whisper")

        if hasattr(self, "index_model_cb"):

            self.index_model_cb.configure(state="readonly" if use_w_model else "disabled")



    def _on_index_engine_selected(self, _event: object = None) -> None:

        eng_key = _resolve_asr_engine_key(self.app.tab1_temp_asr_engine_lbl_var.get())

        self._sync_index_model_state()

        if eng_key in COHERE_ENGINES and not self.app._is_cohere_variant_ready(eng_key):

            self.app._open_cohere_install_dialog(

                eng_key,

                parent=self,

                on_fallback_whisper=lambda: (

                    self.app.tab1_temp_asr_engine_lbl_var.set(tr_text(ENGINE_KEY_TO_LABEL[ENGINE_AUTO])),

                    self._sync_index_model_state(),

                ),

            )

        self._sync_index_model_state()



    def _toggle_build_full_voice_index(self) -> None:

        """一鍵為目前直播建立全片 Whisper SRT 完整語音索引（完成後自動納入秒搜並立即重搜）"""

        if self._indexing_voice:

            self._index_stop_evt.set()

            self.status_var.set(tr_log("正在停止建立完整語音索引..."))

            return



        video_p = self._resolve_target_video_for_index()

        if video_p is None:

            messagebox.showinfo(

                tr_log("提示"),

                tr_log("請先在主畫面載入一場已有本機原片的直播（或在搜尋結果點選一筆有原片的項目），\n"

                "再點「🎙️ 為本場建立完整語音索引」。"),

                parent=self,

            )

            return



        out_srt = video_p.with_suffix(".srt")

        if out_srt.is_file() and out_srt.stat().st_size > 20:

            if not messagebox.askyesno(

                tr_log("已存在完整字幕檔"),

                tr_log(f"此資料夾已存在字幕檔：\n{out_srt.name}\n\n"

                "關鍵字秒搜已會自動讀取該字幕檔；確定要重新跑一次 Whisper 覆蓋重建嗎？"),

                parent=self,

            ):

                return



        engine_lbl = self.app.tab1_temp_asr_engine_lbl_var.get()

        engine_key = _resolve_asr_engine_key(engine_lbl)

        model_size = self.app.tab1_temp_whisper_model_var.get().strip() or "small"

        lang_code = _resolve_asr_lang_code(self.app.srt_lang_lbl_var.get())

        ggml_cli = self.app.srt_ggml_cli_var.get().strip()

        ggml_model = self.app.srt_ggml_model_var.get().strip()

        use_glossary = bool(self.app.srt_use_glossary_var.get())

        self._indexing_voice = True

        self._index_stop_evt.clear()

        self.index_voice_btn.configure(text=tr_text("⏹ 停止建立索引"))

        self.status_var.set(tr_log(f"🎙️ 正在為「{video_p.stem[:30]}」建立完整語音索引（準備中）..."))
        if hasattr(self, "index_prog_bar"):
            self.index_prog_var.set(0.0)
            self._index_prog_indet = False
            self.index_prog_bar.configure(mode="determinate")
            if not self.index_prog_bar.winfo_manager():
                self.index_prog_bar.pack(side="right", padx=(8, 0))



        def _worker() -> None:

            err_msg = ""

            seg_cnt = 0

            t0 = time.perf_counter()

            try:

                init_prompt = ""

                if use_glossary:

                    sel_groups = self.app._select_glossary_for_context(

                        title=video_p.stem,

                        uploader=video_p.parent.name if video_p.parent else "",

                        filename=video_p.name,

                        log=self.app.log,

                    )

                    init_prompt = self.app._build_whisper_initial_prompt(

                        lang_code=lang_code,

                        selected_groups=sel_groups,

                        title_override=video_p.stem,

                        uploader_override="",

                    )



                def _pcb(p_val: float, st_msg: str) -> None:

                    def _upd() -> None:

                        if not self.winfo_exists():
                            return
                        bar = getattr(self, "index_prog_bar", None)
                        if p_val < 0.0:
                            if bar is not None and not getattr(self, "_index_prog_indet", False):
                                bar.configure(mode="indeterminate")
                                bar.start(12)
                                self._index_prog_indet = True
                            self.status_var.set(tr_log(f"🎙️ 建立完整語音索引：{st_msg}"))
                        else:
                            v = max(0.0, min(100.0, float(p_val)))
                            if bar is not None and getattr(self, "_index_prog_indet", False):
                                bar.stop()
                                bar.configure(mode="determinate")
                                self._index_prog_indet = False
                            if hasattr(self, "index_prog_var"):
                                self.index_prog_var.set(v)
                            self.status_var.set(tr_log(f"🎙️ 建立完整語音索引（{v:.0f}%）：{st_msg}"))

                    self.after(0, _upd)



                segs = transcribe_media_to_segments(

                    video_p,

                    engine=engine_key,

                    model_size=model_size,

                    ggml_cli_path=ggml_cli,

                    ggml_model_path=ggml_model,

                    language=lang_code,

                    initial_prompt=init_prompt,

                    cancel_event=self._index_stop_evt,

                    log=self.app.log,

                    progress_cb=_pcb,

                )

                if not segs:

                    raise RuntimeError(tr_log("Whisper 未辨識出任何語音內容。"))

                write_segments_to_srt(segs, out_srt, to_traditional=True, target_script="zh-TW")

                seg_cnt = len(segs)

            except Exception as exc:

                err_msg = str(exc)



            dt = time.perf_counter() - t0



            def _done() -> None:

                self._indexing_voice = False

                if not self.winfo_exists():

                    return

                bar = getattr(self, "index_prog_bar", None)
                if bar is not None:
                    if getattr(self, "_index_prog_indet", False):
                        bar.stop()
                        self._index_prog_indet = False
                    bar.configure(mode="determinate")
                    self.index_prog_var.set(0.0)
                    bar.pack_forget()
                self.index_voice_btn.configure(text=tr_text("🎙️ 為本場建立完整語音索引"))

                if self._index_stop_evt.is_set():

                    self.status_var.set(tr_log("已中止建立完整語音索引。"))

                    return

                if err_msg:

                    self.status_var.set(tr_log(f"建立語音索引失敗：{err_msg}"))

                    messagebox.showerror(tr_log("建立語音索引失敗"), err_msg, parent=self)

                    return

                self.app.log(tr_log(f"[關鍵字秒搜] ✅ 已建立完整語音索引：{out_srt.name}（共 {seg_cnt} 句，耗時 {dt:.1f}s）"))

                self.status_var.set(tr_log(f"✅ 完整語音索引建立完成（{seg_cnt} 句，耗時 {dt:.1f}s），全片皆可秒搜！"))

                if self.query_var.get().strip():

                    self.run_search()



            self.after(0, _done)



        threading.Thread(target=_worker, daemon=True).start()



    def _on_close(self) -> None:

        self._index_stop_evt.set()

        self.app._search_window = None

        self.destroy()


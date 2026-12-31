"""ui_sheet_batch.py - 表單／Google 試算表批次排程視窗"""

from __future__ import annotations

import json
import re
from i18n import apply_i18n_to_widget_tree, get_language, t, to_canonical_zh, tr_log, tr_text
import threading
import time
import tkinter as tk
from ui_theme import enable_drag_multi_select

from bot import (
    DownloadCancelToken,
    DownloadCancelledError,
    HotspotCluster,
    download_generic_video,
    download_missing_vod_assets,
    download_vod_assets,
    extract_video_id,
    find_existing_downloaded_vod,
    format_range_prefix,
    format_seconds,
    parse_multi_time_ranges,
    sanitize_download_title,
)
from media_ops import scan_local_vod_library
from models import (
    BATCH_PRESET_CURRENT,
    LocalVodEntry,
    SONG_SPLIT_MODES,
    format_clip_export_title,
    resolve_clip_subfolder,
)
from nle_export import build_clip_comment
from pathlib import Path
from sheet_sync import (
    OFFICIAL_SHEET_TEMPLATE_COPY_URL,
    SAMPLE_APPS_SCRIPT_WEBHOOK,
    SheetTaskRow,
    build_timestamp_jump_url,
    classify_sheet_timeline,
    create_sample_sheet_csv,
    create_sample_sheet_xlsx,
    export_official_template_xlsx,
    export_rows_to_csv,
    extract_first_start_sec,
    is_apps_script_webhook_url,
    is_review_skipped,
    load_rows_from_file,
    load_rows_from_google_sheet,
    load_sheet_profiles,
    load_sheet_state,
    open_official_sheet_template_copy,
    parse_sheet_timeline_to_clips,
    push_rows_to_webhook,
    save_sheet_profiles,
    save_sheet_state,
    test_sheet_connection,
)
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
)

_SHEET_OUTPUT_MODES: List[tuple[str, bool, bool]] = [
    ("免載原片：僅找時間軸（不切片）", True, True),
    ("免載原片：找時間軸＋雲端切片", True, False),
    ("載整場原片：找時間軸＋本機切片", False, False),
    ("載整場原片：僅找時間軸（不切片）", False, True),
]
_SHEET_OUTPUT_MODE_MAP: Dict[str, tuple[bool, bool]] = {
    lbl: (cloud, tl_only) for lbl, cloud, tl_only in _SHEET_OUTPUT_MODES
}

# 狀態欄與模式欄「整詞精確語系 Key 對照表」（嚴禁拆字拼接）
SHEET_STATUS_KEY_MAP: Dict[str, str] = {
    "待處理": "sheet.status_pending",
    "排隊中": "sheet.status_queued",
    "執行中...": "sheet.status_running",
    "執行中": "sheet.st_running",
    "下載素材中": "sheet.status_dl_assets",
    "下載素材中...": "sheet.status_dl_assets_dots",
    "背景下載中...": "sheet.status_bg_dl_dots",
    "掃描熱點中...": "sheet.status_scanning_dots",
    "AI 分析中...": "sheet.status_ai_dots",
    "無損切片中...": "sheet.status_cutting_dots",
    "已完成": "sheet.status_completed",
    "完成": "sheet.st_done",
    "已略過": "sheet.status_skipped",
    "已取消": "sheet.status_cancelled",
    "無熱點": "sheet.status_no_hotspot",
    "無精華": "sheet.status_no_highlight",
    "時間軸錯誤": "sheet.status_timeline_err",
    "失敗": "sheet.status_failed",
    "已暫停(可改模式續跑)": "sheet.status_paused",
    "上次中斷(待續)": "sheet.status_interrupted",
    "已修改(待回寫)": "sheet.status_modified",
    "檔案庫已有原片": "sheet.status_lib_vod",
    "已登記": "sheet.status_logged",
    "已切出": "sheet.status_clipped",
    "已同步篩選": "sheet.status_filter_synced",
    "解析中": "sheet.st_parsing",
    "補抓純音訊": "sheet.st_audio_fb",
    "分析中": "sheet.st_analyzing",
    "回寫中": "sheet.st_pushing",
}

SHEET_MODE_KEY_MAP: Dict[str, str] = {
    "AI找精華": "sheet.mode_ai_find",
    "AI 找精華": "sheet.mode_ai_find",
    "AI 精華": "sheet.mode_ai_find",
    "AI自動備援": "sheet.mode_ai_fallback",
    "AI 自動備援": "sheet.mode_ai_fallback",
    "指定時間軸": "sheet.mode_exact",
    "指定時間軸+AI": "sheet.mode_exact_plus_ai",
    "AI精準搜時間點": "sheet.mode_approx_only",
    "AI時間點+全場": "sheet.mode_approx_all",
    "背景下載(免載原片)": "sheet.mode_bg_cloud",
    "背景下載素材": "sheet.mode_bg_full",
    "已登記精華": "sheet.mode_logged_clip",
    "僅拆歌曲": "sheet.mode_songs_only",
    "歌曲 ＋ 雜談精華": "sheet.mode_songs_both",
    "一般精華（不拆歌）": "sheet.mode_standard",
    "拆歌": "sheet.mode_song_split",
}

_LIB_CLIPS_STATUS_RE = re.compile(r"^檔案庫已有切片\s*\((\d+)支\)$")


def translate_sheet_status(raw_status: str) -> str:
    """將表格批次狀態欄值精準轉譯為目前語系整詞（禁止拆字拼接）。"""
    s = str(raw_status or "").strip()
    if not s:
        return ""
    key = SHEET_STATUS_KEY_MAP.get(s)
    if key:
        return t(key)
    m_clip = _LIB_CLIPS_STATUS_RE.match(s)
    if m_clip:
        return t("sheet.status_lib_clips", n=m_clip.group(1))
    # 英文常見簡寫相容
    low = s.lower()
    if low in ("done", "ok"):
        return t("sheet.status_completed")
    return tr_text(s)


def translate_sheet_mode(raw_mode: str) -> str:
    """將表格批次模式欄值精準轉譯為目前語系整詞（禁止拆字拼接）。"""
    s = str(raw_mode or "").strip()
    if not s:
        return ""
    key = SHEET_MODE_KEY_MAP.get(s)
    if key:
        return t(key)
    return tr_text(s)


def compute_sheet_batch_progress(batch_done: int, batch_total: int, row_sub_pct: float = 0.0) -> float:
    """將單場內部階段子進度（0~100%）折算至整體批次進度百分比（0~100%）。"""
    total = max(1, int(batch_total))
    done = max(0, int(batch_done))
    sub = max(0.0, min(100.0, float(row_sub_pct)))
    return min(100.0, max(0.0, ((done + sub / 100.0) / float(total)) * 100.0))


_CORE_TREE_COLS: tuple[str, ...] = ("idx", "status", "stream", "range", "group", "mode")
_RESULT_TREE_COLS: tuple[str, ...] = ("review", "preview", "summary", "output")
_ALL_TREE_COLS: tuple[str, ...] = _CORE_TREE_COLS + _RESULT_TREE_COLS


class SheetBatchWindow(tk.Toplevel):
    """本機 Excel/CSV 與 Google 試算表批次下載＋自動登記時間軸視窗"""

    def __init__(self, app: "ClipperApp") -> None:
        super().__init__(app)
        self.app = app
        self.title(tr_text("📊 表格批次下載與時間軸自動登記（Excel / CSV / Google 試算表）"))
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        dw = min(max(1080, int(sw * 0.74)), max(900, sw - 50))
        dh = min(max(700, int(sh * 0.80)), max(580, sh - 70))
        dx = max(10, (sw - dw) // 2)
        dy = max(10, (sh - dh) // 2)
        self.geometry(f"{dw}x{dh}+{dx}+{dy}")
        self.minsize(760, 520)
        # 不設 transient(app)，讓表格視窗可獨立最小化或在背景執行，完全不擋主畫面分析修正

        self._rows: List[SheetTaskRow] = []
        self._rows_lock = threading.RLock()
        self._running = False
        self._stop_evt = threading.Event()
        self._dl_cancel_token: Optional[DownloadCancelToken] = None
        self._last_export_path: Optional[Path] = None
        self._state_path: Path = Path(__file__).resolve().parent / "sheet_batch_state.json"
        self._profiles_path: Path = Path(__file__).resolve().parent / "sheet_profiles.json"
        self._profiles: List[Dict[str, Any]] = []
        self._active_profile_id: str = ""
        self._suppress_profile_save: bool = False
        self._last_lib_sync_ts: float = 0.0
        self._batch_start_ts: float = 0.0
        self._heartbeat_stage: str = ""
        self._heartbeat_job: Optional[str] = None
        self._batch_total: int = 0
        self._batch_done: int = 0
        self._row_sub_pct: float = 0.0
        self._overall_pct: float = 0.0
        self._active_row_idx: Optional[int] = None
        self._undo_stack: List[List[Dict[str, Any]]] = []

        self.profile_var = tk.StringVar(value="")
        self.gsheet_url_var = tk.StringVar(value=app.sheet_google_url_var.get())
        self.webhook_url_var = tk.StringVar(value=app.sheet_webhook_url_var.get())
        self.webhook_secret_var = tk.StringVar(value="")
        self.skip_done_var = tk.BooleanVar(value=True)
        self.bg_download_only_var = tk.BooleanVar(value=False)
        self.ai_cloud_cut_var = tk.BooleanVar(value=bool(app.cloud_cut_mode_var.get()))
        self.ai_timeline_only_var = tk.BooleanVar(value=False)
        self.show_result_cols_var = tk.BooleanVar(value=False)
        self.output_mode_var = tk.StringVar(value="")
        self._sync_output_mode_var_from_flags()
        self._song_split_unlocked: bool = False
        self.song_split_mode_var = tk.StringVar(value=tr_text("🔒 一般精華（拆歌已鎖定）"))
        self.busy_progress_var = tk.DoubleVar(value=0.0)
        self.status_var = tk.StringVar(
            value="可切換已記住的表單，或匯入新表單（自動記住各表單網址與下載設定）；關掉視窗也會繼續在背景執行"
        )

        self._build_ui()
        self._init_profiles_and_state()
        self.bind("<FocusIn>", self._on_window_focus_in)
        self.bind("<Control-z>", self._undo_rows)
        self.bind("<Control-Z>", self._undo_rows)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def refresh_i18n(self) -> None:
        """語系切換或重新喚起視窗時，同步刷新視窗標題、下拉選單、動態按鈕與表格內所有狀態／模式文字。"""
        if not self.winfo_exists():
            return
        try:
            self.title(tr_text("📊 表格批次下載與時間軸自動登記（Excel / CSV / Google 試算表）"))
        except Exception:
            pass
        try:
            apply_i18n_to_widget_tree(self)
        except Exception:
            pass
        try:
            self._refresh_profile_combo()
        except Exception:
            pass
        try:
            self._sync_output_mode_var_from_flags()
        except Exception:
            pass
        try:
            self._refresh_song_split_lock_ui()
        except Exception:
            pass
        try:
            self._update_selection_btn_label()
        except Exception:
            pass
        try:
            self._refresh_tree_headings()
        except Exception:
            pass
        try:
            if hasattr(self, "show_result_cols_chk"):
                self.show_result_cols_chk.configure(text=t("sheet.toggle_result_cols"))
        except Exception:
            pass
        try:
            if hasattr(self, "template_menu_btn"):
                self.template_menu_btn.configure(text=t("sheet.template_tools_btn"))
                self._rebuild_template_menu()
        except Exception:
            pass
        try:
            self._refresh_tree()
        except Exception:
            pass

    def _build_ui(self) -> None:
        # 1. 來源匯入與多表單設定檔切換區
        src_frame = ttk.LabelFrame(self, text="1. 表單設定檔與來源匯入（自動記住每張表單的網址、Webhook 與下載模式）")
        src_frame.pack(fill="x", padx=10, pady=(8, 4))

        r0 = ttk.Frame(src_frame)
        r0.pack(fill="x", padx=8, pady=(6, 4))
        ttk.Label(r0, text="已記住的表單：").pack(side="left")
        self.profile_combo = ttk.Combobox(r0, textvariable=self.profile_var, state="readonly", width=36)
        self.profile_combo.pack(side="left", fill="x", expand=True, padx=(4, 6))
        self.profile_combo.bind("<<ComboboxSelected>>", self._on_profile_selected)
        ttk.Button(r0, text="💾 記住 / 改名", command=self._save_or_rename_profile_dialog).pack(side="left", padx=(0, 5))
        ttk.Button(r0, text="🗑 刪除此表單", command=self._delete_active_profile).pack(side="left")

        r1 = ttk.Frame(src_frame)
        r1.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Button(r1, text="📂 匯入本機表格 (.csv / .xlsx)", command=self._import_local_file).pack(side="left", padx=(0, 6))
        self.template_menu_btn = ttk.Menubutton(
            r1,
            text=t("sheet.template_tools_btn"),
            direction="below",
        )
        self.template_menu = tk.Menu(self.template_menu_btn, tearoff=0)
        self.template_menu_btn.configure(menu=self.template_menu)
        self._rebuild_template_menu()
        self.template_menu_btn.pack(side="left", padx=(0, 8))
        ttk.Label(r1, text="Google 試算表網址：").pack(side="left")
        ttk.Entry(r1, textvariable=self.gsheet_url_var).pack(side="left", fill="x", expand=True, padx=(4, 6))
        ttk.Button(r1, text="🌐 讀取線上表格", command=self._import_google_sheet).pack(side="left")

        # 2. 執行與回寫設定（背景執行為預設行為；勾選變更時自動記住到目前表單設定檔）
        r2 = ttk.Frame(src_frame)
        r2.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Checkbutton(
            r2, text="略過已完成列", variable=self.skip_done_var, command=self._on_profile_option_changed
        ).pack(side="left", padx=(0, 10))
        ttk.Label(r2, text="產出模式：").pack(side="left", padx=(0, 2))
        output_mode_cb = ttk.Combobox(
            r2,
            textvariable=self.output_mode_var,
            values=[lbl for lbl, _c, _t in _SHEET_OUTPUT_MODES],
            state="readonly",
            width=30,
        )
        output_mode_cb.pack(side="left", padx=(0, 10))
        output_mode_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_output_mode_selected())
        ttk.Label(r2, text="拆歌：").pack(side="left", padx=(0, 2))
        self.sheet_song_cb = ttk.Combobox(
            r2,
            textvariable=self.song_split_mode_var,
            values=[BATCH_PRESET_CURRENT] + list(SONG_SPLIT_MODES),
            state="disabled",
            width=23,
        )
        self.sheet_song_cb.pack(side="left")
        self.sheet_song_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_profile_option_changed())
        self.song_split_lock_btn = ttk.Button(
            r2,
            text=tr_text("🔓 解鎖拆歌"),
            command=self._toggle_song_split_lock,
            style="Compact.TButton",
        )
        self.song_split_lock_btn.pack(side="left", padx=(6, 0), pady=0)
        self.song_split_unlock_hint = ttk.Label(
            r2,
            text="",
            foreground="#b45309",
            font=("Microsoft JhengHei UI", 8, "bold"),
        )
        ttk.Button(r2, text="⚙ 偏好設定", command=self.app.open_settings_dialog).pack(side="right")

        r3 = ttk.Frame(src_frame)
        r3.pack(fill="x", padx=8, pady=(0, 6))
        ttk.Label(r3, text="線上回寫 Webhook（選填）：").pack(side="left")
        wh_entry = ttk.Entry(r3, textvariable=self.webhook_url_var)
        wh_entry.pack(side="left", fill="x", expand=True, padx=(4, 6))
        wh_entry.bind("<FocusOut>", lambda _e: self._on_profile_option_changed())
        ttk.Label(r3, text="密鑰：").pack(side="left")
        wh_sec_entry = ttk.Entry(r3, textvariable=self.webhook_secret_var, width=12, show="*")
        wh_sec_entry.pack(side="left", padx=(2, 6))
        wh_sec_entry.bind("<FocusOut>", lambda _e: self._on_profile_option_changed())
        ttk.Button(r3, text="📋 複製回寫腳本", command=self._copy_apps_script).pack(side="left", padx=(0, 6))
        self.test_conn_btn = ttk.Button(
            r3,
            text=t("sheet.test_connection_btn"),
            command=self._test_sheet_connection_now,
        )
        self.test_conn_btn.pack(side="left")

        status_bar = ttk.Frame(self)
        status_bar.pack(fill="x", padx=12, pady=(2, 2))
        self.busy_bar = ttk.Progressbar(
            status_bar,
            mode="determinate",
            maximum=100.0,
            variable=self.busy_progress_var,
            length=150,
        )
        self.busy_bar.pack(side="left", padx=(0, 8))
        ttk.Label(status_bar, textvariable=self.status_var, foreground="#1a5fb4").pack(side="left", fill="x", expand=True)

        # 4. 底部動作列（優先以 side="bottom" 釘選於視窗底部，確保 800x600 低解析度永不被裁切）
        act = ttk.Frame(self)
        act.pack(side="bottom", fill="x", padx=10, pady=(4, 8))
        self.start_sel_btn = ttk.Button(act, text="★ 執行選中項目 (0)", command=lambda: self._start_batch(selected_only=True))
        self.start_sel_btn.pack(side="left", padx=(0, 5))
        self.start_all_btn = ttk.Button(act, text="▶ 執行全部", command=lambda: self._start_batch(selected_only=False))
        self.start_all_btn.pack(side="left", padx=(0, 5))
        self.stop_btn = ttk.Button(act, text="⏸ 暫停", command=self._stop_batch, state="disabled")
        self.stop_btn.pack(side="left", padx=(0, 6))
        ttk.Button(act, text="🧹 清除剩餘進度", command=self._clear_remaining_progress).pack(side="left", padx=(0, 6))
        ttk.Button(act, text="移除選取", command=self._remove_selected_rows).pack(side="left")
        ttk.Button(act, text="💾 匯出 CSV", command=self._export_csv_dialog).pack(side="right", padx=(5, 0))
        self.push_wh_btn = ttk.Button(act, text="☁️ 回寫線上試算表", command=self._push_webhook_now)
        self.push_wh_btn.pack(side="right", padx=(5, 0))

        # 3.5 即時執行日誌（釘選於底部動作列上方，讓使用者一眼確認目前進度，不用猜是否卡住）
        live_box = ttk.LabelFrame(self, text="即時執行進度日誌（顯示下載 / 掃描 / Whisper / AI / 切片即時訊息）")
        live_box.pack(side="bottom", fill="x", padx=10, pady=(0, 4))
        self.live_log_text = scrolledtext.ScrolledText(
            live_box,
            height=3,
            font=("Consolas", 8),
            bg="#111827",
            fg="#e5e7eb",
            state="disabled",
            wrap="word",
        )
        self.live_log_text.pack(fill="x", padx=6, pady=4)

        # 3. 任務與時間軸登記預覽表格
        list_frame = ttk.LabelFrame(
            self,
            text="2. 批次任務與時間軸登記清單（雙擊處理好的列直接進主畫面；右鍵可編輯詳情；Ctrl/Shift 多選）",
        )
        list_frame.pack(side="top", fill="both", expand=True, padx=10, pady=4)

        # 狀態顏色圖例列
        legend = ttk.Frame(list_frame)
        legend.pack(fill="x", padx=6, pady=(4, 0))
        ttk.Label(legend, text="狀態色塊：", foreground="#555", font=("Microsoft JhengHei UI", 8)).pack(side="left", padx=(0, 4))
        for lbl_txt, bg_c, fg_c in (
            ("檔案庫已有切片 / 已切出", "#d1fae5", "#065f46"),
            ("已修改(待回寫)", "#ffedd5", "#9a3412"),
            ("檔案庫已有原片", "#dbeafe", "#1e40af"),
            ("已登記精華", "#ede9fe", "#4c1d95"),
            ("執行中 / 上次未轉完", "#fef3c7", "#92400e"),
            ("排隊中", "#cffafe", "#155e75"),
            ("錯誤 / 失敗", "#fee2e2", "#991b1b"),
            ("尚未處理", "#ffffff", "#374151"),
        ):
            swatch = tk.Label(
                legend,
                text=f" {lbl_txt} ",
                bg=bg_c,
                fg=fg_c,
                font=("Microsoft JhengHei UI", 8),
                relief="solid",
                bd=1,
            )
            setattr(swatch, "_vtp_keep_colors", True)
            swatch.pack(side="left", padx=3)

        tree_ctrl = ttk.Frame(list_frame)
        tree_ctrl.pack(fill="x", padx=6, pady=(3, 0))
        self.show_result_cols_chk = ttk.Checkbutton(
            tree_ctrl,
            text=t("sheet.toggle_result_cols"),
            variable=self.show_result_cols_var,
            command=self._apply_tree_columns,
        )
        self.show_result_cols_chk.pack(side="left")
        ttk.Button(
            tree_ctrl,
            text="🔄 重新比對檔案庫",
            command=lambda: self.resync_library_status(manual=True),
        ).pack(side="right")

        tree_wrap = ttk.Frame(list_frame)
        tree_wrap.pack(fill="both", expand=True, padx=6, pady=6)
        tree_wrap.columnconfigure(0, weight=1)
        tree_wrap.rowconfigure(0, weight=1)

        self.tree = ttk.Treeview(tree_wrap, columns=_ALL_TREE_COLS, show="headings", selectmode="extended")
        enable_drag_multi_select(self.tree)
        self._refresh_tree_headings()

        self.tree.column("idx", width=36, anchor="center", stretch=False)
        self.tree.column("status", width=112, anchor="center", stretch=False)
        self.tree.column("stream", width=210, anchor="w")
        self.tree.column("range", width=172, anchor="center", stretch=False)
        self.tree.column("group", width=142, anchor="center", stretch=False)
        self.tree.column("mode", width=96, anchor="center", stretch=False)
        self.tree.column("review", width=116, anchor="center", stretch=False)
        self.tree.column("preview", width=180, anchor="w")
        self.tree.column("summary", width=210, anchor="w")
        self.tree.column("output", width=190, anchor="w")
        self._apply_tree_columns()

        self.tree.tag_configure("st_done", background="#d1fae5", foreground="#065f46")
        self.tree.tag_configure("st_dirty", background="#ffedd5", foreground="#9a3412")
        self.tree.tag_configure("st_vod", background="#dbeafe", foreground="#1e40af")
        self.tree.tag_configure("st_reg", background="#ede9fe", foreground="#4c1d95")
        self.tree.tag_configure("st_run", background="#fef3c7", foreground="#92400e")
        self.tree.tag_configure("st_queue", background="#cffafe", foreground="#155e75")
        self.tree.tag_configure("st_err", background="#fee2e2", foreground="#991b1b")
        self.tree.tag_configure("st_skip", background="#f3f4f6", foreground="#4b5563")

        sb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview)
        xsb = ttk.Scrollbar(tree_wrap, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=sb.set, xscrollcommand=xsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_selection_btn_label())
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        self.tree.bind("<Button-3>", self._on_tree_right_click)
        self.tree.bind("<Control-a>", lambda _e: (self.tree.selection_set(self.tree.get_children()), self._update_selection_btn_label(), "break")[2])
        self.tree.bind("<Control-A>", lambda _e: (self.tree.selection_set(self.tree.get_children()), self._update_selection_btn_label(), "break")[2])
        self.tree.bind("<Delete>", lambda _e: self._remove_selected_rows())
        self.tree.bind("<BackSpace>", lambda _e: self._remove_selected_rows())

    def _sync_output_mode_var_from_flags(self) -> None:
        cloud = bool(self.ai_cloud_cut_var.get())
        tl_only = bool(self.ai_timeline_only_var.get())
        for lbl, c_flag, t_flag in _SHEET_OUTPUT_MODES:
            if c_flag == cloud and t_flag == tl_only:
                self.output_mode_var.set(lbl)
                return
        self.output_mode_var.set(_SHEET_OUTPUT_MODES[0][0])

    def _on_output_mode_selected(self) -> None:
        from i18n import to_canonical_zh
        pair = _SHEET_OUTPUT_MODE_MAP.get(to_canonical_zh(self.output_mode_var.get().strip()))
        if pair is not None:
            self.ai_cloud_cut_var.set(pair[0])
            self.ai_timeline_only_var.set(pair[1])
        self._on_profile_option_changed()

    def _persist_profiles(self) -> None:
        save_sheet_profiles(
            {"active_id": self._active_profile_id, "profiles": self._profiles},
            self._profiles_path,
        )

    def _get_active_profile(self) -> Optional[Dict[str, Any]]:
        for p in self._profiles:
            if p.get("id") == self._active_profile_id:
                return p
        return None

    @staticmethod
    def _normalize_row_url_key(url: str) -> str:
        """正規化來源網址供重跑冪等性比對（優先取影片 ID，否則去除尾端斜線與空白）。"""
        raw = str(url or "").strip()
        if not raw:
            return ""
        vid = extract_video_id(raw)
        if vid:
            return f"vid:{vid.lower()}"
        return raw.rstrip("/").lower()

    def _replace_logged_clip_rows_for_url(self, source_url: str, new_clip_rows: List[SheetTaskRow]) -> None:
        """持鎖清除同來源網址既有的「已登記精華」子列再附加新子列，確保同列重跑冪等且執行緒安全。"""
        target_key = self._normalize_row_url_key(source_url)
        with self._rows_lock:
            if target_key:
                self._rows = [
                    r for r in self._rows
                    if not (r.mode == "已登記精華" and self._normalize_row_url_key(r.url) == target_key)
                ]
            for nr in new_clip_rows:
                nr.row_index = len(self._rows) + 2
                self._rows.append(nr)

    def _profile_display_label(self, p: Dict[str, Any]) -> str:
        name = str(p.get("name") or t("sheet.profile_unnamed")).strip()
        stype = t("sheet.profile_src_local") if p.get("source_type") == "local" else t("sheet.profile_src_google")
        cnt = len(p.get("rows") or [])
        return t("sheet.profile_label_fmt", stype=stype, name=name, cnt=cnt)

    def _refresh_profile_combo(self) -> None:
        labels = [self._profile_display_label(p) for p in self._profiles]
        self.profile_combo.configure(values=labels)
        cur_idx = -1
        for i, p in enumerate(self._profiles):
            if p.get("id") == self._active_profile_id:
                cur_idx = i
                break
        if 0 <= cur_idx < len(labels):
            self.profile_var.set(labels[cur_idx])
        elif labels:
            self._active_profile_id = str(self._profiles[0].get("id") or "")
            self.profile_var.set(labels[0])
        else:
            self.profile_var.set(t("sheet.profile_empty_hint"))

    def _sync_active_profile(self, *, save_rows: bool = True) -> None:
        if self._suppress_profile_save:
            return
        prof = self._get_active_profile()
        if prof is None:
            url = self.gsheet_url_var.get().strip()
            if not url and not self._rows:
                return
            pid = f"prof_{int(time.time() * 1000)}"
            prof = {
                "id": pid,
                "name": "預設表單",
                "source_type": "google" if url.lower().startswith("http") else "local",
                "source_url": url,
            }
            self._profiles.append(prof)
            self._active_profile_id = pid
        if prof.get("source_type") != "local":
            prof["source_url"] = self.gsheet_url_var.get().strip()
        prof["webhook_url"] = self.webhook_url_var.get().strip()
        prof["webhook_secret"] = self.webhook_secret_var.get().strip()
        prof["skip_done"] = bool(self.skip_done_var.get())
        prof["bg_download_only"] = bool(self.bg_download_only_var.get())
        prof["ai_cloud_cut"] = bool(self.ai_cloud_cut_var.get())
        prof["ai_timeline_only"] = bool(self.ai_timeline_only_var.get())
        cur_song_mode = (
            to_canonical_zh(self.song_split_mode_var.get().strip())
            if getattr(self, "_song_split_unlocked", False)
            else "一般精華（不拆歌）"
        )
        prof["song_split_mode"] = cur_song_mode if cur_song_mode in ([BATCH_PRESET_CURRENT] + list(SONG_SPLIT_MODES)) else "一般精華（不拆歌）"
        if save_rows:
            with self._rows_lock:
                prof["rows"] = [r.to_dict() for r in self._rows]
        self._persist_profiles()
        self._refresh_profile_combo()

    def _on_profile_option_changed(self) -> None:
        self._sync_active_profile(save_rows=False)
        self._save_urls_to_config()

    def _register_or_update_profile(
        self,
        *,
        source_type: str,
        source_url: str,
        default_name: str,
        rows: List[SheetTaskRow],
    ) -> None:
        norm_src = (source_url or "").strip()
        found: Optional[Dict[str, Any]] = None
        for p in self._profiles:
            if norm_src and str(p.get("source_url") or "").strip() == norm_src:
                found = p
                break
        if found is None:
            pid = f"prof_{int(time.time() * 1000)}"
            found = {
                "id": pid,
                "name": default_name.strip() or "未命名表單",
                "source_type": source_type,
                "source_url": norm_src,
                "webhook_url": self.webhook_url_var.get().strip(),
                "webhook_secret": self.webhook_secret_var.get().strip(),
                "skip_done": bool(self.skip_done_var.get()),
                "bg_download_only": bool(self.bg_download_only_var.get()),
                "ai_cloud_cut": bool(self.ai_cloud_cut_var.get()),
                "ai_timeline_only": bool(self.ai_timeline_only_var.get()),
                "song_split_mode": (
                    to_canonical_zh(self.song_split_mode_var.get().strip())
                    if getattr(self, "_song_split_unlocked", False)
                    else "一般精華（不拆歌）"
                ),
                "rows": [r.to_dict() for r in rows],
            }
            self._profiles.append(found)
        else:
            found["source_type"] = source_type
            found["rows"] = [r.to_dict() for r in rows]
            if self.webhook_url_var.get().strip():
                found["webhook_url"] = self.webhook_url_var.get().strip()
            if self.webhook_secret_var.get().strip():
                found["webhook_secret"] = self.webhook_secret_var.get().strip()
        self._active_profile_id = str(found["id"])
        self._persist_profiles()
        self._refresh_profile_combo()

    def _apply_profile_to_ui(self, prof: Dict[str, Any]) -> None:
        self._suppress_profile_save = True
        try:
            self._active_profile_id = str(prof.get("id") or "")
            if prof.get("source_type") != "local":
                self.gsheet_url_var.set(str(prof.get("source_url") or ""))
            self.webhook_url_var.set(str(prof.get("webhook_url") or ""))
            self.webhook_secret_var.set(str(prof.get("webhook_secret") or ""))
            self.skip_done_var.set(bool(prof.get("skip_done", True)))
            self.bg_download_only_var.set(False)
            self.ai_cloud_cut_var.set(bool(prof.get("ai_cloud_cut", self.app.cloud_cut_mode_var.get())))
            self.ai_timeline_only_var.set(bool(prof.get("ai_timeline_only", False)))
            self._sync_output_mode_var_from_flags()
            self._lock_song_split_mode(silent=True)
            raw_rows = prof.get("rows") if isinstance(prof.get("rows"), list) else []
            restored = [
                SheetTaskRow.from_dict(item)
                for item in raw_rows
                if isinstance(item, dict) and item.get("url")
            ]
        finally:
            self._suppress_profile_save = False
        self._save_urls_to_config()
        self._refresh_profile_combo()
        self._apply_restored_rows(restored, profile_name=str(prof.get("name") or ""))

    def _on_profile_selected(self, _event: Optional[tk.Event] = None) -> None:
        if self._running:
            messagebox.showwarning(tr_log("批次執行中"), tr_log("請先按「⏸ 暫停」後再切換表單設定檔。"), parent=self)
            self._refresh_profile_combo()
            return
        idx = self.profile_combo.current()
        if not (0 <= idx < len(self._profiles)):
            return
        target = self._profiles[idx]
        if target.get("id") == self._active_profile_id:
            return
        # 切換前先保存目前表單的最新設定與列進度
        self._sync_active_profile(save_rows=True)
        self._apply_profile_to_ui(target)
        save_sheet_state(self._rows, self._state_path)

    def _save_or_rename_profile_dialog(self) -> None:
        cur = self._get_active_profile()
        cur_name = str(cur.get("name") or "我的表單") if cur else "我的表單"

        dlg = tk.Toplevel(self)
        dlg.title(tr_text("自訂表單名稱"))
        dlg.resizable(False, False)
        dlg.transient(self)
        dlg.grab_set()

        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)
        btn_row = ttk.Frame(frm)
        btn_row.pack(side="bottom", fill="x", pady=(10, 0))
        ttk.Label(
            frm,
            text="幫這張表單取一個好記的名稱（下拉選單會顯示此名稱，不用記長網址）：",
        ).pack(anchor="w", pady=(0, 6))
        name_var = tk.StringVar(value=cur_name)
        ent = ttk.Entry(frm, textvariable=name_var, width=42)
        ent.pack(fill="x", pady=(0, 0))
        ent.selection_range(0, "end")
        ent.focus_set()

        init_name = cur_name.strip()

        def _is_dirty() -> bool:
            return name_var.get().strip() != init_name

        def _confirm(_e: Optional[tk.Event] = None) -> None:
            if not _is_dirty():
                return
            clean = name_var.get().strip()
            if not clean:
                messagebox.showwarning(tr_log("提示"), tr_log("名稱不能留空。"), parent=dlg)
                return
            if cur is None:
                url = self.gsheet_url_var.get().strip()
                self._register_or_update_profile(
                    source_type="google" if url.lower().startswith("http") else "local",
                    source_url=url,
                    default_name=clean,
                    rows=self._rows,
                )
            else:
                cur["name"] = clean
                self._sync_active_profile(save_rows=True)
            self.status_var.set(tr_log(f"已將表單命名為「{clean}」（含網址、Webhook、下載模式與進度）。"))
            dlg.destroy()

        def _request_close(_e: Optional[tk.Event] = None) -> None:
            if _is_dirty():
                from ui_theme import ask_unsaved_changes_three_way

                ans = ask_unsaved_changes_three_way(dlg)
                if ans is None:
                    return
                if ans is True:
                    _confirm()
                    return
            dlg.destroy()

        save_btn = ttk.Button(
            btn_row,
            text="✓ 儲存變更",
            command=_confirm,
            style="Primary.TButton",
            state="disabled",
        )
        save_btn.pack(side="right", padx=(6, 0))
        ttk.Button(btn_row, text="取消", command=_request_close).pack(side="right")

        def _sync_dirty(*_args: object) -> None:
            if save_btn.winfo_exists():
                save_btn.configure(state="normal" if _is_dirty() else "disabled")

        name_var.trace_add("write", _sync_dirty)
        dlg._vtp_save_btn = save_btn  # type: ignore[attr-defined]
        dlg._vtp_is_dirty = _is_dirty  # type: ignore[attr-defined]
        dlg._vtp_name_var = name_var  # type: ignore[attr-defined]
        ent.bind("<Return>", _confirm)
        dlg.protocol("WM_DELETE_WINDOW", _request_close)
        dlg.bind("<Escape>", _request_close)
        if hasattr(self.app, "_fit_dialog_to_content"):
            self.app._fit_dialog_to_content(dlg, min_w=420, max_w=600, min_h=145, max_h=240)

    def _delete_active_profile(self) -> None:
        if self._running:
            messagebox.showwarning(tr_log("批次執行中"), tr_log("請先按「⏸ 暫停」後再刪除表單設定檔。"), parent=self)
            return
        cur = self._get_active_profile()
        if cur is None:
            return
        name = str(cur.get("name") or "此表單")
        if not messagebox.askyesno(tr_log("刪除表單設定檔"), tr_log(f"確定要從記憶清單移除「{name}」嗎？（不會刪除本機影片或 Google 試算表）"), parent=self):
            return
        self._profiles = [p for p in self._profiles if p.get("id") != cur.get("id")]
        if self._profiles:
            self._active_profile_id = str(self._profiles[0].get("id") or "")
            self._persist_profiles()
            self._apply_profile_to_ui(self._profiles[0])
        else:
            self._active_profile_id = ""
            self._rows = []
            self._persist_profiles()
            self._refresh_profile_combo()
            self._refresh_tree()
            self.status_var.set(tr_log("已移除表單設定檔。"))

    def _init_profiles_and_state(self) -> None:
        pdata = load_sheet_profiles(self._profiles_path)
        self._profiles = list(pdata.get("profiles") or [])
        self._active_profile_id = str(pdata.get("active_id") or "")

        if self._profiles:
            active = self._get_active_profile() or self._profiles[0]
            self._apply_profile_to_ui(active)
            return

        # 首次升級自動遷移既有的 sheet_batch_state.json 與 config.json 網址成第一筆表單設定檔
        restored = load_sheet_state(self._state_path)
        init_url = self.gsheet_url_var.get().strip()
        if restored or init_url:
            first_grp = next((r.group for r in restored if (r.group or "").strip()), "")
            default_name = f"{first_grp} 表單" if first_grp else "預設表單"
            self._register_or_update_profile(
                source_type="google" if init_url.lower().startswith("http") else "local",
                source_url=init_url,
                default_name=default_name,
                rows=restored,
            )
            self._apply_restored_rows(restored, profile_name=default_name)
        else:
            self._refresh_profile_combo()

    def _save_persisted_state(self) -> None:
        save_sheet_state(self._rows, self._state_path)
        # 背景批次不得讀取設定頁 Tk 變數；結束後由主執行緒同步設定檔。
        if not self._running:
            self._sync_active_profile(save_rows=True)

    def _apply_restored_rows(self, restored: List[SheetTaskRow], profile_name: str = "") -> None:
        if not restored:
            self._rows = []
            self._refresh_tree()
            self.busy_progress_var.set(0.0)
            p_note = f"「{profile_name}」" if profile_name else ""
            self.status_var.set(tr_log(f"已切換至表單{p_note}（尚無任務列，可按「🌐 讀取線上表格」或「📂 匯入本機表格」載入）"))
            return
        # 若上次視窗在中途被關閉，將殘留的「執行中... / ...中...」標記為「上次中斷(待續)」方便一眼辨識與續跑
        interrupted_indices: List[int] = []
        cleaned_stale = False
        for i, r in enumerate(restored):
            st = (r.status or "").strip()
            if "執行中" in st or st.endswith("..."):
                r.status = "上次中斷(待續)"
                cleaned_stale = True
                interrupted_indices.append(i)
            elif "上次中斷" in st or "已暫停" in st:
                interrupted_indices.append(i)
        c_hit, v_hit = self._annotate_rows_from_library(restored)
        self._rows = restored
        if cleaned_stale:
            self._save_persisted_state()
        self._refresh_tree()
        p_prefix = f"[{profile_name}] " if profile_name else ""
        if interrupted_indices:
            names = [
                f"#{i + 1:02d}《{(self._rows[i].title or self._rows[i].url)[:16]}》"
                for i in interrupted_indices[:3]
            ]
            more = f" 等共 {len(interrupted_indices)} 場" if len(interrupted_indices) > 3 else ""
            iids = [str(i) for i in interrupted_indices if self.tree.exists(str(i))]
            if iids:
                self.tree.see(iids[0])
            self.busy_progress_var.set(0.0)
            self.status_var.set(
                tr_log(f"{p_prefix}⚠️ 上次未轉完／已暫停：{', '.join(names)}{more}（黃色標記）｜改好下載模式後按「▶ 接續跑未完成」優先續跑")
            )
        else:
            self.busy_progress_var.set(0.0)
            lib_note = f"（檔案庫：{c_hit} 場已有切片、{v_hit} 場已有原片）" if (c_hit or v_hit) else ""
            self.status_var.set(
                tr_log(f"{p_prefix}已還原 {len(restored)} 列進度{lib_note}｜雙擊處理好的列直接進主畫面，或點選後按「★ 執行選中項目」")
            )

    def _is_row_ready_for_main(self, r: SheetTaskRow) -> bool:
        """判斷該列是否已處理完成或已有本機素材／已登記精華（雙擊直接進主畫面）"""
        st = to_canonical_zh((r.status or "").strip())
        md = to_canonical_zh((r.mode or "").strip())
        if md == "已登記精華" or r.dirty:
            return True
        if st.startswith(("檔案庫已有切片", "檔案庫已有原片", "已完成", "已切出", "已同步篩選", "已登記", "已修改")):
            return True
        if st.lower() in ("done", "ok"):
            return True
        if (r.time_range or "").strip() and self._output_paths_exist(r.output_file):
            return True
        return False

    def _on_tree_double_click(self, event: tk.Event) -> None:
        item = self.tree.identify_row(event.y)
        if not item or not item.isdigit():
            return
        idx = int(item)
        if not (0 <= idx < len(self._rows)):
            return
        self.tree.selection_set(item)
        r = self._rows[idx]
        if self._is_row_ready_for_main(r):
            self._load_selected_row_to_main()
        else:
            self._show_selected_row_detail()

    def _on_tree_right_click(self, event: tk.Event) -> None:
        item = self.tree.identify_row(event.y)
        if item and item.isdigit():
            if item not in self.tree.selection():
                self.tree.selection_set(item)
        sel = self.tree.selection()
        if not sel:
            return
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label=tr_text("↗ 載入至主畫面"), command=self._load_selected_row_to_main)
        menu.add_command(label=tr_text("📝 檢視 / 編輯時間軸詳情"), command=self._show_selected_row_detail)
        menu.add_separator()
        menu.add_command(label=tr_text("移除選取"), command=self._remove_selected_rows)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _collect_sheet_clips_for_row(self, r: SheetTaskRow) -> tuple[List[Any], str]:
        """從指定表格列（含同網址的「已登記精華」子列）還原 HighlightClip 清單與母列標題。"""
        row_mode = to_canonical_zh((r.mode or "").strip())
        url_key = self._normalize_row_url_key(r.url)
        same_url_children: List[SheetTaskRow] = []
        parent_row: Optional[SheetTaskRow] = None
        if url_key:
            for item in self._rows:
                if self._normalize_row_url_key(item.url) != url_key:
                    continue
                item_mode = to_canonical_zh((item.mode or "").strip())
                if item_mode == "已登記精華":
                    same_url_children.append(item)
                elif parent_row is None:
                    parent_row = item

        if row_mode == "已登記精華":
            # 若使用者直接對子列點選載入，優先還原同網址全部已登記精華（若無其他子列則還原該列本身）
            target_children = same_url_children if same_url_children else [r]
            raw_tl = str(parent_row.time_range or "").strip() if parent_row is not None else ""
            if raw_tl:
                clips = parse_sheet_timeline_to_clips(
                    raw_tl,
                    default_title=str(r.title or ""),
                    default_summary=str(r.summary or ""),
                    child_rows=target_children,
                    ui_language=get_language(),
                )
            else:
                clips = parse_sheet_timeline_to_clips(
                    "",
                    default_title=str(r.title or ""),
                    default_summary=str(r.summary or ""),
                    child_rows=target_children,
                    ui_language=get_language(),
                )
            vod_title = str(parent_row.title or "").strip() if parent_row is not None else str(r.title or "").strip()
            return clips, vod_title

        fallback_sum = str(r.summary or "").strip() if not same_url_children else ""
        clips = parse_sheet_timeline_to_clips(
            str(r.time_range or ""),
            default_title=str(r.title or ""),
            default_summary=fallback_sum,
            child_rows=same_url_children,
            ui_language=get_language(),
        )
        return clips, str(r.title or "").strip()

    def _load_selected_row_to_main(self) -> None:
        """將表單中選中的直播載入主畫面，方便自行篩選精華、試聽剪裁微調"""
        sel = self.tree.selection()
        if not sel or not sel[0].isdigit():
            messagebox.showinfo(tr_log("提示"), tr_log("請先在上方表單點選一場要載入主畫面的直播。"), parent=self)
            return
        idx = int(sel[0])
        if not (0 <= idx < len(self._rows)):
            return
        r = self._rows[idx]
        row_mode = to_canonical_zh((r.mode or "").strip())
        sheet_clips, sheet_vod_title = self._collect_sheet_clips_for_row(r)

        # 先檢查本機檔案庫是否已經下載過這場直播，若有直接整場（含既有 Clip）載入主畫面！
        downloads_dir = Path(__file__).resolve().parent / "downloads"
        clips_base = Path(self.app.out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))
        entries = scan_local_vod_library(
            downloads_dir,
            clips_base,
            external_records=self.app.external_vod_records,
            entry_overrides=self.app.vod_library_overrides,
        )
        target_vid = extract_video_id(r.url)
        norm_title = sanitize_download_title(sheet_vod_title or r.title).lower() if (sheet_vod_title or r.title) else ""
        matched_entry: Optional[LocalVodEntry] = None
        for e in entries:
            if target_vid:
                dl_dir = downloads_dir / e.folder_name
                info_candidates = [e.info_path] if e.info_path is not None else []
                if dl_dir.is_dir():
                    info_candidates.extend(dl_dir.glob("*.info.json"))
                for info_f in info_candidates:
                    if not info_f or not info_f.is_file():
                        continue
                    try:
                        d = json.loads(info_f.read_text(encoding="utf-8", errors="ignore"))
                        evid = str(d.get("id") or "").strip() or extract_video_id(str(d.get("webpage_url") or ""))
                        if evid and evid == target_vid:
                            matched_entry = e
                            break
                    except Exception:
                        pass
                if matched_entry is not None:
                    break
            if matched_entry is None and norm_title:
                if norm_title in (sanitize_download_title(e.title).lower(), sanitize_download_title(e.folder_name).lower()):
                    matched_entry = e

        self.app.url_var.set(r.url)
        self.app._current_vod_url = r.url
        if matched_entry is not None:
            self.app.load_vod_entry_from_library(matched_entry)
            self.app._current_vod_url = r.url
        else:
            if hasattr(self.app, "notebook"):
                self.app.notebook.select(0)
            if hasattr(self.app, "video_var"):
                self.app.video_var.set("")
            if hasattr(self.app, "chat_var"):
                self.app.chat_var.set("")
            if hasattr(self.app, "sub_var"):
                self.app.sub_var.set("")
            if hasattr(self.app, "vod_title_var") and (sheet_vod_title or r.title):
                self.app.vod_title_var.set(sheet_vod_title or r.title)
            self.app._current_vod_folder = sanitize_download_title(sheet_vod_title or r.title) or target_vid or ""
            self.app.clips = []
            if hasattr(self.app, "_update_asset_status_label"):
                self.app._update_asset_status_label()

        # 若主畫面尚無候選精華（例如僅登記時間軸／尚無實體切片／跨語系草稿隔離），或該列在表格被修改過，直接從表格時間軸還原至主畫面清單
        restored_from_sheet = False
        if sheet_clips and ((not self.app.clips) or r.dirty or row_mode == "已登記精華"):
            self.app.clips = list(sheet_clips)
            target_idx = 0
            if row_mode == "已登記精華" and len(sheet_clips) > 1:
                row_title = str(r.title or "").strip()
                row_range_clips = parse_sheet_timeline_to_clips(
                    str(r.time_range or ""),
                    default_title=row_title,
                    default_summary=str(r.summary or ""),
                    ui_language=get_language(),
                )
                if row_range_clips:
                    rc0 = row_range_clips[0]
                    for ci, sc in enumerate(sheet_clips):
                        if (
                            abs(float(sc.start_time) - float(rc0.start_time)) <= 1.0
                            and abs(float(sc.end_time) - float(rc0.end_time)) <= 1.0
                        ):
                            target_idx = ci
                            break
                elif row_title:
                    for ci, sc in enumerate(sheet_clips):
                        if str(sc.title or "").strip() == row_title:
                            target_idx = ci
                            break
            self.app._selected_clip_idx = target_idx
            self.app._refresh_clip_tree(sync_sheet=False)
            target_iid = str(target_idx)
            if hasattr(self.app, "clip_tree") and self.app.clip_tree.exists(target_iid):
                self.app.clip_tree.selection_set(target_iid)
                if hasattr(self.app.clip_tree, "focus"):
                    try:
                        self.app.clip_tree.focus(target_iid)
                    except Exception:
                        pass
                if hasattr(self.app.clip_tree, "see"):
                    try:
                        self.app.clip_tree.see(target_iid)
                    except Exception:
                        pass
                if hasattr(self.app, "_on_clip_select"):
                    self.app._on_clip_select()
            restored_from_sheet = True
        elif matched_entry is None:
            self.app._selected_clip_idx = None
            self.app._refresh_clip_tree(sync_sheet=False)

        self.app._sync_ui_button_states()
        if matched_entry is not None:
            if restored_from_sheet:
                self.status_var.set(
                    tr_log(f"已將「{sheet_vod_title or r.url}」、本機素材與 {len(sheet_clips)} 筆表格時間軸載入主畫面（主畫面微調後會自動同步回表單）")
                )
            else:
                self.status_var.set(tr_log(f"已將「{sheet_vod_title or r.url}」與本機素材載入主畫面（主畫面微調後會自動同步回表單）"))
        else:
            if restored_from_sheet:
                self.status_var.set(
                    tr_log(f"已將「{sheet_vod_title or r.url}」與 {len(sheet_clips)} 筆表格時間軸載入主畫面分頁 1（可直接空降預覽或補載切片）")
                )
            else:
                self.status_var.set(tr_log(f"已將「{sheet_vod_title or r.url}」網址填入主畫面分頁 1（下載分析微調後會自動同步回表單）"))
        self.app.lift()
        self.app.focus_force()

    def _find_matching_row_for_main_vod(self) -> Optional[int]:
        """依據主畫面目前載入的直播網址或標題，自動在表單中找出對應的列索引"""
        main_url = (self.app._current_vod_url or self.app.url_var.get() or "").strip()
        main_vid = extract_video_id(main_url) if main_url else ""
        main_title = sanitize_download_title(self.app.vod_title_var.get().strip()).lower()
        for i, row in enumerate(self._rows):
            if to_canonical_zh((row.mode or "").strip()) == "已登記精華":
                continue
            if main_vid and extract_video_id(row.url) == main_vid:
                return i
        if main_title:
            for i, row in enumerate(self._rows):
                if to_canonical_zh((row.mode or "").strip()) == "已登記精華":
                    continue
                rt = sanitize_download_title(row.title).lower() if row.title else ""
                if rt and (rt == main_title or rt in main_title or main_title in rt):
                    return i
        return None

    def auto_sync_from_main(self, silent: bool = True) -> bool:
        """自動讀取主畫面目前的精華修改，比對對應列並自動修正表單內容與標記待回寫"""
        if self._running or not self._rows or not self.app.clips:
            return False
        idx = self._find_matching_row_for_main_vod()
        if idx is None or not (0 <= idx < len(self._rows)):
            return False
        selected_clips = [c for c in self.app.clips if c.selected]
        if not selected_clips:
            return False

        r = self._rows[idx]
        new_range = "\n".join(
            f"{format_seconds(int(c.start_time))}-{format_seconds(int(c.end_time))} {c.title}".strip()
            for c in selected_clips
        )
        if (r.time_range or "").strip() == new_range.strip():
            return False

        r.time_range = new_range
        r.dirty = True
        r.status = "已修改(待回寫)"
        r.summary = f"已自動同步主畫面 {len(selected_clips)} 支修改後精華（待回寫試算表）"
        out_dir = self.app._get_target_clip_dir()
        if out_dir.is_dir():
            r.output_file = str(out_dir)

        self._save_persisted_state()
        if self.winfo_exists():
            sel = self.tree.selection()
            self._refresh_tree()
            if sel:
                valid = [i for i in sel if self.tree.exists(i)]
                if valid:
                    self.tree.selection_set(valid)
            dirty_cnt = sum(1 for row in self._rows if row.dirty and row.mode != "已登記精華")
            self.status_var.set(
                tr_log(f"已自動同步主畫面修改至第 {idx + 1:02d} 列（共 {dirty_cnt} 筆變更待回寫，點右下「☁️ 回寫變更內容 ({dirty_cnt})」即可更新試算表）")
            )
            if not silent:
                self.tree.selection_set(str(idx))
                self.tree.see(str(idx))
        return True

    def _update_selection_btn_label(self) -> None:
        if not hasattr(self, "start_sel_btn"):
            return
        cnt = len(self.tree.selection())
        self.start_sel_btn.configure(text=tr_text(f"★ 執行選中項目 ({cnt})"))
        if hasattr(self, "start_all_btn"):
            skip_done = bool(self.skip_done_var.get())
            pending_cnt = sum(
                1 for r in self._rows
                if r.mode != "已登記精華"
                and not (
                    skip_done
                    and (
                        r.status.strip().lower() in ("已完成", "done", "ok")
                        or r.status.strip().startswith("檔案庫已有切片")
                    )
                )
            )
            self.start_all_btn.configure(text=tr_text(f"▶ 接續跑未完成 ({pending_cnt})"))
        if hasattr(self, "push_wh_btn"):
            dirty_cnt = sum(1 for r in self._rows if r.dirty and r.mode != "已登記精華")
            if dirty_cnt > 0:
                self.push_wh_btn.configure(text=tr_text(f"☁️ 回寫變更內容 ({dirty_cnt})"))
            elif cnt > 0:
                self.push_wh_btn.configure(text=tr_text(f"☁️ 回寫選中列 ({cnt})"))
            else:
                self.push_wh_btn.configure(text=tr_text("☁️ 回寫線上試算表"))

    def _show_selected_row_detail(self) -> None:
        """雙擊清單列時開啟可編輯詳情視窗（可自由增刪／微調時間軸、改標題或檢視完整錯誤訊息）"""
        sel = self.tree.selection()
        if not sel or not sel[0].isdigit():
            return
        idx = int(sel[0])
        if not (0 <= idx < len(self._rows)):
            return
        r = self._rows[idx]

        dlg = tk.Toplevel(self)
        dlg.title(tr_text(f"編輯 / 檢視第 {idx + 1:02d} 列詳情"))
        dlg.transient(self)
        dlg.grab_set()

        btn_row = ttk.Frame(dlg)
        btn_row.pack(side="bottom", fill="x", padx=12, pady=(4, 10))

        info_top = ttk.Frame(dlg)
        info_top.pack(fill="x", padx=12, pady=(10, 4))
        date_part = f"　｜　{t('sheet.col_stream_date')}：{r.stream_date}" if (r.stream_date or "").strip() else ""
        ttk.Label(
            info_top,
            text=f"{t('sheet.col_status')}：{translate_sheet_status(r.status)}　｜　{t('sheet.col_mode')}：{translate_sheet_mode(r.mode or r.effective_mode())}　｜　{t('sheet.col_group')}：{r.group or '-'}{date_part}",
            foreground="#1a5fb4",
        ).pack(anchor="w")
        ttk.Label(info_top, text=f"網址：{r.url}", foreground="#444", wraplength=580).pack(anchor="w", pady=(2, 0))

        t_row = ttk.Frame(dlg)
        t_row.pack(fill="x", padx=12, pady=4)
        ttk.Label(t_row, text="標題：").pack(side="left")
        title_var = tk.StringVar(value=r.title)
        ttk.Entry(t_row, textvariable=title_var).pack(side="left", fill="x", expand=True, padx=(4, 0))

        ttk.Label(dlg, text="時間軸內容（可直接刪掉不要的精華行或微調時間碼，按「✓ 套用修改」即保存）：").pack(anchor="w", padx=12, pady=(4, 2))
        rng_box = scrolledtext.ScrolledText(dlg, height=9, font=("Consolas", 9))
        rng_box.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        rng_box.insert("1.0", r.time_range)

        ttk.Label(dlg, text="摘要 / 錯誤詳情 / 輸出路徑（唯讀參考）：").pack(anchor="w", padx=12, pady=(2, 2))
        note_box = scrolledtext.ScrolledText(dlg, height=4, font=("Consolas", 9))
        note_box.pack(fill="x", padx=12, pady=(0, 4))
        note_box.insert("1.0", f"摘要：{r.summary or '（無）'}\n輸出檔案：{r.output_file or '（無）'}")
        note_box.configure(state="disabled")

        init_title = str(r.title or "")
        init_range = str(r.time_range or "")

        def _is_row_dirty() -> bool:
            return (
                title_var.get().strip() != init_title.strip()
                or rng_box.get("1.0", "end-1c").strip() != init_range.strip()
            )

        def _apply_edit() -> None:
            new_title = title_var.get().strip()
            new_range = rng_box.get("1.0", "end-1c").strip()
            changed_range = new_range != (r.time_range or "").strip()
            r.title = new_title
            r.time_range = new_range
            if changed_range:
                r.dirty = True
                r.status = "已修改(待回寫)"
            self._save_persisted_state()
            self._refresh_tree()
            self.tree.selection_set(str(idx))
            self.status_var.set(
                tr_log(f"已更新第 {idx + 1:02d} 列的時間軸與標題"
                + ("（已標記待回寫，點右下「☁️ 回寫變更內容」即可同步至試算表）。" if changed_range else "（已自動保存）。"))
            )
            dlg.destroy()

        def _request_close(_event: object = None) -> None:
            if _is_row_dirty():
                from ui_theme import ask_unsaved_changes_three_way

                ans = ask_unsaved_changes_three_way(dlg)
                if ans is None:
                    return
                if ans is True:
                    _apply_edit()
                    return
            dlg.destroy()

        apply_btn = ttk.Button(
            btn_row,
            text="✓ 套用修改並保存",
            command=_apply_edit,
            style="Primary.TButton",
            state="disabled",
        )
        apply_btn.pack(side="left")
        ttk.Button(btn_row, text=tr_text("取消"), command=_request_close).pack(side="right")

        def _sync_dirty(*_args: object) -> None:
            try:
                if rng_box.edit_modified():
                    rng_box.edit_modified(False)
            except Exception:
                pass
            if apply_btn.winfo_exists():
                apply_btn.configure(state="normal" if _is_row_dirty() else "disabled")

        title_var.trace_add("write", _sync_dirty)
        rng_box.edit_modified(False)
        rng_box.bind("<<Modified>>", _sync_dirty)
        dlg.protocol("WM_DELETE_WINDOW", _request_close)
        dlg.bind("<Escape>", _request_close)
        self.app._fit_dialog_to_content(dlg, min_w=500, max_w=760, min_h=320, max_h=680)

    def _save_urls_to_config(self) -> None:
        self.app.sheet_google_url_var.set(self.gsheet_url_var.get().strip())
        self.app.sheet_webhook_url_var.set(self.webhook_url_var.get().strip())
        self.app._save_config()

    def _status_tag_for_row(self, r: SheetTaskRow) -> tuple[str, ...]:
        st = to_canonical_zh((r.status or "").strip())
        md = to_canonical_zh((r.mode or "").strip())
        # 執行中／上次中斷／已暫停永遠優先顯示鮮明黃色，讓使用者一眼鎖定進度與待續項目
        if "執行中" in st or "上次中斷" in st or "已暫停" in st or st.endswith("..."):
            return ("st_run",)
        if "排隊中" in st:
            return ("st_queue",)
        if r.dirty or "待回寫" in st:
            return ("st_dirty",)
        if md == "已登記精華" or st == "已登記":
            return ("st_reg",)
        # 僅登記好精華時間軸（尚無本機實體切片檔）也顯示紫色「已登記精華」，與綠色「已有實體切片」清楚區隔
        if (st == "已完成" or st.lower() in ("done", "ok")) and (r.time_range or "").strip() and not self._output_paths_exist(r.output_file):
            return ("st_reg",)
        if st.startswith(("檔案庫已有切片", "已完成", "已切出", "已同步篩選")) or st.lower() in ("done", "ok"):
            return ("st_done",)
        if st.startswith("檔案庫已有原片"):
            return ("st_vod",)
        if any(k in st for k in ("失敗", "錯誤", "無熱點", "無精華")):
            return ("st_err",)
        if any(k in st for k in ("略過", "取消")):
            return ("st_skip",)
        return ()

    def _output_paths_exist(self, output_file: str) -> bool:
        """檢查列紀錄的 output_file（可能是單檔、資料夾或以 ' | ' 分隔的多路徑）是否仍存在實體檔案"""
        raw = (output_file or "").strip()
        if not raw or raw == "（僅登記時間軸）":
            return False
        for part in [p.strip() for p in raw.split("|") if p.strip()]:
            p = Path(part)
            if p.is_file():
                return True
            if p.is_dir():
                try:
                    if any(f.is_file() and f.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov") for f in p.iterdir()):
                        return True
                except OSError:
                    pass
        return False

    def _annotate_rows_from_library(self, rows: List[SheetTaskRow]) -> tuple[int, int]:
        """雙向比對本機檔案庫（downloads/ 與 clips/）：新增檔案自動升色、刪檔自動降級或還原成「待處理」"""
        downloads_dir = Path(__file__).resolve().parent / "downloads"
        clips_base = Path(self.app.out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))
        entries = scan_local_vod_library(
            downloads_dir,
            clips_base,
            external_records=self.app.external_vod_records,
            entry_overrides=self.app.vod_library_overrides,
        )

        by_vid: dict[str, LocalVodEntry] = {}
        by_title: dict[str, LocalVodEntry] = {}
        for e in entries:
            for key_str in (e.title, e.folder_name):
                norm = sanitize_download_title(key_str).lower()
                if norm:
                    by_title[norm] = e
            dl_dir = downloads_dir / e.folder_name
            info_candidates = [e.info_path] if e.info_path is not None else []
            if dl_dir.is_dir():
                info_candidates.extend(dl_dir.glob("*.info.json"))
            for info_f in info_candidates:
                if not info_f or not info_f.is_file():
                    continue
                try:
                    d = json.loads(info_f.read_text(encoding="utf-8", errors="ignore"))
                    vid = str(d.get("id") or "").strip() or extract_video_id(str(d.get("webpage_url") or ""))
                    if vid:
                        by_vid[vid] = e
                except Exception:
                    pass

        clip_hit = 0
        vod_hit = 0
        for r in rows:
            if r.mode == "已登記精華":
                continue
            cur_st = (r.status or "").strip()
            if "執行中" in cur_st:
                continue

            matched: Optional[LocalVodEntry] = None
            vid = extract_video_id(r.url)
            if vid and vid in by_vid:
                matched = by_vid[vid]
            if matched is None and r.title:
                norm_t = sanitize_download_title(r.title).lower()
                if norm_t and norm_t in by_title:
                    matched = by_title[norm_t]

            is_lib_derived = cur_st.startswith(("檔案庫已有切片", "檔案庫已有原片"))
            is_done_with_file = cur_st in ("已完成", "已切出") and (r.output_file or "").strip() != "（僅登記時間軸）"

            if matched is not None and matched.clip_files:
                clip_hit += 1
                if cur_st in ("", "待處理") or is_lib_derived:
                    r.status = f"檔案庫已有切片 ({len(matched.clip_files)}支)"
                r.output_file = str(matched.clip_dir)
            elif matched is not None and (matched.video_path or matched.chat_path):
                vod_hit += 1
                if cur_st in ("", "待處理") or is_lib_derived:
                    r.status = "檔案庫已有原片"
                    r.output_file = str(matched.video_path) if matched.video_path else ""
                elif is_done_with_file and not self._output_paths_exist(r.output_file):
                    # 原本標記「已完成／已切出」，但切出來的 Clip 已被刪光、只剩原片 → 降回「檔案庫已有原片」
                    r.status = "檔案庫已有原片"
                    r.output_file = str(matched.video_path) if matched.video_path else ""
            else:
                # 本機檔案庫已無此直播的任何原片或切片
                if is_lib_derived:
                    r.status = "待處理"
                    r.output_file = ""
                elif is_done_with_file and not self._output_paths_exist(r.output_file):
                    r.status = "待處理"
                    r.output_file = ""
        return clip_hit, vod_hit

    def resync_library_status(self, manual: bool = False) -> None:
        """重新比對本機檔案庫並即時更新表格色塊與持久狀態（刪檔後立即還原狀態色塊）"""
        if self._running or not self.winfo_exists() or not self._rows:
            return
        self._last_lib_sync_ts = time.monotonic()
        before = [(r.status, r.output_file) for r in self._rows]
        c_hit, v_hit = self._annotate_rows_from_library(self._rows)
        after = [(r.status, r.output_file) for r in self._rows]
        changed = before != after
        if changed or manual:
            sel = self.tree.selection()
            if changed:
                self._save_persisted_state()
            self._refresh_tree()
            if sel:
                valid = [iid for iid in sel if self.tree.exists(iid)]
                if valid:
                    self.tree.selection_set(valid)
            if manual or changed:
                self.status_var.set(
                    tr_log(f"已重新比對本機檔案庫：{c_hit} 場已有切片、{v_hit} 場已有原片"
                    + ("（狀態色塊已同步更新）" if changed else "（狀態皆為最新）"))
                )

    def _on_window_focus_in(self, event: tk.Event) -> None:
        if event.widget is not self:
            return
        if self._running or not self._rows:
            return
        if time.monotonic() - self._last_lib_sync_ts < 1.5:
            return
        self.auto_sync_from_main(silent=True)
        self.resync_library_status(manual=False)

    def _refresh_tree_headings(self) -> None:
        if not hasattr(self, "tree"):
            return
        self.tree.heading("idx", text="#")
        self.tree.heading("status", text=t("sheet.col_status"))
        self.tree.heading("stream", text=t("sheet.col_stream"))
        self.tree.heading("range", text=t("sheet.col_range_opt"))
        self.tree.heading("group", text=t("sheet.col_group_opt"))
        self.tree.heading("mode", text=t("sheet.col_mode"))
        self.tree.heading("review", text=t("sheet.col_review"))
        self.tree.heading("preview", text=t("sheet.col_preview"))
        self.tree.heading("summary", text=t("sheet.col_summary"))
        self.tree.heading("output", text=t("sheet.col_output"))

    def _apply_tree_columns(self) -> None:
        if not hasattr(self, "tree"):
            return
        if bool(self.show_result_cols_var.get()):
            self.tree.configure(displaycolumns=_ALL_TREE_COLS)
        else:
            self.tree.configure(displaycolumns=_CORE_TREE_COLS)

    def _refresh_tree(self) -> None:
        if not self.winfo_exists():
            return
        for item in self.tree.get_children():
            self.tree.delete(item)
        with self._rows_lock:
            rows_snap = list(self._rows)
        for idx, r in enumerate(rows_snap):
            disp_range = r.time_range.replace("\n", " | ")
            disp_status = translate_sheet_status(r.status) if r.status else ""
            raw_mode = r.mode or r.effective_mode()
            disp_mode = translate_sheet_mode(raw_mode) if raw_mode else ""
            clean_title = (r.title or "").strip()
            clean_url = (r.url or "").strip()
            if clean_title and clean_url and clean_title != clean_url:
                disp_stream = f"🔗 {clean_title}"
            else:
                disp_stream = clean_title or clean_url
            disp_rev = tr_text(r.review_status) if (r.review_status or "").strip() else ""
            start_s = extract_first_start_sec(r.time_range)
            disp_preview = (
                build_timestamp_jump_url(clean_url, start_s)
                if (clean_url and start_s is not None)
                else clean_url
            )
            disp_summary = tr_log(r.summary) if (r.summary or "").strip() else ""
            disp_output = (r.output_file or "").strip()
            self.tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(
                    f"{idx + 1:02d}",
                    disp_status,
                    disp_stream,
                    disp_range,
                    r.group,
                    disp_mode,
                    disp_rev,
                    disp_preview,
                    disp_summary,
                    disp_output,
                ),
                tags=self._status_tag_for_row(r),
            )
        self._update_selection_btn_label()

    def _rebuild_template_menu(self) -> None:
        if not hasattr(self, "template_menu"):
            return
        self.template_menu.delete(0, "end")
        self.template_menu.add_command(
            label=t("sheet.template_copy_google"),
            command=self._open_official_google_template,
        )
        self.template_menu.add_command(
            label=t("sheet.template_export_xlsx"),
            command=self._create_sample_file,
        )
        self.template_menu.add_separator()
        self.template_menu.add_command(
            label=t("sheet.template_copy_script"),
            command=self._copy_apps_script,
        )

    def _open_official_google_template(self) -> None:
        local_only_now = bool(self.app.local_only_privacy_var.get())
        ok, msg = open_official_sheet_template_copy(local_only=local_only_now)
        self.status_var.set(msg)
        if not ok:
            messagebox.showwarning(
                t("sheet.template_copy_local_only_title"),
                msg,
                parent=self,
            )
            return
        self.app.log(f"[{t('toolbar.sheet_batch_plain')}] {msg}")

    def _create_sample_file(self) -> None:
        save_path = filedialog.asksaveasfilename(
            parent=self,
            title=t("sheet.save_sample_title"),
            initialdir=str(Path(__file__).resolve().parent),
            initialfile="For_VTPulse_use_template.xlsx",
            defaultextension=".xlsx",
            filetypes=[
                ("Excel 試算表 (*.xlsx)", "*.xlsx"),
                ("CSV 表格 (*.csv)", "*.csv"),
            ],
        )
        if not save_path:
            return
        p = Path(save_path)
        if p.suffix.lower() == ".csv":
            out = create_sample_sheet_csv(p)
        else:
            out = export_official_template_xlsx(p)
        self.status_var.set(t("sheet.template_export_done", path=str(out)))
        self.app._open_local_file(out)

    def _copy_apps_script(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(SAMPLE_APPS_SCRIPT_WEBHOOK)
        self.update_idletasks()
        messagebox.showinfo(
            t("sheet.copy_script_title"),
            t("sheet.copy_script_guide"),
            parent=self,
        )

    def _test_sheet_connection_now(self) -> None:
        """背景唯讀測試目前欄位中的試算表／Webhook 連線（不覆寫設定檔、不修改試算表資料）。"""
        if getattr(self, "_testing_sheet_conn", False):
            return
        self._testing_sheet_conn = True
        s_url = self.gsheet_url_var.get().strip()
        w_url = self.webhook_url_var.get().strip()
        sec = self.webhook_secret_var.get().strip()
        local_only_now = bool(self.app.local_only_privacy_var.get())
        req_lang = get_language()
        self.test_conn_btn.configure(state="disabled", text=t("sheet.test_connection_running"))
        self.status_var.set(t("sheet.test_connection_running"))

        def _worker() -> None:
            res = test_sheet_connection(
                sheet_url=s_url,
                webhook_url=w_url,
                webhook_secret=sec,
                local_only=local_only_now,
                timeout_sec=12.0,
                lang=req_lang,
            )

            def _done() -> None:
                self._testing_sheet_conn = False
                if not self.winfo_exists():
                    return
                self.test_conn_btn.configure(state="normal", text=t("sheet.test_connection_btn"))
                msg = str(res.get("message") or "")
                self.status_var.set(msg)
                if res.get("ok"):
                    self.app.log(tr_log(f"[表格批次] 連線測試成功：{msg}"))
                    messagebox.showinfo(t("sheet.test_connection_ok_title"), msg, parent=self)
                else:
                    self.app.log(tr_log(f"[表格批次] 連線測試失敗（{res.get('category', '')}）：{msg}"))
                    messagebox.showwarning(t("sheet.test_connection_fail_title"), msg, parent=self)

            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_worker, daemon=True, name="vtp-sheet-test").start()

    def _import_local_file(self) -> None:
        p = filedialog.askopenfilename(
            parent=self,
            title="選擇本機表格檔案",
            filetypes=[("表格檔案 (*.csv;*.xlsx;*.tsv)", "*.csv;*.xlsx;*.tsv"), ("所有檔案", "*.*")],
        )
        if not p:
            return
        try:
            rows = load_rows_from_file(Path(p))
            c_hit, v_hit = self._annotate_rows_from_library(rows)
            self._rows = rows
            self._register_or_update_profile(
                source_type="local",
                source_url=str(Path(p)),
                default_name=Path(p).stem,
                rows=rows,
            )
            save_sheet_state(self._rows, self._state_path)
            self._refresh_tree()
            lib_note = f"（本機檔案庫比對：{c_hit} 場已有切片、{v_hit} 場已有原片）" if (c_hit or v_hit) else ""
            self.status_var.set(tr_log(f"已從 {Path(p).name} 載入 {len(rows)} 筆任務並自動記住表單。{lib_note}"))
        except Exception as exc:
            messagebox.showerror(tr_log("讀取失敗"), str(exc), parent=self)

    def _import_google_sheet(self) -> None:
        if bool(self.app.local_only_privacy_var.get()):
            messagebox.showwarning(
                tr_log("🔒 僅本機模式已攔截雲端連線"),
                tr_log("目前頂部已勾選「🔒 僅本機模式」，已禁止連線讀取 Google 試算表。\n請改用「匯入本機 CSV／Excel」或先取消勾選「🔒 僅本機模式」。"),
                parent=self,
            )
            return
        url = self.gsheet_url_var.get().strip()
        if not url:
            messagebox.showwarning(tr_log("提示"), tr_log("請先貼上 Google 試算表網址或 Apps Script 私人讀取網址。"), parent=self)
            return
        is_apps_script = is_apps_script_webhook_url(url)
        wh_url = self.webhook_url_var.get().strip()
        wh_secret = self.webhook_secret_var.get().strip()
        if is_apps_script and not wh_url:
            self.webhook_url_var.set(url)
            wh_url = url
        self._save_urls_to_config()
        self.status_var.set(
            tr_log("正在透過 Apps Script 密鑰讀取私人試算表..." if is_apps_script else "正在讀取 Google 試算表並比對本機檔案庫...")
        )

        def _bg_log(msg: str) -> None:
            try:
                self.after(0, lambda m=msg: self.app.log(m))
            except Exception:
                pass

        req_lang = get_language()

        def _worker() -> None:
            try:
                rows = load_rows_from_google_sheet(
                    url,
                    webhook_secret=wh_secret,
                    webhook_url=wh_url,
                    log=_bg_log,
                    lang=req_lang,
                )
                c_hit, v_hit = self._annotate_rows_from_library(rows)
                def _ok() -> None:
                    if not self.winfo_exists():
                        return
                    self._rows = rows
                    first_grp = next((r.group for r in rows if (r.group or "").strip()), "")
                    first_t = next(((r.title or "").strip()[:14] for r in rows if (r.title or "").strip()), "")
                    def_name = f"{first_grp} 試算表" if first_grp else (first_t or f"Google 表單 #{len(self._profiles) + 1}")
                    self._register_or_update_profile(
                        source_type="google",
                        source_url=url,
                        default_name=def_name,
                        rows=rows,
                    )
                    save_sheet_state(self._rows, self._state_path)
                    self._refresh_tree()
                    lib_note = f"（本機檔案庫比對：{c_hit} 場已有切片、{v_hit} 場已有原片）" if (c_hit or v_hit) else ""
                    src_label = "Apps Script 私人試算表" if is_apps_script else "Google 試算表"
                    self.status_var.set(tr_log(f"已從 {src_label} 載入 {len(rows)} 筆任務並自動記住表單。{lib_note}"))
                self.after(0, _ok)
            except Exception as exc:
                err = str(exc)
                def _err() -> None:
                    if not self.winfo_exists():
                        return
                    self.app.log(tr_log(f"[表格批次] 讀取失敗：{err}"))
                    self.status_var.set(tr_log(f"讀取失敗：{err}"))
                    messagebox.showerror(tr_log("讀取 Google 試算表失敗"), err, parent=self)
                self.after(0, _err)

        threading.Thread(target=_worker, daemon=True).start()

    def _push_undo(self) -> None:
        self._undo_stack.append([r.to_dict() for r in self._rows])
        if len(self._undo_stack) > 25:
            self._undo_stack = self._undo_stack[-25:]

    def _undo_rows(self, _event: Optional[tk.Event] = None) -> Optional[str]:
        focused = self.focus_get()
        if focused is not None and focused.winfo_class() in ("Entry", "TEntry", "Text", "TCombobox"):
            return None
        if self._running or not self._undo_stack:
            return None
        snap = self._undo_stack.pop()
        self._rows = [SheetTaskRow.from_dict(item) for item in snap if isinstance(item, dict) and item.get("url")]
        self._save_persisted_state()
        self._refresh_tree()
        self.status_var.set(tr_log(f"↩ 已復原上一步表單操作（Ctrl+Z，剩餘可復原 {len(self._undo_stack)} 步）"))
        return "break"

    def _clear_remaining_progress(self) -> None:
        """清除中途斷掉／已暫停標記，或移除尚未完成的剩餘列（誤按可按 Ctrl+Z 復原）"""
        if self._running:
            messagebox.showwarning(tr_log("提示"), tr_log("批次執行中，請先按「⏸ 暫停」後再清除剩餘進度。"), parent=self)
            return
        paused_or_int = [
            r for r in self._rows
            if any(k in (r.status or "") for k in ("上次中斷", "已暫停", "執行中")) or (r.status or "").strip().endswith("...")
        ]
        pending_rows = [
            r for r in self._rows
            if r.mode != "已登記精華"
            and not (
                (r.status or "").strip().startswith(("檔案庫已有切片", "已完成", "已切出", "已登記", "已同步篩選"))
                or (r.status or "").strip().lower() in ("done", "ok")
            )
        ]
        if not paused_or_int and not pending_rows:
            messagebox.showinfo(tr_log("提示"), tr_log("目前沒有中途未完成或待處理的剩餘進度。"), parent=self)
            return

        win = tk.Toplevel(self)
        win.title(tr_text("清除剩餘進度"))
        win.transient(self)
        win.grab_set()
        msg = (
            f"偵測到 {len(paused_or_int)} 筆中斷／已暫停項目、共 {len(pending_rows)} 筆尚未完成列。\n\n"
            "請選擇清除方式（誤按隨時可按 Ctrl+Z 復原）：\n"
            "• 只清除中斷／暫停狀態：把黃色待續標記還原成「待處理」，保留整張表\n"
            "• 移除所有未完成剩餘列：僅保留已完成／已有切片／已登記精華的列"
        )
        btn_row = ttk.Frame(win)
        btn_row.pack(side="bottom", fill="x", padx=14, pady=(6, 12))
        ttk.Label(win, text=msg, justify="left", wraplength=480).pack(side="top", anchor="w", padx=14, pady=(12, 8))

        def _do_reset_only() -> None:
            self._push_undo()
            cnt = 0
            for r in self._rows:
                st = (r.status or "").strip()
                if any(k in st for k in ("上次中斷", "已暫停", "執行中", "失敗", "已取消")) or st.endswith("..."):
                    r.status = "待處理"
                    cnt += 1
            self.busy_progress_var.set(0.0)
            self._save_persisted_state()
            self._refresh_tree()
            self.status_var.set(tr_log(f"已清除 {cnt} 筆中斷／暫停進度標記（按 Ctrl+Z 可復原）。"))
            win.destroy()

        def _do_remove_pending() -> None:
            self._push_undo()
            before = len(self._rows)
            rem_set = set(id(r) for r in pending_rows)
            self._rows = [r for r in self._rows if id(r) not in rem_set]
            removed = before - len(self._rows)
            self.busy_progress_var.set(0.0)
            self._save_persisted_state()
            self._refresh_tree()
            self.status_var.set(tr_log(f"已移除 {removed} 筆未完成剩餘列，僅保留已完成項目（按 Ctrl+Z 可復原）。"))
            win.destroy()

        ttk.Button(btn_row, text="只清除中斷／暫停狀態", command=_do_reset_only).pack(side="left", padx=(0, 6))
        ttk.Button(btn_row, text="移除所有未完成剩餘列", command=_do_remove_pending).pack(side="left", padx=(0, 6))
        ttk.Button(btn_row, text="取消", command=win.destroy).pack(side="right")
        self.app._fit_dialog_to_content(win, min_w=500, min_h=200)

    def _remove_selected_rows(self) -> None:
        if self._running:
            messagebox.showwarning(tr_log("提示"), tr_log("批次執行中，請先停止後再移除列。"), parent=self)
            return
        sel = self.tree.selection()
        if not sel:
            return
        self._push_undo()
        for idx in sorted({int(i) for i in sel if i.isdigit()}, reverse=True):
            if 0 <= idx < len(self._rows):
                self._rows.pop(idx)
        self._save_persisted_state()
        self._refresh_tree()

    def _auto_save_registry(self, out_dir: Optional[Path] = None) -> Path:
        if out_dir is None:
            out_dir = Path(self.app.out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))
        if self._last_export_path is None:
            ts_tag = time.strftime("%Y%m%d_%H%M%S")
            self._last_export_path = out_dir / f"sheet_registry_{ts_tag}.csv"
        return export_rows_to_csv(self._rows, self._last_export_path)

    def _export_csv_dialog(self) -> None:
        if not self._rows:
            messagebox.showinfo(tr_log("提示"), tr_log("目前清單中沒有可匯出的資料。"), parent=self)
            return
        save_path = filedialog.asksaveasfilename(
            parent=self,
            title="匯出批次結果與時間軸登記表",
            initialdir=str(Path(self.app.out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))),
            initialfile=f"時間軸登記表_{time.strftime('%Y%m%d_%H%M')}.csv",
            defaultextension=".csv",
            filetypes=[("CSV 表格 (*.csv)", "*.csv")],
        )
        if not save_path:
            return
        out = export_rows_to_csv(self._rows, Path(save_path))
        self.status_var.set(tr_log(f"✓ 已匯出 {len(self._rows)} 列登記表：{out.name}"))
        self.app.log(tr_log(f"[表格批次] 已匯出 {len(self._rows)} 列登記表至：{out}"))

    def _push_webhook_now(self) -> None:
        if bool(self.app.local_only_privacy_var.get()):
            messagebox.showwarning(
                tr_log("🔒 僅本機模式已攔截雲端回寫"),
                tr_log("目前頂部已勾選「🔒 僅本機模式」，為避免影片標題與紀錄外送至雲端，已禁止回寫 Google 試算表／Webhook。\n請改用「匯出本機 CSV」或先取消勾選「🔒 僅本機模式」。"),
                parent=self,
            )
            return
        wh = self.webhook_url_var.get().strip()
        wh_secret = self.webhook_secret_var.get().strip()
        if not wh:
            messagebox.showinfo(tr_log("提示"), tr_log("請先在上方填入 Google Apps Script Webhook 網址（可點「📋 複製回寫腳本」快速部署）。"), parent=self)
            return
        if not self._rows:
            messagebox.showinfo(tr_log("提示"), tr_log("目前清單中沒有可回寫的資料。"), parent=self)
            return
        dirty_rows = [r for r in self._rows if r.dirty and r.mode != "已登記精華"]
        sel_ids = self.tree.selection()
        if dirty_rows:
            target_rows = dirty_rows
            scope_txt = f"有變更的 {len(target_rows)} 列"
            clear_all = False
        elif sel_ids:
            target_rows = [
                self._rows[int(i)]
                for i in sel_ids
                if i.isdigit() and 0 <= int(i) < len(self._rows)
            ]
            scope_txt = f"選中的 {len(target_rows)} 列"
            clear_all = False
        else:
            target_rows = list(self._rows)
            scope_txt = f"全部 {len(target_rows)} 列"
            clear_all = True
        if not target_rows:
            messagebox.showinfo(tr_log("提示"), tr_log("目前沒有可回寫的資料。"), parent=self)
            return
        self._save_urls_to_config()
        self.status_var.set(tr_log(f"正在回寫{scope_txt}至線上 Google 試算表..."))

        req_lang = get_language()

        def _worker() -> None:
            ok, msg = push_rows_to_webhook(
                wh,
                target_rows,
                clear_and_write=clear_all,
                webhook_secret=wh_secret,
                lang=req_lang,
            )
            def _done() -> None:
                if not self.winfo_exists():
                    return
                if ok:
                    for tr in target_rows:
                        tr.dirty = False
                        if tr.status == "已修改(待回寫)":
                            tr.status = "已完成"
                    self._annotate_rows_from_library(self._rows)
                    self._save_persisted_state()
                    self._refresh_tree()
                    self.status_var.set(f"✓ {msg}")
                    self.app.log(tr_log(f"[表格批次] 回寫成功：{msg}"))
                else:
                    self.status_var.set(msg)
                    messagebox.showerror(tr_log("回寫失敗"), msg, parent=self)
            self.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def append_live_log(self, msg: str) -> None:
        """將即時執行日誌附加到表格視窗下方迷你日誌框"""
        if not self.winfo_exists() or not hasattr(self, "live_log_text"):
            return
        ts = time.strftime("%H:%M:%S")
        from i18n import tr_log
        line = f"[{ts}] {tr_log(msg)}\n"
        self.live_log_text.configure(state="normal")
        self.live_log_text.insert("end", line)
        # 僅保留最近 200 行，避免長時間跑大批次吃記憶體
        lines_cnt = int(self.live_log_text.index("end-1c").split(".")[0])
        if lines_cnt > 220:
            self.live_log_text.delete("1.0", f"{lines_cnt - 200}.0")
        self.live_log_text.see("end")
        self.live_log_text.configure(state="disabled")

    def _report_row_sub_progress(self, row_sub_pct: float, stage_hint: str = "") -> None:
        """將目前執行中單場的子階段百分比折算進整體進度條並同步至主視窗。"""
        sub = max(0.0, min(100.0, float(row_sub_pct)))
        if sub > getattr(self, "_row_sub_pct", 0.0):
            self._row_sub_pct = sub
        else:
            sub = getattr(self, "_row_sub_pct", 0.0)
        overall = compute_sheet_batch_progress(self._batch_done, self._batch_total, sub)
        if overall > getattr(self, "_overall_pct", 0.0):
            self._overall_pct = overall
        else:
            overall = getattr(self, "_overall_pct", 0.0)
        if stage_hint:
            self._heartbeat_stage = stage_hint

        def _apply_prog(pct: float = overall) -> None:
            if self.winfo_exists():
                self.busy_progress_var.set(pct)

        try:
            self.app.after(0, _apply_prog)
        except (tk.TclError, RuntimeError):
            pass
        elapsed = int(max(0.0, time.monotonic() - self._batch_start_ts))
        mm, ss = divmod(elapsed, 60)
        stage = self._heartbeat_stage or t("sheet.stage_processing")
        prog_prefix = f"[{min(self._batch_done + 1, max(1, self._batch_total))}/{max(1, self._batch_total)}] " if self._batch_total > 0 else ""
        self.app.set_progress(overall, f"[{t('toolbar.sheet_batch_plain')}] ⏱ {mm:02d}:{ss:02d}｜{prog_prefix}{stage}")

    def _make_stage_prog_cb(self, lo: float, hi: float) -> Callable[[float, str], None]:
        def _cb(pct: float, msg: str = "") -> None:
            if pct < 0.0:
                self._report_row_sub_progress(lo, msg)
                return
            mapped = lo + (hi - lo) * (max(0.0, min(100.0, float(pct))) / 100.0)
            self._report_row_sub_progress(mapped, msg)

        return _cb

    def _tick_heartbeat(self) -> None:
        self._heartbeat_job = None
        if not self._running or not self.app.winfo_exists():
            return
        elapsed = int(max(0.0, time.monotonic() - self._batch_start_ts))
        mm, ss = divmod(elapsed, 60)
        stage = self._heartbeat_stage or t("sheet.stage_processing")
        prog_prefix = f"[{min(self._batch_done + 1, max(1, self._batch_total))}/{max(1, self._batch_total)}] " if self._batch_total > 0 else ""
        if self.winfo_exists():
            self.status_var.set(f"⏱ {mm:02d}:{ss:02d}｜{prog_prefix}{stage}")
        btn_detail = f"{min(self._batch_done + 1, max(1, self._batch_total))}/{max(1, self._batch_total)}" if self._batch_total > 0 else ""
        self.app._update_sheet_btn_label(True, btn_detail)
        # 同步細粒度整體進度到主畫面進度條，絕不以粗粒度 2% 倒蓋已推進的細粒度進度
        ui_pct = float(self.busy_progress_var.get() or 0.0) if self.winfo_exists() else 0.0
        tracked_pct = float(getattr(self, "_overall_pct", 0.0) or 0.0)
        base_pct = compute_sheet_batch_progress(
            self._batch_done,
            self._batch_total,
            float(getattr(self, "_row_sub_pct", 0.0) or 0.0),
        )
        cur_pct = max(ui_pct, tracked_pct, base_pct)
        self._overall_pct = cur_pct
        self.app.set_progress(cur_pct, f"[{t('toolbar.sheet_batch_plain')}] ⏱ {mm:02d}:{ss:02d}｜{prog_prefix}{stage}")
        self._heartbeat_job = self.app.after(1000, self._tick_heartbeat)

    def _set_stage(self, row: Optional[SheetTaskRow], row_status: str, stage_msg: str) -> None:
        self._heartbeat_stage = stage_msg
        if row is not None and row_status:
            row.status = row_status
            try:
                self._active_row_idx = self._rows.index(row)
            except ValueError:
                self._active_row_idx = None
            # 立即落盤，確保任何時刻中斷都能準確記住「哪一場上次沒轉完」
            self._save_persisted_state()

        def _ui_update(m: str = stage_msg, ridx: Optional[int] = self._active_row_idx) -> None:
            if not self.winfo_exists():
                return
            self.append_live_log(m)
            self._refresh_tree()
            # 取消該列系統藍底選取並捲動至視野中，確保鮮明黃色「執行中」色塊不被蓋掉
            if ridx is not None and self.tree.exists(str(ridx)):
                if str(ridx) in self.tree.selection():
                    self.tree.selection_remove(str(ridx))
                self.tree.see(str(ridx))

        self.app.after(0, _ui_update)

    def _stop_batch(self) -> None:
        self._stop_evt.set()
        if self._dl_cancel_token is not None:
            self._dl_cancel_token.cancel()
        if self.app._vod_cancel_token is not None:
            self.app._vod_cancel_token.cancel()
        if self.app._generic_cancel_token is not None:
            self.app._generic_cancel_token.cancel()
        self.status_var.set(tr_log("⏸ 正在暫停目前下載／分析任務（完成後可修改下載模式並再次下載）..."))

    def _start_batch(self, selected_only: bool = True) -> None:
        if self._running:
            return
        if not self._rows:
            messagebox.showwarning(tr_log("提示"), tr_log("請先匯入本機表格或讀取 Google 試算表。"), parent=self)
            return

        if selected_only:
            sel_ids = self.tree.selection()
            target_rows = [
                self._rows[int(i)]
                for i in sel_ids
                if i.isdigit() and 0 <= int(i) < len(self._rows)
            ]
            if not target_rows:
                messagebox.showinfo(
                    tr_log("提示"),
                    tr_log("請先在上方表格點選 1 場或按住 Ctrl／Shift 多選要執行的直播，再按「★ 執行選中項目」；\n"
                    "若要一次跑完整張表，請點旁邊的「▶ 執行全部待處理」。"),
                    parent=self,
                )
                return
        else:
            # 優先把「已暫停」與「上次中斷(待續)」排在最前面，接著再跑其餘未完成列
            interrupted = [
                r for r in self._rows
                if "已暫停" in (r.status or "") or "上次中斷" in (r.status or "")
            ]
            others = [
                r for r in self._rows
                if "已暫停" not in (r.status or "") and "上次中斷" not in (r.status or "")
            ]
            target_rows = interrupted + others

        # 若目標列中有需要呼叫 AI 找精華的項目，啟動下載前先預檢 API Key 避免跑完下載才報錯
        need_ai_sheet = any(
            r.mode != "已登記精華"
            and classify_sheet_timeline(r.time_range, parse_multi_time_ranges).kind != "exact"
            for r in target_rows
        )
        if need_ai_sheet and not self.app._ensure_llm_api_key_ready("表格批次 AI 找精華", parent=self):
            return

        self._save_urls_to_config()
        self._running = True
        self.app._sync_ui_language_lock()
        self._stop_evt.clear()
        self._last_export_path = None
        self._batch_start_ts = time.monotonic()
        self._batch_total = len(target_rows)
        self._batch_done = 0
        self._row_sub_pct = 0.0
        self._overall_pct = 0.0
        self._active_row_idx = None
        self.busy_progress_var.set(0.0)
        self._heartbeat_stage = t("sheet.stage_preparing", n=len(target_rows))
        self.start_sel_btn.configure(state="disabled")
        self.start_all_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.tree.selection_remove(self.tree.selection())
        skip_done = bool(self.skip_done_var.get()) and (not selected_only)
        for _r in target_rows:
            if is_review_skipped(_r) or _r.mode == "已登記精華":
                continue
            if skip_done and (
                _r.status.strip().lower() in ("已完成", "done", "ok")
                or _r.status.strip().startswith("檔案庫已有切片")
            ):
                continue
            _r.status = "排隊中"
        self._refresh_tree()
        self.app._update_sheet_btn_label(True, f"1/{max(1, len(target_rows))}")
        self.append_live_log(tr_log(f"=== 開始批次執行（目標 {len(target_rows)} 筆；關閉此視窗仍會在背景繼續執行）==="))
        self._tick_heartbeat()

        bg_download_only = bool(self.bg_download_only_var.get())
        use_cloud_cut = bool(self.ai_cloud_cut_var.get())
        timeline_only = bool(self.ai_timeline_only_var.get())
        exact_policy = self.app.sheet_exact_policy_var.get().strip() or "only_specified"
        approx_policy = self.app.sheet_approx_policy_var.get().strip() or "ai_around_only"
        invalid_policy = self.app.sheet_invalid_policy_var.get().strip() or "ai_full"
        webhook_url = self.webhook_url_var.get().strip()
        webhook_secret = self.webhook_secret_var.get().strip()
        downloads_base = Path(__file__).resolve().parent / "downloads"
        generic_out = Path(self.app.generic_out_dir_var.get().strip() or (Path(__file__).resolve().parent / "video_downloads"))
        quality_lbl = to_canonical_zh(self.app.generic_quality_var.get().strip()) or "最高畫質 MP4（預設）"
        browser = self.app._get_selected_browser()
        clips_base = Path(self.app.out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))
        local_only = bool(self.app.local_only_privacy_var.get())
        live_from_start = bool(self.app.live_from_start_var.get()) if hasattr(self.app, "live_from_start_var") else False
        prefer_streamlink_twitch = bool(self.app.prefer_streamlink_twitch_var.get()) if hasattr(self.app, "prefer_streamlink_twitch_var") else True
        youtube_sponsorblock = bool(self.app.youtube_sponsorblock_var.get()) if hasattr(self.app, "youtube_sponsorblock_var") else False
        song_mode_snapshot = (
            to_canonical_zh(self.song_split_mode_var.get().strip())
            if getattr(self, "_song_split_unlocked", False)
            else "一般精華（不拆歌）"
        )
        app_song_mode_snapshot = (
            to_canonical_zh(self.app.song_split_mode_var.get().strip())
            if getattr(self.app, "_song_split_unlocked", False)
            else "一般精華（不拆歌）"
        )
        def _safe_float(var: Any, default: float) -> float:
            try:
                return float(var.get())
            except (ValueError, TypeError, tk.TclError, AttributeError):
                return default

        def _safe_int(var: Any, default: int) -> int:
            try:
                return int(var.get())
            except (ValueError, TypeError, tk.TclError, AttributeError):
                return default

        batch_ui_lang = get_language()
        if hasattr(self.app, "_snapshot_pipeline_params"):
            ai_params = dict(self.app._snapshot_pipeline_params())
            ai_params.update({
                "local_only": local_only,
                "clips_base_dir": str(clips_base),
                "browser": browser,
                "ui_language": ai_params.get("ui_language") or batch_ui_lang,
            })
        else:
            ai_params = {
                "model_name": self.app.model_var.get().strip() or "gemini-3.5-flash-lite",
                "provider": self.app.llm_provider_var.get().strip(),
                "base_url": self.app.llm_base_url_var.get().strip(),
                "multiplier": _safe_float(self.app.multiplier_var, 2.5),
                "top_k": _safe_int(self.app.top_k_var, 8),
                "merge_gap": _safe_int(self.app.merge_gap_var, 90),
                "before_sec": _safe_int(self.app.before_sec_var, 210),
                "after_sec": _safe_int(self.app.after_sec_var, 45),
                "asr_engine_label": self.app.tab1_asr_engine_lbl_var.get(),
                "srt_model": self.app.srt_model_var.get().strip(),
                "srt_lang_label": self.app.srt_lang_lbl_var.get(),
                "srt_ggml_cli": self.app.srt_ggml_cli_var.get().strip() if hasattr(self.app, "srt_ggml_cli_var") else "",
                "srt_ggml_model": self.app.srt_ggml_model_var.get().strip() if hasattr(self.app, "srt_ggml_model_var") else "",
                "streamer_memory_enabled": bool(self.app.streamer_memory_enabled_var.get()),
                "ai_chunk_size": _safe_int(self.app.ai_chunk_size_var, 5),
                "ai_timeout_sec": _safe_int(self.app.ai_timeout_sec_var, 90),
                "glossary_ai_select": bool(self.app.glossary_ai_select_var.get()),
                "song_lyrics_fallback": bool(self.app.song_lyrics_fallback_var.get()) if hasattr(self.app, "song_lyrics_fallback_var") else True,
                "local_only": local_only,
                "clips_base_dir": str(clips_base),
                "offset": _safe_float(self.app.offset_var, 0.0),
                "padding": _safe_float(self.app.padding_var, 3.0),
                "accurate_cut": bool(self.app.accurate_cut_var.get()),
                "browser": browser,
                "ui_language": batch_ui_lang,
            }

        def _bg_log(msg: str) -> None:
            self.app.after(0, lambda m=msg: self.append_live_log(m))

        def _run_ai_for_row(
            row: SheetTaskRow,
            focus_points: Optional[List[int]] = None,
            include_full_scan: bool = True,
        ) -> tuple[bool, List[str], str]:
            """執行 AI 精華搜尋（支援全場、僅指定大概時間點、或兩者都找），回傳 (ok, 時間軸條列清單, 輸出目錄說明)"""
            short_title = (row.title or row.url)[:28]
            self._set_stage(
                row,
                "下載素材中...",
                t("sheet.stage_dl_cloud" if use_cloud_cut else "sheet.stage_dl_full", title=short_title),
            )
            self._report_row_sub_progress(1.0)
            assets = self.app._download_assets_for_url(
                row.url, use_progress=False, tag="表格批次", background=True,
                browser_override=browser, cloud_cut_mode_override=use_cloud_cut,
                live_from_start_override=live_from_start,
                prefer_streamlink_twitch_override=prefer_streamlink_twitch,
                youtube_sponsorblock_override=youtube_sponsorblock,
                progress_cb_override=self._make_stage_prog_cb(0.0, 35.0),
            )
            self._report_row_sub_progress(35.0)
            if assets.get("_cancelled"):
                row.status = "已取消"
                return False, [], ""
            self.app._apply_downloaded_assets_to_ui(row.url, assets, update_url=False, background=True)
            if row.group and assets.get("folder_name"):
                self.app.vod_group_map[str(assets["folder_name"])] = row.group

            # 解析本列拆歌模式：優先讀取試算表「模式」欄關鍵字，否則套用表單設定／主畫面設定
            raw_mode_txt = str(row.mode or "").strip()
            if any(k in raw_mode_txt for k in ("僅拆歌", "只拆歌", "純拆歌", "僅歌曲")):
                eff_song_mode = "僅拆歌曲"
            elif "不拆歌" in raw_mode_txt:
                eff_song_mode = "一般精華（不拆歌）"
            elif any(k in raw_mode_txt for k in ("拆歌", "歌曲", "歌回")):
                eff_song_mode = "歌曲 ＋ 雜談精華"
            else:
                sel_sm = song_mode_snapshot
                eff_song_mode = sel_sm if sel_sm in SONG_SPLIT_MODES else (app_song_mode_snapshot or "一般精華（不拆歌）")
            scan_params = dict(ai_params)
            scan_params.update({
                "song_split_mode": eff_song_mode,
                "video_path": str(assets.get("video") or ""),
                "subtitle_path": str(assets.get("subtitle") or ""),
                "chat_path": str(assets.get("chat") or ""),
                "vod_title": str(assets.get("title") or row.title or ""),
                "vod_uploader": str(assets.get("uploader") or ""),
                "vod_url": row.url,
                "vod_folder": str(assets.get("folder_name") or ""),
            })
            clip_dir = resolve_clip_subfolder(
                base_output_dir=clips_base,
                vod_folder_name=str(assets.get("folder_name") or ""),
                video_path=Path(str(assets.get("video") or "")) if assets.get("video") else None,
                vod_title=str(assets.get("title") or row.title or ""),
            )

            saved_main_clusters = list(getattr(self.app, "clusters", []) or [])
            saved_main_clips = list(getattr(self.app, "clips", []) or [])
            saved_main_songs = list(getattr(self.app, "_detected_song_clips", []) or [])
            try:
                merged_clusters: List[HotspotCluster] = []
                if include_full_scan:
                    self._set_stage(
                        row,
                        "掃描熱點中...",
                        t("sheet.stage_scan", mode=translate_sheet_mode(eff_song_mode), title=short_title),
                    )
                    scan_stage_params = dict(scan_params)
                    scan_stage_params["_progress_cb"] = self._make_stage_prog_cb(35.0, 52.0)
                    if self.app._do_rust_scan(params_override=scan_stage_params):
                        merged_clusters.extend(self.app.clusters)
                    self._report_row_sub_progress(52.0)
                if focus_points:
                    for pt in focus_points:
                        # 避免與全場熱點過近重複（±45 秒內視為已涵蓋）
                        if any(abs(c.peak_sec - pt) <= 45 for c in merged_clusters):
                            continue
                        merged_clusters.append(
                            HotspotCluster(
                                start_sec=max(0, pt - 15),
                                end_sec=pt + 15,
                                peak_sec=pt,
                                peak_count=999,
                                total_count=999,
                            )
                        )
                    merged_clusters.sort(key=lambda c: c.start_sec)
                self.app.clusters = merged_clusters

                if not self.app.clusters and not getattr(self.app, "_detected_song_clips", None):
                    row.status = "無熱點"
                    return False, [], ""
                _songs_cnt = len(getattr(self.app, "_detected_song_clips", None) or [])
                self._set_stage(
                    row,
                    "AI 分析中...",
                    t("sheet.stage_ai_found_songs", clusters=len(self.app.clusters), songs=_songs_cnt, title=short_title)
                    if _songs_cnt > 0
                    else t("sheet.stage_ai_found", clusters=len(self.app.clusters), title=short_title),
                )
                def _ai_stage_cb(p_val: float, msg: str = "") -> None:
                    v = max(0.0, min(100.0, float(p_val)))
                    if v <= 70.0:
                        # 局部轉錄（0~70%）映射至單場權重 52%~70%
                        mapped = 52.0 + (v / 70.0) * 18.0
                    else:
                        # AI 批次分析（70~100%）映射至單場權重 70%~88%
                        mapped = 70.0 + ((v - 70.0) / 30.0) * 18.0
                    self._report_row_sub_progress(mapped, msg)

                ai_stage_params = dict(scan_params)
                ai_stage_params["_progress_cb"] = _ai_stage_cb
                if not self.app._do_gemini_analysis(params_override=ai_stage_params, clip_dir_override=clip_dir):
                    row.status = "無精華"
                    return False, [], ""
                self._report_row_sub_progress(88.0)
                if not timeline_only:
                    self._set_stage(
                        row,
                        "無損切片中...",
                        t("sheet.stage_cutting", n=len(self.app.clips), title=short_title),
                    )
                    cut_stage_params = dict(scan_params)
                    cut_stage_params["_progress_cb"] = self._make_stage_prog_cb(88.0, 100.0)
                    self.app._do_ffmpeg_cut(out_dir_override=clip_dir, params_override=cut_stage_params, background=True)
                self._report_row_sub_progress(100.0)

                out_clip_dir = clip_dir
                sel_clips = [c for c in self.app.clips if c.selected]
                ts_lines: List[str] = []
                new_clip_rows: List[SheetTaskRow] = []
                eff_group = row.group or self.app.vod_group_map.get(str(assets.get("folder_name") or ""), "")
                for c in sel_clips:
                    ts_str = f"{format_seconds(int(c.start_time))}-{format_seconds(int(c.end_time))}"
                    disp_t = format_clip_export_title(c, ui_language=batch_ui_lang)
                    ts_lines.append(f"{ts_str} {disp_t}".strip())
                    clip_sum = build_clip_comment(c, ui_language=batch_ui_lang)
                    new_clip_rows.append(
                        SheetTaskRow(
                            row_index=0,
                            status="已登記" if timeline_only else "已切出",
                            mode="已登記精華",
                            group=eff_group,
                            url=row.url,
                            time_range=ts_str,
                            title=disp_t,
                            summary=clip_sum,
                            output_file=str(out_clip_dir) if not timeline_only else "（僅登記時間軸）",
                            review_status="待審核" if timeline_only else "保留",
                        )
                    )
                self._replace_logged_clip_rows_for_url(row.url, new_clip_rows)
                if not row.title:
                    row.title = str(assets.get("title") or "")
                return True, ts_lines, (str(out_clip_dir) if not timeline_only else "（僅登記時間軸）")
            finally:
                # 還原主畫面 clusters / clips / songs 狀態，防範背景批次與主畫面互踩
                self.app.clusters = saved_main_clusters
                self.app.clips = saved_main_clips
                if hasattr(self.app, "_detected_song_clips"):
                    self.app._detected_song_clips = saved_main_songs

        def _worker() -> None:
            done_cnt = 0
            fail_cnt = 0
            snapshot_rows = list(target_rows)
            try:
                for row in snapshot_rows:
                    if self._stop_evt.is_set():
                        break
                    if is_review_skipped(row):
                        continue
                    if to_canonical_zh((row.mode or "").strip()) == "已登記精華":
                        continue
                    row_st_canon = to_canonical_zh((row.status or "").strip())
                    if skip_done and (
                        row_st_canon.lower() in ("已完成", "done", "ok")
                        or row_st_canon.startswith("檔案庫已有切片")
                    ):
                        continue

                    cls = classify_sheet_timeline(row.time_range, parse_multi_time_ranges)
                    short_row_lbl = (row.title or row.url)[:24]
                    self._row_sub_pct = 0.0
                    self._set_stage(
                        row,
                        "背景下載中..." if bg_download_only else "執行中...",
                        t("sheet.stage_handling", title=short_row_lbl, kind=cls.kind),
                    )

                    try:
                        if bg_download_only:
                            # 純背景下載素材至 downloads/，完全不碰主畫面任何狀態！
                            # 若有勾選「AI 模式免載整片」，只抓輕量彈幕＋字幕；否則才下載完整原片
                            want_video = not use_cloud_cut
                            row.mode = "背景下載(免載原片)" if use_cloud_cut else "背景下載素材"
                            short_t = (row.title or row.url)[:28]
                            self._set_stage(
                                row,
                                "背景下載中...",
                                t("sheet.stage_bg_cloud" if use_cloud_cut else "sheet.stage_bg_full", title=short_t),
                            )
                            tok = DownloadCancelToken()
                            self._dl_cancel_token = tok
                            existing = find_existing_downloaded_vod(downloads_base, row.url)
                            if existing is not None:
                                need_v = bool(existing.get("missing_video")) and want_video
                                need_c = bool(existing.get("missing_chat"))
                                if need_v or need_c:
                                    patch_t = dict(existing)
                                    patch_t["missing_video"] = need_v
                                    patch_t["missing_chat"] = need_c
                                    assets = download_missing_vod_assets(
                                        url=row.url,
                                        existing=patch_t,
                                        cookies_from_browser=browser or None,
                                        log=_bg_log,
                                        progress_cb=self._make_stage_prog_cb(0.0, 100.0),
                                    )
                                else:
                                    assets = existing
                                    _bg_log(tr_log(f"[純背景下載] 本機已有素材，直接沿用：{existing.get('folder_name')}"))
                            else:
                                assets = download_vod_assets(
                                    url=row.url,
                                    output_dir=downloads_base,
                                    cookies_from_browser=browser or None,
                                    download_video=want_video,
                                    download_chat=True,
                                    live_from_start=live_from_start,
                                    prefer_streamlink_twitch=prefer_streamlink_twitch,
                                    youtube_sponsorblock=youtube_sponsorblock,
                                    cancel_token=tok,
                                    log=_bg_log,
                                    progress_cb=self._make_stage_prog_cb(0.0, 100.0),
                                )
                            if row.group and assets.get("folder_name"):
                                self.app.vod_group_map[str(assets["folder_name"])] = row.group
                            if not row.title and assets.get("title"):
                                row.title = str(assets.get("title"))
                            vid_p = assets.get("video")
                            row.status = "檔案庫已有原片"
                            row.output_file = str(vid_p) if vid_p else ""
                            row.summary = "已背景下載完成（雙擊此列即可直接載入主畫面分析剪裁）"
                            done_cnt += 1

                        elif cls.kind == "exact":
                            row.mode = "指定時間軸+AI" if exact_policy == "specified_plus_ai" else "指定時間軸"
                            saved_files: List[str] = []
                            formatted_ranges: List[str] = []
                            seg_total = max(1, len(cls.exact_segments))
                            seg_span = 40.0 if exact_policy == "specified_plus_ai" else 100.0
                            for seg_idx, (s_sec, e_sec) in enumerate(cls.exact_segments, start=1):
                                if self._stop_evt.is_set():
                                    raise DownloadCancelledError("使用者停止批次")
                                cname = row.title.strip()
                                if cname and len(cls.exact_segments) > 1:
                                    cname = f"{cname}_{seg_idx:02d}"
                                tok = DownloadCancelToken()
                                self._dl_cancel_token = tok
                                s_lo = ((seg_idx - 1) / float(seg_total)) * seg_span
                                s_hi = (seg_idx / float(seg_total)) * seg_span
                                res = download_generic_video(
                                    url=row.url,
                                    output_dir=generic_out,
                                    quality_label=quality_lbl,
                                    cookies_from_browser=browser or None,
                                    start_sec=s_sec,
                                    end_sec=e_sec,
                                    custom_filename=cname,
                                    cancel_token=tok,
                                    log=_bg_log,
                                    progress_cb=self._make_stage_prog_cb(s_lo, s_hi),
                                )
                                fp = res.get("file")
                                if fp:
                                    saved_files.append(str(fp))
                                formatted_ranges.append(format_range_prefix(s_sec, e_sec).strip("()"))

                            extra_ts: List[str] = []
                            extra_out = ""
                            if exact_policy == "specified_plus_ai" and not self._stop_evt.is_set():
                                ok_ai, extra_ts, extra_out = _run_ai_for_row(row, focus_points=None, include_full_scan=True)
                                if not ok_ai:
                                    extra_ts = []

                            all_lines = formatted_ranges + extra_ts
                            row.status = "已完成"
                            row.time_range = "\n".join(all_lines) if extra_ts else ", ".join(formatted_ranges)
                            row.output_file = " | ".join(saved_files + ([extra_out] if extra_out else []))
                            row.summary = (
                                f"指定 {len(formatted_ranges)} 段＋AI 新增 {len(extra_ts)} 支精華"
                                if extra_ts
                                else f"已完成指定 {len(formatted_ranges)} 段"
                            )
                            done_cnt += 1

                        elif cls.kind == "approx_points":
                            if approx_policy == "skip":
                                row.status = "已略過"
                                row.summary = f"僅標記大概時間點（{row.time_range}），依偏好設定略過"
                                continue
                            inc_all = approx_policy == "ai_around_and_all"
                            row.mode = "AI時間點+全場" if inc_all else "AI精準搜時間點"
                            ok_ai, ts_lines, out_desc = _run_ai_for_row(
                                row, focus_points=cls.approx_points, include_full_scan=inc_all
                            )
                            if ok_ai:
                                row.status = "已完成"
                                row.time_range = "\n".join(ts_lines)
                                row.summary = f"AI 依 {len(cls.approx_points)} 個時間點共登記 {len(ts_lines)} 支精華"
                                row.output_file = out_desc
                                done_cnt += 1
                            else:
                                fail_cnt += 1

                        elif cls.kind == "invalid":
                            if invalid_policy == "skip":
                                row.status = "時間軸錯誤"
                                row.summary = f"時間軸格式錯誤（{row.time_range}），依偏好設定已略過不下載"
                                fail_cnt += 1
                                continue
                            row.mode = "AI自動備援"
                            orig_note = row.time_range.strip()
                            ok_ai, ts_lines, out_desc = _run_ai_for_row(row, focus_points=None, include_full_scan=True)
                            if ok_ai:
                                row.status = "已完成"
                                row.time_range = "\n".join(ts_lines)
                                row.summary = f"原註記「{orig_note[:24]}」→ AI 全場共登記 {len(ts_lines)} 支精華"
                                row.output_file = out_desc
                                done_cnt += 1
                            else:
                                fail_cnt += 1

                        else:
                            # empty：AI 全場找精華（若試算表模式欄已填拆歌關鍵字則保留供 _run_ai_for_row 識別）
                            if not any(k in str(row.mode or "") for k in ("拆歌", "歌曲", "歌回")):
                                row.mode = "AI找精華"
                            ok_ai, ts_lines, out_desc = _run_ai_for_row(row, focus_points=None, include_full_scan=True)
                            if ok_ai:
                                row.status = "已完成"
                                row.time_range = "\n".join(ts_lines)
                                row.summary = f"AI 共登記 {len(ts_lines)} 支精華時間軸"
                                row.output_file = out_desc
                                done_cnt += 1
                            else:
                                fail_cnt += 1
                    except DownloadCancelledError:
                        row.status = "已暫停(可改模式續跑)"
                        row.summary = "已暫停，修改上方下載／AI 模式後按「★ 執行選中項目」或「▶ 接續跑未完成」即可用新模式重跑"
                        self._save_persisted_state()
                        break
                    except Exception as exc:
                        if self._stop_evt.is_set():
                            row.status = "已暫停(可改模式續跑)"
                            row.summary = "已暫停，修改上方下載／AI 模式後按「★ 執行選中項目」或「▶ 接續跑未完成」即可用新模式重跑"
                            self._save_persisted_state()
                            break
                        row.status = "失敗"
                        row.summary = str(exc)
                        self.app.log(tr_log(f"[表格批次失敗] {row.title or row.url}：{exc}"))
                        fail_cnt += 1

                    if self._stop_evt.is_set():
                        if row.status in ("已取消", "執行中...", "背景下載中...", "下載素材中...", "掃描熱點中...", "AI 分析中...", "無損切片中..."):
                            row.status = "已暫停(可改模式續跑)"
                            row.summary = "已暫停，修改上方下載／AI 模式後按「★ 執行選中項目」或「▶ 接續跑未完成」即可用新模式重跑"
                        self._save_persisted_state()
                        break

                    # 每完成一列即自動存檔本機狀態 JSON（重開程式不遺失；不自動於 clips/ 產生 CSV，改由手動按「匯出 CSV」）
                    self._batch_done += 1
                    self._row_sub_pct = 0.0
                    pct = compute_sheet_batch_progress(self._batch_done, self._batch_total, 0.0)
                    self._overall_pct = pct
                    self._save_persisted_state()

                    def _after_row(prog: float = pct) -> None:
                        if not self.winfo_exists():
                            return
                        self.busy_progress_var.set(prog)
                        self._refresh_tree()
                        self.status_var.set(tr_log(f"已完成 {self._batch_done}/{self._batch_total} 筆（進度已自動保存）"))

                    self.app.after(0, _after_row)

                if webhook_url and not self._stop_evt.is_set() and not bg_download_only and done_cnt > 0:
                    # 僅於使用者主動點擊回寫按鈕時才輸出至線上試算表，批次完成不自動外送
                    self.app.log(tr_log("[表格批次] 批次結果已保存在本機表格清單；確認內容無誤後，請手動點擊「☁️ 回寫線上試算表」輸出。"))
            finally:
                paused_idx = self._active_row_idx if self._stop_evt.is_set() else None

                def _finish() -> None:
                    self._running = False
                    self._active_row_idx = None
                    with self._rows_lock:
                        for _rem in self._rows:
                            if (_rem.status or "").strip() == "排隊中":
                                _rem.status = "待處理"
                    self._sync_active_profile(save_rows=True)
                    if self._heartbeat_job is not None:
                        try:
                            self.app.after_cancel(self._heartbeat_job)
                        except Exception:
                            pass
                        self._heartbeat_job = None
                    self.app._update_sheet_btn_label(False)
                    self.app._sync_ui_language_lock()
                    was_paused = self._stop_evt.is_set()
                    self.app.set_progress(0.0, tr_log("待命"))
                    if not self.winfo_exists():
                        return
                    self.busy_progress_var.set(100.0 if (done_cnt > 0 and not was_paused) else 0.0)
                    self.start_sel_btn.configure(state="normal")
                    self.start_all_btn.configure(state="normal")
                    self.stop_btn.configure(state="disabled")
                    if getattr(self, "_song_split_unlocked", False):
                        self._lock_song_split_mode(reason="批次任務結束自動歸位")
                    self._refresh_tree()
                    if was_paused:
                        if paused_idx is not None and self.tree.exists(str(paused_idx)):
                            self.tree.selection_set(str(paused_idx))
                            self.tree.see(str(paused_idx))
                            self._update_selection_btn_label()
                        done_msg = t("sheet.stage_done_paused")
                    else:
                        reg_note = t("sheet.stage_saved_to", path=self._last_export_path) if self._last_export_path else ""
                        done_msg = t("sheet.stage_done_summary", done=done_cnt, fail=fail_cnt, note=reg_note)
                    self.status_var.set(done_msg)
                    self.append_live_log(f"=== {done_msg} ===")
                    self.app.log(f"[{t('toolbar.sheet_batch_plain')}] {done_msg}")
                self.app.after(0, _finish)

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_song_split_lock_ui(self) -> None:
        """依目前語系刷新表單拆歌鎖定按鈕與提示文案（與主畫面一致）。"""
        unlocked = bool(getattr(self, "_song_split_unlocked", False))
        if hasattr(self, "song_split_lock_btn"):
            if unlocked:
                self.song_split_lock_btn.configure(text=tr_text("🔒 鎖定拆歌"), style="UnlockActive.TButton")
            else:
                self.song_split_lock_btn.configure(text=tr_text("🔓 解鎖拆歌"), style="Compact.TButton")
        if hasattr(self, "song_split_unlock_hint"):
            if unlocked:
                self.song_split_unlock_hint.configure(text=tr_text("⚠️ 已解鎖拆歌"))
                if not self.song_split_unlock_hint.winfo_ismapped():
                    self.song_split_unlock_hint.pack(side="left", padx=(6, 0))
            else:
                self.song_split_unlock_hint.configure(text="")
                if self.song_split_unlock_hint.winfo_ismapped():
                    self.song_split_unlock_hint.pack_forget()
        if not unlocked and hasattr(self, "song_split_mode_var"):
            self.song_split_mode_var.set(tr_text("🔒 一般精華（拆歌已鎖定）"))

    def _toggle_song_split_lock(self) -> None:
        """切換表單拆歌模式的解鎖／上鎖狀態，防止滑鼠滾輪誤滑或忘記切回一般精華。"""
        if getattr(self, "_song_split_unlocked", False):
            self._lock_song_split_mode(reason="手動鎖定")
            return
        self._song_split_unlocked = True
        if self.song_split_mode_var.get().strip().startswith("🔒"):
            self.song_split_mode_var.set(tr_text("一般精華（不拆歌）"))
        if hasattr(self, "sheet_song_cb"):
            self.sheet_song_cb.configure(state="readonly")
        self._refresh_song_split_lock_ui()
        self.append_live_log(tr_log("[拆歌模式] 已解鎖表單拆歌選單；可切換「歌曲 ＋ 雜談精華」或「僅拆歌曲」（批次結束後將自動重新上鎖）。"))

    def _lock_song_split_mode(self, reason: str = "", silent: bool = False) -> None:
        """將表單拆歌模式重設回一般精華並上鎖停用。"""
        was_unlocked = bool(getattr(self, "_song_split_unlocked", False))
        prev_mode = to_canonical_zh(self.song_split_mode_var.get().strip()) if hasattr(self, "song_split_mode_var") else ""
        self._song_split_unlocked = False
        if hasattr(self, "sheet_song_cb"):
            self.sheet_song_cb.configure(state="disabled")
        self._refresh_song_split_lock_ui()
        if not silent and (was_unlocked or prev_mode in ("歌曲 ＋ 雜談精華", "僅拆歌曲")):
            why = f"（{reason}）" if reason else ""
            self.append_live_log(tr_log(f"[拆歌模式] 表單已自動重設為「一般精華」並重新上鎖防誤觸{why}。"))

    def _on_close(self) -> None:
        if self._running:
            # 執行中按 ✕ 只隱藏視窗至背景繼續跑，只有按「⏹ 停止」或關閉整個主程式才會中止
            self.withdraw()
            self.app._update_sheet_btn_label(True)
            self.app.log(tr_log("[表格批次] 視窗已隱藏並在背景繼續執行（點右上「表格批次（背景執行中）」可隨時叫回按「⏸ 暫停」，亦可直接點主畫面停止按鈕或關閉主程式中止）。"))
            return
        self.app._update_sheet_btn_label(False)
        self.app._sheet_window = None
        self.destroy()

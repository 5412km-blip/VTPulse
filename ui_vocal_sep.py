"""ui_vocal_sep.py - 第 2 分頁「🎙️ 人聲 / 背景分離」獨立 UI 模組"""

from __future__ import annotations

import copy
import math
from i18n import t, to_canonical_zh, tr_log, tr_text
import os
import subprocess
import sys
import threading
import tkinter as tk
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from ui_theme import bind_tree_standard_shortcuts, collect_droppable_paths, enable_drag_multi_select
from typing import Any, Dict, List, Optional, Sequence

from media_ops import (
    extract_all_audio_tracks,
    probe_audio_tracks,
)
from vocal_separator import (
    MODEL_PRESETS,
    PRESET_BY_KEY,
    PRESET_BY_LABEL,
    PROJECT_ROOT,
    SEP_MODELS_DIR,
    SUPPORTED_MEDIA_EXTS,
    VIDEO_EXTS,
    SeparationJob,
    SeparationResult,
    detect_nvidia_gpu,
    install_separator_backend,
    is_separator_installed,
    list_cached_models,
    probe_separator_env,
    run_separation_job,
)


@dataclass
class SepQueueItem:
    path: Path
    status: str = "待處理"
    output_summary: str = ""
    outputs: List[Path] = field(default_factory=list)
    vocals_path: Optional[Path] = None
    audio_track_index: Optional[int] = None


def _open_path_in_os(path: Path) -> None:
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception:
        pass


OUTPUT_MODE_AUDIO_ONLY = "audio_only"
OUTPUT_MODE_REMUX_VOCALS = "remux_vocals"
OUTPUT_MODE_REMIX_LOWER_BGM = "remix_lower_bgm"
OUTPUT_MODE_REMUX_INST = "remux_inst"
OUTPUT_MODE_CUSTOM = "custom"

OUTPUT_MODE_SPECS: List[tuple[str, str]] = [
    (OUTPUT_MODE_AUDIO_ONLY, "vsep.out_mode_audio_only"),
    (OUTPUT_MODE_REMUX_VOCALS, "vsep.out_mode_remux_vocals"),
    (OUTPUT_MODE_REMIX_LOWER_BGM, "vsep.out_mode_remix_lower_bgm"),
    (OUTPUT_MODE_REMUX_INST, "vsep.out_mode_remux_inst"),
    (OUTPUT_MODE_CUSTOM, "vsep.out_mode_custom"),
]


def resolve_output_mode_from_flags(
    remux_vocals: bool,
    remux_inst: bool,
    export_remix: bool,
    remix_remux: bool,
) -> str:
    """依既有 4 個布林旗標推導最匹配的「輸出成品」模式，確保舊版 config.json 向後相容。"""
    rv = bool(remux_vocals)
    ri = bool(remux_inst)
    er = bool(export_remix)
    rr = bool(remix_remux)
    if not rv and not ri and not er and not rr:
        return OUTPUT_MODE_AUDIO_ONLY
    if rv and not ri and not er and not rr:
        return OUTPUT_MODE_REMUX_VOCALS
    if not rv and ri and not er and not rr:
        return OUTPUT_MODE_REMUX_INST
    if not rv and not ri and er and rr:
        return OUTPUT_MODE_REMIX_LOWER_BGM
    return OUTPUT_MODE_CUSTOM


def resolve_item_output_dir(src_path: Path, same_dir: bool, custom_out_dir: str) -> Path:
    """解析單一輸入檔的輸出目錄：勾選同資料夾時輸出至來源檔所在目錄，否則用自訂目錄。"""
    if same_dir:
        try:
            return Path(src_path).resolve().parent
        except Exception:
            return Path(src_path).parent
    return Path(str(custom_out_dir or "").strip() or (PROJECT_ROOT / "vocal_separated"))


class VocalSeparatorTab(ttk.Frame):
    """第 3 頁：人聲與背景音軌分離工作台（融合 audio-separator / MSST-GUI / pymss / Demucs 優點）"""

    def __init__(self, master: ttk.Notebook, app: Any) -> None:
        super().__init__(master)
        self.app = app
        self._items: List[SepQueueItem] = []
        self._undo_stack: List[List[SepQueueItem]] = []
        self._running = False
        self._installing = False
        self._cancel_event = threading.Event()

        # --- 設定變數 ---
        default_out = str(PROJECT_ROOT / "vocal_separated")
        self.out_dir_var = tk.StringVar(value=default_out)
        self.same_dir_var = tk.BooleanVar(value=False)
        self._last_output_dir: Optional[Path] = None
        self.preset_label_var = tk.StringVar(value=MODEL_PRESETS[0].label)
        self.custom_model_var = tk.StringVar(value="")
        self.stem_mode_var = tk.StringVar(value="both")
        self.output_format_var = tk.StringVar(value="WAV")
        self.use_autocast_var = tk.BooleanVar(value=True)
        self.chain_deverb_var = tk.BooleanVar(value=False)
        self.remux_vocals_var = tk.BooleanVar(value=False)
        self.remux_inst_var = tk.BooleanVar(value=False)
        self.export_remix_var = tk.BooleanVar(value=False)
        self.remix_vocals_db_var = tk.StringVar(value="0.0")
        self.remix_inst_db_var = tk.StringVar(value="-12.0")
        self.remix_remux_var = tk.BooleanVar(value=False)
        self._output_mode_key: str = OUTPUT_MODE_AUDIO_ONLY
        self.output_mode_var = tk.StringVar(value=t("vsep.out_mode_audio_only"))

        self.env_status_var = tk.StringVar(value="切換至此分頁時自動偵測隔離分離引擎狀態...")
        self.preset_hint_var = tk.StringVar(value="")
        self.progress_text_var = tk.StringVar(value="就緒")
        self._env_status_loaded = False

        self._build_ui()
        self._on_preset_changed()
        self._sync_output_mode_ui(apply_flags=False)
        self._sync_same_dir_ui()

    def ensure_env_status_loaded(self) -> None:
        """首次切換至人聲分離分頁時再背景探測隔離引擎狀態，避免拖慢主程式冷啟動。"""
        if self._env_status_loaded:
            return
        self._env_status_loaded = True
        self._refresh_env_status_async()

    # ==========================================================
    # 介面建構
    # ==========================================================
    def _build_ui(self) -> None:
        # 1. 引擎狀態與一鍵安裝列
        env_frame = ttk.LabelFrame(self, text="1. 分離引擎狀態（獨立隔離於 bin/audio_separator，不影響主環境）")
        env_frame.pack(fill="x", padx=8, pady=(6, 4))

        env_row = ttk.Frame(env_frame)
        env_row.pack(fill="x", padx=6, pady=5)
        ttk.Label(env_row, textvariable=self.env_status_var, anchor="w").pack(side="left", fill="x", expand=True)
        self.install_btn = ttk.Button(env_row, text="⬇️ 一鍵安裝分離引擎", command=self._start_install)
        self.install_btn.pack(side="right", padx=(4, 0))
        ttk.Button(env_row, text="📂 模型快取", command=self._open_models_dir).pack(side="right", padx=(4, 0))
        ttk.Button(env_row, text="🔄 重新偵測", command=self._refresh_env_status_async).pack(side="right", padx=(4, 0))

        # 2. 模型選擇與後處理設定
        cfg_frame = ttk.LabelFrame(self, text="2. 模型預設、串接管線與 VTuber 剪輯後處理")
        cfg_frame.pack(fill="x", padx=8, pady=4)

        row0 = ttk.Frame(cfg_frame)
        row0.pack(fill="x", padx=6, pady=(6, 3))
        ttk.Label(row0, text="分離場景預設：").pack(side="left")
        preset_combo = ttk.Combobox(
            row0,
            textvariable=self.preset_label_var,
            values=[p.label for p in MODEL_PRESETS],
            state="readonly",
            width=52,
        )
        preset_combo.pack(side="left", padx=(4, 10))
        preset_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_preset_changed(save=True))

        ttk.Label(row0, text="自訂模型檔名(選填)：").pack(side="left")
        _cm_ent = ttk.Entry(row0, textvariable=self.custom_model_var, width=26)
        _cm_ent.pack(side="left", fill="x", expand=True, padx=(4, 0))
        _cm_ent.bind("<FocusOut>", lambda _e: self._schedule_app_save(), add="+")
        _cm_ent.bind("<Return>", lambda _e: self._schedule_app_save(), add="+")

        ttk.Label(cfg_frame, textvariable=self.preset_hint_var, foreground="#445566").pack(
            fill="x", padx=8, pady=(0, 4)
        )

        row1 = ttk.Frame(cfg_frame)
        row1.pack(fill="x", padx=6, pady=(2, 4))
        ttk.Label(row1, text="輸出音軌：").pack(side="left")
        self.stem_both_rb = ttk.Radiobutton(
            row1,
            text=t("tab2.stem_both"),
            variable=self.stem_mode_var,
            value="both",
            command=self._schedule_app_save,
        )
        self.stem_both_rb._vtp_i18n_key = "tab2.stem_both"
        self.stem_both_rb.pack(side="left", padx=(2, 8))
        ttk.Radiobutton(row1, text="僅人聲", variable=self.stem_mode_var, value="vocals", command=self._schedule_app_save).pack(side="left", padx=(0, 8))
        ttk.Radiobutton(row1, text="僅背景／伴奏", variable=self.stem_mode_var, value="instrumental", command=self._schedule_app_save).pack(side="left", padx=(0, 14))

        ttk.Label(row1, text="格式：").pack(side="left")
        _fmt_cb = ttk.Combobox(
            row1,
            textvariable=self.output_format_var,
            values=["WAV", "FLAC", "MP3"],
            state="readonly",
            width=7,
        )
        _fmt_cb.pack(side="left", padx=(2, 12))
        _fmt_cb.bind("<<ComboboxSelected>>", lambda _e: self._schedule_app_save(), add="+")

        ttk.Checkbutton(row1, text="GPU FP16 加速", variable=self.use_autocast_var, command=self._schedule_app_save).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(
            row1,
            text="二階段串接去混響 (De-Reverb)",
            variable=self.chain_deverb_var,
            command=self._schedule_app_save,
        ).pack(side="left")

        # VTuber 剪輯專用輸出成品（新手極簡 5 選 1 ＋ 按需展開）
        row2 = ttk.Frame(cfg_frame)
        row2.pack(fill="x", padx=6, pady=(2, 2))
        self.output_mode_lbl = ttk.Label(row2, text=t("vsep.out_mode_label"))
        self.output_mode_lbl._vtp_i18n_key = "vsep.out_mode_label"
        self.output_mode_lbl.pack(side="left")
        self.output_mode_combo = ttk.Combobox(
            row2,
            textvariable=self.output_mode_var,
            values=[t(i18n_k) for _m, i18n_k in OUTPUT_MODE_SPECS],
            state="readonly",
            width=44,
        )
        self.output_mode_combo.pack(side="left", padx=(4, 8))
        self.output_mode_combo.bind("<<ComboboxSelected>>", lambda _e: self._on_output_mode_selected())

        # 按需展開容器 1：僅「背景變小聲」模式展開 dB 微調＋白話提示
        self.remix_db_row = ttk.Frame(cfg_frame)
        self.remix_v_lbl = ttk.Label(self.remix_db_row, text=t("vsep.remix_vocals_db"))
        self.remix_v_lbl._vtp_i18n_key = "vsep.remix_vocals_db"
        self.remix_v_lbl.pack(side="left", padx=(0, 2))
        _sb_v = ttk.Spinbox(
            self.remix_db_row, from_=-24.0, to=12.0, increment=1.0,
            textvariable=self.remix_vocals_db_var, width=5,
            command=self._schedule_app_save,
        )
        _sb_v.pack(side="left")
        _sb_v.bind("<FocusOut>", lambda _e: self._schedule_app_save(), add="+")
        _sb_v.bind("<Return>", lambda _e: self._schedule_app_save(), add="+")
        self.remix_i_lbl = ttk.Label(self.remix_db_row, text=t("vsep.remix_inst_db"))
        self.remix_i_lbl._vtp_i18n_key = "vsep.remix_inst_db"
        self.remix_i_lbl.pack(side="left", padx=(8, 2))
        _sb_i = ttk.Spinbox(
            self.remix_db_row, from_=-36.0, to=6.0, increment=1.0,
            textvariable=self.remix_inst_db_var, width=5,
            command=self._schedule_app_save,
        )
        _sb_i.pack(side="left")
        _sb_i.bind("<FocusOut>", lambda _e: self._schedule_app_save(), add="+")
        _sb_i.bind("<Return>", lambda _e: self._schedule_app_save(), add="+")
        self.remix_db_hint_lbl = ttk.Label(self.remix_db_row, text=t("vsep.remix_db_hint"), foreground="#445566")
        self.remix_db_hint_lbl._vtp_i18n_key = "vsep.remix_db_hint"
        self.remix_db_hint_lbl.pack(side="left", padx=(10, 0))

        # 按需展開容器 2：僅「進階自訂」模式展開原本 4 個獨立勾選框
        self.custom_flags_row = ttk.Frame(cfg_frame)
        ttk.Checkbutton(
            self.custom_flags_row,
            text="🎬 影片回封純人聲 MP4",
            variable=self.remux_vocals_var,
            command=self._schedule_app_save,
        ).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(
            self.custom_flags_row,
            text="🎬 影片回封純伴奏 MP4",
            variable=self.remux_inst_var,
            command=self._schedule_app_save,
        ).pack(side="left", padx=(0, 14))
        ttk.Checkbutton(
            self.custom_flags_row,
            text="🎚️ 輸出自訂混音：",
            variable=self.export_remix_var,
            command=self._schedule_app_save,
        ).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(
            self.custom_flags_row,
            text="混音也回封 MP4",
            variable=self.remix_remux_var,
            command=self._schedule_app_save,
        ).pack(side="left")

        self.audio_only_note_lbl = ttk.Label(cfg_frame, text=t("vsep.audio_only_note"), foreground="#445566")
        self.audio_only_note_lbl._vtp_i18n_key = "vsep.audio_only_note"
        self.audio_only_note_lbl.pack(fill="x", padx=8, pady=(0, 3))

        # 輸出目錄列（支援「輸出至原檔案同資料夾」）
        row3 = ttk.Frame(cfg_frame)
        row3.pack(fill="x", padx=6, pady=(2, 6))
        self.same_dir_cb = ttk.Checkbutton(
            row3,
            text=t("vsep.same_dir"),
            variable=self.same_dir_var,
            command=lambda: self._sync_same_dir_ui(save=True),
        )
        self.same_dir_cb._vtp_i18n_key = "vsep.same_dir"
        self.same_dir_cb.pack(side="left", padx=(0, 10))
        ttk.Label(row3, text="輸出資料夾：").pack(side="left")
        self.out_dir_entry = ttk.Entry(row3, textvariable=self.out_dir_var)
        self.out_dir_entry.pack(side="left", fill="x", expand=True, padx=(4, 6))
        self.out_dir_entry.bind("<FocusOut>", lambda _e: self._schedule_app_save(), add="+")
        self.out_dir_entry.bind("<Return>", lambda _e: self._schedule_app_save(), add="+")
        self.out_dir_browse_btn = ttk.Button(row3, text="瀏覽...", command=self._choose_out_dir)
        self.out_dir_browse_btn.pack(side="left", padx=(0, 4))
        ttk.Button(row3, text="📂 開啟輸出資料夾", command=self._open_out_dir).pack(side="left")

        # 多音軌控制列（僅在偵測到 2 條以上音軌時自動顯示，單音軌不干擾畫面）
        self._detected_tracks: List[Dict[str, Any]] = []
        self._detected_tracks_path: Optional[Path] = None
        self.audio_track_var = tk.StringVar(value="")
        self.extract_track_fmt_var = tk.StringVar(value="COPY（原編碼無損）")
        self.track_row = ttk.Frame(cfg_frame)
        ttk.Label(self.track_row, text="🎚️ 來源音軌選擇：").pack(side="left")
        self.audio_track_cb = ttk.Combobox(
            self.track_row,
            textvariable=self.audio_track_var,
            values=[],
            state="readonly",
            width=30,
        )
        self.audio_track_cb.pack(side="left", padx=(4, 8))
        self.audio_track_cb.bind("<<ComboboxSelected>>", self._on_audio_track_selected)
        ttk.Label(self.track_row, text="全抽格式：").pack(side="left")
        ttk.Combobox(
            self.track_row,
            textvariable=self.extract_track_fmt_var,
            values=["COPY（原編碼無損）", "FLAC", "WAV", "MP3"],
            state="readonly",
            width=18,
        ).pack(side="left", padx=(2, 8))
        self.extract_all_tracks_btn = ttk.Button(
            self.track_row,
            text="📂 一鍵無損抽出全部音軌",
            command=self._extract_all_tracks_async,
            style="Primary.TButton",
        )
        self.extract_all_tracks_btn.pack(side="left")

        # 3. 任務佇列與控制
        bottom_split = ttk.Frame(self)
        bottom_split.pack(fill="both", expand=True, padx=12, pady=(4, 6))
        bottom_split.columnconfigure(0, weight=4)
        bottom_split.columnconfigure(1, weight=3, minsize=380)
        bottom_split.rowconfigure(0, weight=1)

        q_frame = ttk.LabelFrame(bottom_split, text="3. 待分離音訊 / 影片佇列（支援拖曳多檔或資料夾，雙擊可開啟結果）")
        q_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        btn_bar_top = ttk.Frame(q_frame)
        btn_bar_top.pack(fill="x", padx=6, pady=(6, 2))
        ttk.Button(btn_bar_top, text="＋ 新增音訊 / 影片", command=self._add_files_dialog).pack(side="left", padx=(0, 4))
        ttk.Button(btn_bar_top, text="📁 加入整個資料夾", command=self._add_folder_dialog).pack(side="left", padx=(0, 4))
        ttk.Button(btn_bar_top, text="📥 帶入直播頁影片", command=self._import_from_tab1_video).pack(side="left", padx=(0, 4))
        ttk.Button(btn_bar_top, text="✂️ 帶入已切出精華", command=self._import_from_tab1_clips).pack(side="left", padx=(0, 4))
        ttk.Button(btn_bar_top, text="📝 送純人聲至 SRT 頁", command=self._send_vocals_to_srt_tab).pack(side="left", padx=(0, 4))

        btn_bar = ttk.Frame(q_frame)
        btn_bar.pack(fill="x", padx=6, pady=(2, 4))
        ttk.Button(btn_bar, text="移除選取", command=self._remove_selected).pack(side="left", padx=(0, 4))
        ttk.Button(btn_bar, text="清空佇列", command=self._clear_queue).pack(side="left")

        self.stop_btn = ttk.Button(btn_bar, text="⏹ 停止", command=self._stop_run, state="disabled", style="Danger.TButton")
        self.stop_btn.pack(side="right", padx=(4, 0))
        self.start_btn = ttk.Button(btn_bar, text="★ 開始分離佇列", command=self._start_run, style="Primary.TButton")
        self.start_btn.pack(side="right")

        tree_wrap = ttk.Frame(q_frame)
        tree_wrap.pack(fill="both", expand=True, padx=6, pady=(0, 4))
        cols = ("name", "kind", "status", "result")
        self.tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", height=7, selectmode="extended")
        enable_drag_multi_select(self.tree)
        self.tree.heading("name", text="檔案名稱")
        self.tree.heading("kind", text="類型")
        self.tree.heading("status", text="狀態")
        self.tree.heading("result", text="輸出摘要")
        self.tree.column("name", width=300, anchor="w")
        self.tree.column("kind", width=80, anchor="center")
        self.tree.column("status", width=110, anchor="center")
        self.tree.column("result", width=360, anchor="w")
        vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", self._on_tree_double_click)
        self.tree.bind("<Button-3>", self._on_tree_right_click)
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select_probe_tracks)
        bind_tree_standard_shortcuts(self.tree, on_delete=self._remove_selected)

        # 若主程式有 tkinterdnd2 拖曳支援，綁定至佇列樹狀列表
        try:
            if hasattr(self.tree, "drop_target_register"):
                self.tree.drop_target_register("DND_Files")
                self.tree.dnd_bind("<<Drop>>", self._on_drop_files)
        except Exception:
            pass

        prog_row = ttk.Frame(q_frame)
        prog_row.pack(fill="x", padx=6, pady=(0, 6))
        self.progress_bar = ttk.Progressbar(prog_row, mode="determinate", maximum=100)
        self.progress_bar.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ttk.Label(prog_row, textvariable=self.progress_text_var, width=32, anchor="e").pack(side="right")

        # 4. 執行記錄（與待分離佇列左右並排）
        log_frame = ttk.LabelFrame(bottom_split, text="4. 分離執行記錄")
        log_frame.grid(row=0, column=1, sticky="nsew")
        self.log_text = scrolledtext.ScrolledText(log_frame, height=7, width=34, wrap="word", state="disabled")
        self.log_text.pack(fill="both", expand=True, padx=6, pady=4)

    # ==========================================================
    # 設定存取介面（供主程式設定檔讀寫）
    # ==========================================================
    def export_settings(self) -> Dict[str, Any]:
        preset = PRESET_BY_LABEL.get(to_canonical_zh(self.preset_label_var.get()), MODEL_PRESETS[0])
        return {
            "vocal_sep_out_dir": self.out_dir_var.get().strip(),
            "vocal_sep_same_dir": bool(self.same_dir_var.get()),
            "vocal_sep_preset_key": preset.key,
            "vocal_sep_custom_model": self.custom_model_var.get().strip(),
            "vocal_sep_stem_mode": self.stem_mode_var.get(),
            "vocal_sep_output_format": self.output_format_var.get(),
            "vocal_sep_use_autocast": bool(self.use_autocast_var.get()),
            "vocal_sep_chain_deverb": bool(self.chain_deverb_var.get()),
            "vocal_sep_remux_vocals": bool(self.remux_vocals_var.get()),
            "vocal_sep_remux_inst": bool(self.remux_inst_var.get()),
            "vocal_sep_export_remix": bool(self.export_remix_var.get()),
            "vocal_sep_remix_vocals_db": self.remix_vocals_db_var.get().strip(),
            "vocal_sep_remix_inst_db": self.remix_inst_db_var.get().strip(),
            "vocal_sep_remix_remux": bool(self.remix_remux_var.get()),
        }

    def apply_settings(self, cfg: Dict[str, Any]) -> None:
        if not isinstance(cfg, dict):
            return
        raw_out_dir = cfg.get("vocal_sep_out_dir")
        if isinstance(raw_out_dir, str) and raw_out_dir.strip():
            self.out_dir_var.set(raw_out_dir.strip())
        pk = str(cfg.get("vocal_sep_preset_key") or "").strip()
        if pk in PRESET_BY_KEY:
            self.preset_label_var.set(tr_text(PRESET_BY_KEY[pk].label))
        if "vocal_sep_custom_model" in cfg:
            raw_custom = cfg.get("vocal_sep_custom_model")
            self.custom_model_var.set(str(raw_custom).strip() if raw_custom is not None else "")
        if cfg.get("vocal_sep_stem_mode") in ("both", "vocals", "instrumental"):
            self.stem_mode_var.set(str(cfg["vocal_sep_stem_mode"]))
        if cfg.get("vocal_sep_output_format") in ("WAV", "FLAC", "MP3"):
            self.output_format_var.set(str(cfg["vocal_sep_output_format"]))
        for k, var in (
            ("vocal_sep_same_dir", self.same_dir_var),
            ("vocal_sep_use_autocast", self.use_autocast_var),
            ("vocal_sep_chain_deverb", self.chain_deverb_var),
            ("vocal_sep_remux_vocals", self.remux_vocals_var),
            ("vocal_sep_remux_inst", self.remux_inst_var),
            ("vocal_sep_export_remix", self.export_remix_var),
            ("vocal_sep_remix_remux", self.remix_remux_var),
        ):
            if k in cfg:
                raw_b = cfg[k]
                if isinstance(raw_b, bool):
                    var.set(raw_b)
                elif isinstance(raw_b, (int, float)):
                    var.set(bool(raw_b))
                elif isinstance(raw_b, str):
                    var.set(raw_b.strip().lower() in ("1", "true", "yes", "on"))
        for db_key, db_var, default_db in (
            ("vocal_sep_remix_vocals_db", self.remix_vocals_db_var, 0.0),
            ("vocal_sep_remix_inst_db", self.remix_inst_db_var, -12.0),
        ):
            if db_key in cfg and cfg.get(db_key) is not None:
                try:
                    val = float(str(cfg[db_key]).strip())
                    if not math.isfinite(val):
                        val = default_db
                except (TypeError, ValueError):
                    val = default_db
                val = max(-36.0, min(18.0, val))
                db_var.set(f"{val:.1f}")
        self._output_mode_key = resolve_output_mode_from_flags(
            self.remux_vocals_var.get(),
            self.remux_inst_var.get(),
            self.export_remix_var.get(),
            self.remix_remux_var.get(),
        )
        self._sync_output_mode_ui(apply_flags=False)
        self._sync_same_dir_ui()
        self._on_preset_changed()

    # ==========================================================
    # 記錄與輔助
    # ==========================================================
    def log(self, msg: str) -> None:
        from i18n import tr_log

        def _append() -> None:
            try:
                if not self.winfo_exists() or not self.log_text.winfo_exists():
                    return
                buf = getattr(self, "_log_raw_lines", None)
                if buf is None:
                    buf = []
                    self._log_raw_lines = buf
                buf.append(str(msg))
                if len(buf) > 500:
                    del buf[:-500]
                self.log_text.configure(state="normal")
                self.log_text.insert("end", tr_log(msg) + "\n")
                self.log_text.see("end")
                self.log_text.configure(state="disabled")
            except tk.TclError:
                pass

        try:
            self.after(0, _append)
        except Exception:
            pass

    def _schedule_app_save(self) -> None:
        if hasattr(self.app, "_schedule_save_config"):
            self.app._schedule_save_config()
        elif hasattr(self.app, "_save_config"):
            self.app._save_config()

    def _on_preset_changed(self, *, save: bool = False) -> None:
        preset = PRESET_BY_LABEL.get(to_canonical_zh(self.preset_label_var.get()), MODEL_PRESETS[0])
        hint_key = f"vsep.preset_hint_{preset.key}"
        hint_txt = t(hint_key)
        if hint_txt == hint_key:
            hint_txt = tr_text(f"架構：{preset.arch} ｜ {preset.stems_desc} ｜ 說明：{preset.usage_hint}")
        self.preset_hint_var.set(hint_txt)
        if save:
            self._schedule_app_save()

    def _on_output_mode_selected(self) -> None:
        cur_label = self.output_mode_var.get().strip()
        matched_key = OUTPUT_MODE_AUDIO_ONLY
        for mode_k, i18n_k in OUTPUT_MODE_SPECS:
            if cur_label == t(i18n_k):
                matched_key = mode_k
                break
        self.set_output_mode(matched_key)
        self._schedule_app_save()

    def set_output_mode(self, mode_key: str) -> None:
        """切換輸出成品模式並同步底層 4 個布林旗標與按需展開列（保留 dB 數值）。"""
        valid_keys = {m for m, _ in OUTPUT_MODE_SPECS}
        self._output_mode_key = mode_key if mode_key in valid_keys else OUTPUT_MODE_AUDIO_ONLY
        self._sync_output_mode_ui(apply_flags=True)

    def _sync_output_mode_ui(self, apply_flags: bool = True) -> None:
        mode = self._output_mode_key
        if apply_flags:
            if mode == OUTPUT_MODE_AUDIO_ONLY:
                self.remux_vocals_var.set(False)
                self.remux_inst_var.set(False)
                self.export_remix_var.set(False)
                self.remix_remux_var.set(False)
            elif mode == OUTPUT_MODE_REMUX_VOCALS:
                self.remux_vocals_var.set(True)
                self.remux_inst_var.set(False)
                self.export_remix_var.set(False)
                self.remix_remux_var.set(False)
            elif mode == OUTPUT_MODE_REMIX_LOWER_BGM:
                self.remux_vocals_var.set(False)
                self.remux_inst_var.set(False)
                self.export_remix_var.set(True)
                self.remix_remux_var.set(True)
            elif mode == OUTPUT_MODE_REMUX_INST:
                self.remux_vocals_var.set(False)
                self.remux_inst_var.set(True)
                self.export_remix_var.set(False)
                self.remix_remux_var.set(False)
        for m_k, i18n_k in OUTPUT_MODE_SPECS:
            if m_k == mode:
                self.output_mode_var.set(t(i18n_k))
                break
        try:
            self.custom_flags_row.pack_forget()
            self.remix_db_row.pack_forget()
            if mode == OUTPUT_MODE_REMIX_LOWER_BGM:
                self.remix_db_row.pack(fill="x", padx=8, pady=(2, 2), before=self.audio_only_note_lbl)
            elif mode == OUTPUT_MODE_CUSTOM:
                self.custom_flags_row.pack(fill="x", padx=8, pady=(2, 2), before=self.audio_only_note_lbl)
                self.remix_db_row.pack(fill="x", padx=8, pady=(0, 2), before=self.audio_only_note_lbl)
        except tk.TclError:
            pass

    def _sync_same_dir_ui(self, *, save: bool = False) -> None:
        state = "disabled" if bool(self.same_dir_var.get()) else "normal"
        try:
            self.out_dir_entry.configure(state=state)
            self.out_dir_browse_btn.configure(state=state)
        except tk.TclError:
            pass
        if save:
            self._schedule_app_save()

    def _render_env_status_from_cache(self) -> None:
        cached = getattr(self, "_last_env_probe", None)
        if not cached:
            return
        info, has_gpu, gpu_str = cached
        cached_cnt = len(info.get("cached_models") or [])
        if info.get("installed"):
            if info.get("cuda_available"):
                txt = t(
                    "vsep.env_ready_cuda",
                    gpu=info.get("gpu_name") or "NVIDIA",
                    torch=info.get("torch_version") or "",
                    count=cached_cnt,
                )
            else:
                txt = t(
                    "vsep.env_ready_cpu",
                    torch=info.get("torch_version") or "",
                    count=cached_cnt,
                )
            btn_txt = t("vsep.btn_reinstall")
        else:
            if has_gpu:
                txt = t("vsep.env_missing_gpu", gpu=gpu_str)
            else:
                txt = t("vsep.env_missing_cpu")
            btn_txt = t("vsep.btn_install")
        self.env_status_var.set(txt)
        if not self._installing and hasattr(self, "install_btn") and self.install_btn.winfo_exists():
            self.install_btn.configure(text=btn_txt, state="normal")

    def refresh_i18n(self) -> None:
        """語系切換時刷新下拉選單項目、環境狀態、即時白話說明與既有操作日誌。"""
        from i18n import tr_log

        try:
            self.output_mode_combo.configure(values=[t(i18n_k) for _m, i18n_k in OUTPUT_MODE_SPECS])
            self._sync_output_mode_ui(apply_flags=False)
            self._on_preset_changed()
            self._render_env_status_from_cache()
            buf = getattr(self, "_log_raw_lines", None)
            if buf and hasattr(self, "log_text") and self.log_text.winfo_exists():
                rendered_text = "".join(tr_log(m) + "\n" for m in buf)
                self.log_text.configure(state="normal")
                self.log_text.delete("1.0", "end")
                self.log_text.insert("end", rendered_text)
                self.log_text.see("end")
                self.log_text.configure(state="disabled")
        except Exception:
            pass

    def _refresh_env_status_async(self) -> None:
        self.env_status_var.set(tr_log("正在偵測隔離分離引擎狀態..."))

        def _worker() -> None:
            info = probe_separator_env()
            has_gpu, gpu_str = (False, "") if info.get("installed") else detect_nvidia_gpu()

            def _apply() -> None:
                if not self.winfo_exists():
                    return
                self._last_env_probe = (info, has_gpu, gpu_str)
                self._render_env_status_from_cache()

            try:
                self.after(0, _apply)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _start_install(self) -> None:
        if self._installing or self._running:
            return
        if getattr(self.app, "local_only_privacy_var", None) and self.app.local_only_privacy_var.get():
            messagebox.showwarning(
                tr_log("僅本機模式已啟用"),
                tr_log("目前處於「🔒 僅本機模式」，已阻擋從網路下載安裝分離引擎。\n"
                "請先暫時取消勾選「🔒 僅本機模式」完成安裝後，再重新開啟即可離線使用。"),
                parent=self.winfo_toplevel(),
            )
            return

        has_gpu, gpu_str = detect_nvidia_gpu()
        mode_desc = f"NVIDIA CUDA GPU 加速版（{gpu_str}）" if has_gpu else "CPU 通用版"
        if not messagebox.askyesno(
            tr_log("安裝人聲分離引擎"),
            tr_log(f"將在專案獨立資料夾 bin/audio_separator/.venv 建立 Python 3.11 隔離環境\n"
            f"並安裝 PyTorch（{mode_desc}）與 audio-separator。\n\n"
            "• 完全不修改主程式 .venv 或系統環境\n"
            "• 首次下載約需 2～3 GB 空間與數分鐘\n\n"
            "是否現在開始安裝？"),
            parent=self.winfo_toplevel(),
        ):
            return

        self._installing = True
        self._cancel_event.clear()
        self.install_btn.configure(state="disabled", text=tr_text("⏳ 安裝中..."))
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start(12)
        self.progress_text_var.set(tr_log("正在安裝分離引擎..."))

        def _worker() -> None:
            ok = False
            err_msg = ""
            try:
                install_separator_backend(log_cb=self.log, cancel_event=self._cancel_event)
                ok = True
            except Exception as exc:
                err_msg = str(exc)
                self.log(tr_log(f"[安裝失敗] {err_msg}"))

            def _done() -> None:
                self._installing = False
                if not self.winfo_exists():
                    return
                self.progress_bar.stop()
                self.progress_bar.configure(mode="determinate", value=100 if ok else 0)
                self.start_btn.configure(state="normal")
                self.stop_btn.configure(state="disabled")
                self.progress_text_var.set(tr_log("安裝完成" if ok else "安裝中止／失敗"))
                self._refresh_env_status_async()
                if ok:
                    messagebox.showinfo(tr_log("安裝完成"), tr_log("人聲分離引擎安裝完成！現在即可開始分離音訊與影片。"), parent=self.winfo_toplevel())
                elif err_msg and "取消" not in err_msg:
                    messagebox.showerror(tr_log("安裝失敗"), err_msg, parent=self.winfo_toplevel())

            try:
                self.after(0, _done)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _open_models_dir(self) -> None:
        SEP_MODELS_DIR.mkdir(parents=True, exist_ok=True)
        _open_path_in_os(SEP_MODELS_DIR)

    def _choose_out_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.out_dir_var.get() or str(PROJECT_ROOT), title="選擇分離輸出資料夾")
        if d:
            self.out_dir_var.set(d)
            self._schedule_app_save()

    def _open_out_dir(self) -> None:
        target_dir: Optional[Path] = None
        if bool(self.same_dir_var.get()):
            if self._last_output_dir is not None and self._last_output_dir.is_dir():
                target_dir = self._last_output_dir
            else:
                sel = self.tree.selection()
                if sel:
                    try:
                        idx = int(sel[0])
                        if 0 <= idx < len(self._items):
                            target_dir = self._items[idx].path.resolve().parent
                    except Exception:
                        pass
                if target_dir is None and self._items:
                    target_dir = self._items[0].path.resolve().parent
        if target_dir is None:
            target_dir = Path(self.out_dir_var.get().strip() or (PROJECT_ROOT / "vocal_separated"))
        target_dir.mkdir(parents=True, exist_ok=True)
        _open_path_in_os(target_dir)

    # ==========================================================
    # 佇列操作（含 Ctrl+Z 復原）
    # ==========================================================
    def _push_undo(self) -> None:
        self._undo_stack.append(copy.deepcopy(self._items))
        if len(self._undo_stack) > 30:
            self._undo_stack.pop(0)

    def undo_queue(self) -> bool:
        if self._running or not self._undo_stack:
            return False
        self._items = self._undo_stack.pop()
        self._refresh_tree()
        from i18n import t as _t
        self.log(_t("log.undo_vsep", steps=len(self._undo_stack)))
        return True

    def add_paths(self, paths: List[Path], source_label: str = "") -> int:
        existing = {str(it.path.resolve()).lower() for it in self._items}
        candidates, _skipped = collect_droppable_paths(
            paths,
            allowed_exts=SUPPORTED_MEDIA_EXTS,
            expand_dirs=True,
        )
        added: List[Path] = []
        for p in candidates:
            key = str(p.resolve()).lower()
            if key not in existing:
                existing.add(key)
                added.append(p)
        if not added:
            return 0
        self._push_undo()
        for p in added:
            self._items.append(SepQueueItem(path=p))
        self._refresh_tree()
        tag = f"（{source_label}）" if source_label else ""
        self.log(tr_log(f"[佇列] 已加入 {len(added)} 個檔案{tag}。"))
        self._probe_tracks_async(added[0])
        return len(added)

    def _on_tree_select_probe_tracks(self, _event: object = None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        try:
            idx = int(sel[0])
        except ValueError:
            return
        if 0 <= idx < len(self._items):
            self._probe_tracks_async(self._items[idx].path)

    def _probe_tracks_async(self, target_path: Path) -> None:
        """背景偵測目標檔案是否包含多條音軌，若有 >= 2 條自動顯示音軌選擇列。"""
        if not target_path.is_file():
            return

        def _bg() -> None:
            tracks = probe_audio_tracks(target_path)

            def _apply() -> None:
                if not self.winfo_exists():
                    return
                self._detected_tracks = tracks
                self._detected_tracks_path = target_path
                if len(tracks) >= 2:
                    labels = [str(t["label"]) for t in tracks]
                    self.audio_track_cb.configure(values=labels)
                    saved_idx: Optional[int] = None
                    for q_it in self._items:
                        if q_it.path == target_path:
                            saved_idx = q_it.audio_track_index
                            break
                    picked_lbl = labels[0]
                    if saved_idx is not None:
                        for tr in tracks:
                            if int(tr.get("audio_idx", -1)) == int(saved_idx):
                                picked_lbl = str(tr["label"])
                                break
                    self.audio_track_var.set(picked_lbl)
                    if not self.track_row.winfo_ismapped():
                        self.track_row.pack(fill="x", padx=6, pady=(2, 6))
                    self.log(tr_log(f"[多音軌偵測] {target_path.name} 包含 {len(tracks)} 條音軌，已啟用來源音軌選擇與一鍵全抽。"))
                else:
                    self.audio_track_cb.configure(values=[])
                    self.audio_track_var.set("")
                    if self.track_row.winfo_ismapped():
                        self.track_row.pack_forget()

            try:
                self.after(0, _apply)
            except Exception:
                pass

        threading.Thread(target=_bg, daemon=True).start()

    def _on_audio_track_selected(self, _event: object = None) -> None:
        if self._detected_tracks_path is None:
            return
        sel_idx = self._get_selected_audio_track_index()
        for q_it in self._items:
            if q_it.path == self._detected_tracks_path:
                q_it.audio_track_index = sel_idx
                break

    def _get_selected_audio_track_index(self) -> Optional[int]:
        if len(self._detected_tracks) < 2:
            return None
        cur_lbl = self.audio_track_var.get().strip()
        for tr in self._detected_tracks:
            if str(tr.get("label") or "") == cur_lbl:
                return int(tr.get("audio_idx", 0))
        return 0

    def _extract_all_tracks_async(self) -> None:
        """背景透過 FFmpeg 一鍵無損抽出檔案內全部音軌（檔名附 _track01、_track02 與軌道標籤）。"""
        target = self._detected_tracks_path
        if target is None or not target.is_file():
            if self._items:
                target = self._items[0].path
            else:
                messagebox.showinfo(tr_log("提示"), tr_log("請先載入包含多音軌的影片或音訊檔案。"), parent=self.winfo_toplevel())
                return
        tracks_snap = list(self._detected_tracks)
        out_dir = resolve_item_output_dir(target, bool(self.same_dir_var.get()), self.out_dir_var.get())
        self._last_output_dir = out_dir
        raw_fmt = self.extract_track_fmt_var.get().strip().upper()
        fmt = "COPY" if raw_fmt.startswith("COPY") else raw_fmt

        self.extract_all_tracks_btn.configure(state="disabled")
        self.progress_text_var.set(tr_log(f"正在無損抽出全部 {len(tracks_snap)} 條音軌..."))

        def _bg() -> None:
            try:
                exported = extract_all_audio_tracks(
                    target,
                    out_dir,
                    output_format=fmt,
                    tracks=tracks_snap if tracks_snap else None,
                    log=self.log,
                )

                def _done() -> None:
                    if not self.winfo_exists():
                        return
                    self.extract_all_tracks_btn.configure(state="normal")
                    self.progress_text_var.set(tr_log(f"✓ 已抽出 {len(exported)} 條獨立音軌至：{out_dir.name}"))
                    self.log(tr_log(f"[無損分軌完成] 已匯出 {len(exported)} 條音軌至：{out_dir}"))

                self.after(0, _done)
            except Exception as exc:
                err_msg = str(exc)

                def _err() -> None:
                    if not self.winfo_exists():
                        return
                    self.extract_all_tracks_btn.configure(state="normal")
                    self.progress_text_var.set(tr_log("音軌抽出失敗"))
                    messagebox.showerror(tr_log("分軌失敗"), err_msg, parent=self.winfo_toplevel())

                self.after(0, _err)

        threading.Thread(target=_bg, daemon=True).start()

    def _add_files_dialog(self) -> None:
        exts = " ".join(f"*{e}" for e in sorted(SUPPORTED_MEDIA_EXTS))
        files = filedialog.askopenfilenames(
            title="選擇要分離人聲與背景的音訊或影片",
            filetypes=[("支援的音訊與影片", exts), ("所有檔案", "*.*")],
        )
        if files:
            self.add_paths([Path(f) for f in files])

    def _add_folder_dialog(self) -> None:
        d = filedialog.askdirectory(title="選擇包含音訊或影片的資料夾")
        if d:
            cnt = self.add_paths([Path(d)], source_label=Path(d).name)
            if cnt == 0:
                messagebox.showinfo(tr_log("沒有新檔案"), tr_log("該資料夾內沒有可加入的新音訊或影片檔。"), parent=self.winfo_toplevel())

    def _import_from_tab1_video(self) -> None:
        v_var = getattr(self.app, "video_var", None) or getattr(self.app, "video_path_var", None)
        v_str = v_var.get().strip() if v_var is not None else ""
        if not v_str or not Path(v_str).is_file():
            messagebox.showinfo(tr_log("尚未載入影片"), tr_log("第 1 頁「直播精華剪輯」目前尚未載入本地影片檔。"), parent=self.winfo_toplevel())
            return
        cnt = self.add_paths([Path(v_str)], source_label="直播頁影片")
        if cnt == 0:
            self.log(tr_log("[佇列] 該影片已在分離佇列中。"))

    def _import_from_tab1_clips(self) -> None:
        clips = getattr(self.app, "clips", []) or []
        paths = [
            c.source_clip_path
            for c in clips
            if getattr(c, "source_clip_path", None) and Path(c.source_clip_path).is_file()
        ]
        if not paths:
            messagebox.showinfo(
                tr_log("沒有已切出精華"),
                tr_log("第 1 頁目前沒有已切出的 .mp4 精華實體檔案。\n"
                "請先於第 1 頁完成 Step 2 切片，或直接按「＋ 新增音訊 / 影片」選檔。"),
                parent=self.winfo_toplevel(),
            )
            return
        cnt = self.add_paths(paths, source_label="已切出精華")
        if cnt == 0:
            self.log(tr_log("[佇列] 所有已切出精華皆已在分離佇列中。"))

    def _send_vocals_to_srt_tab(self) -> None:
        """將已分離出的純人聲檔案一鍵送至第 3 頁「影片轉 SRT 字幕」並自動切換過去"""
        sel = self.tree.selection()
        target_items = (
            [self._items[int(i)] for i in sel if i.isdigit() and 0 <= int(i) < len(self._items)]
            if sel
            else list(self._items)
        )
        vocals_files: List[Path] = []
        for it in target_items:
            if it.vocals_path and it.vocals_path.is_file():
                vocals_files.append(it.vocals_path)
            else:
                for p in it.outputs:
                    low = p.name.lower()
                    if p.is_file() and any(k in low for k in ("vocals", "dry", "noreverb", "人聲")) and "背景" not in low:
                        vocals_files.append(p)
                        break
        if not vocals_files:
            messagebox.showinfo(
                tr_log("尚未有純人聲成品"),
                tr_log("請先執行分離產生純人聲檔案（若有選取特定列，將僅傳送選取列的純人聲）。"),
                parent=self.winfo_toplevel(),
            )
            return
        if hasattr(self.app, "_srt_add_paths"):
            self.app._srt_add_paths(vocals_files)
        if hasattr(self.app, "notebook") and hasattr(self.app, "_srt_tab"):
            self.app.notebook.select(self.app._srt_tab)
        self.log(tr_log(f"[連動] 已將 {len(vocals_files)} 個純人聲檔送至第 3 頁「影片轉 SRT 字幕」。"))

    def handle_external_file_drop(self, paths: Sequence[Path]) -> int:
        """處理來自檔案總管拖曳的檔案或資料夾（檢查元件存活並自動過濾 .part／.ytdl／.bak.srt）。"""
        try:
            if not self.winfo_exists():
                return 0
            if hasattr(self, "tree") and not self.tree.winfo_exists():
                return 0
        except Exception:
            return 0
        try:
            cnt = self.add_paths([Path(p) for p in paths if p], source_label=t("dnd.source_label"))
            if cnt == 0:
                self.log(t("dnd.log_no_supported_files"))
            return cnt
        except Exception as exc:
            try:
                self.log(t("dnd.log_dispatch_error", error=str(exc)))
            except Exception:
                pass
            return 0

    def _on_drop_files(self, event: Any) -> None:
        raw = getattr(event, "data", "") or ""
        try:
            parts = list(self.tk.splitlist(raw))
        except Exception:
            parts = [raw]
        self.handle_external_file_drop([Path(p) for p in parts if p])

    def _remove_selected(self) -> None:
        if self._running:
            return
        sel = self.tree.selection()
        if not sel:
            return
        indices = sorted({int(i) for i in sel if i.isdigit()}, reverse=True)
        self._push_undo()
        for idx in indices:
            if 0 <= idx < len(self._items):
                self._items.pop(idx)
        self._refresh_tree()

    def _clear_queue(self) -> None:
        if self._running or not self._items:
            return
        self._push_undo()
        self._items.clear()
        self._refresh_tree()

    def _refresh_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for idx, it in enumerate(self._items):
            kind = "🎬 影片" if it.path.suffix.lower() in VIDEO_EXTS else "🎵 音訊"
            self.tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(it.path.name, kind, it.status, it.output_summary),
            )

    def _on_tree_double_click(self, _event: Any = None) -> None:
        sel = self.tree.selection()
        if not sel or not sel[0].isdigit():
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._items):
            it = self._items[idx]
            if it.outputs and it.outputs[0].is_file():
                _open_path_in_os(it.outputs[0])
            elif it.path.is_file():
                _open_path_in_os(it.path)

    def _open_selected_output_dir(self) -> None:
        sel = self.tree.selection()
        if not sel or not sel[0].isdigit():
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._items):
            it = self._items[idx]
            if it.outputs and it.outputs[0].is_file():
                _open_path_in_os(it.outputs[0].parent)
            elif it.path.is_file():
                _open_path_in_os(it.path.parent)

    def _on_tree_right_click(self, event: tk.Event) -> None:
        row = self.tree.identify_row(event.y)
        if row and row not in self.tree.selection():
            self.tree.selection_set(row)
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label=tr_text("▶ 播放產出檔案"), command=self._on_tree_double_click)
        menu.add_command(label=t("tab1.open_out_dir_icon"), command=self._open_selected_output_dir)
        menu.add_command(label=tr_text("📝 送純人聲至 SRT 頁"), command=self._send_vocals_to_srt_tab)
        menu.add_separator()
        menu.add_command(label=tr_text("移除選取"), command=self._remove_selected)
        menu.add_command(label=tr_text("清空佇列"), command=self._clear_queue)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # ==========================================================
    # 批次執行分離
    # ==========================================================
    def _parse_float(self, text: str, default: float) -> float:
        try:
            val = float(text.strip())
            return val if math.isfinite(val) else default
        except Exception:
            return default

    def _start_run(self) -> None:
        if self._running or self._installing:
            return
        if not is_separator_installed():
            messagebox.showwarning(
                tr_log("尚未安裝分離引擎"),
                tr_log("請先點擊上方「⬇️ 一鍵安裝分離引擎」完成隔離環境建置。"),
                parent=self.winfo_toplevel(),
            )
            return
        if not self._items:
            messagebox.showinfo(tr_log("佇列為空"), tr_log("請先新增至少一個音訊或影片檔案。"), parent=self.winfo_toplevel())
            return

        preset = PRESET_BY_LABEL.get(to_canonical_zh(self.preset_label_var.get()), MODEL_PRESETS[0])
        snap_same_dir = bool(self.same_dir_var.get())
        snap_out_dir_str = self.out_dir_var.get().strip()
        local_only = bool(
            getattr(self.app, "local_only_privacy_var", None) and self.app.local_only_privacy_var.get()
        )
        v_db = max(-36.0, min(18.0, self._parse_float(self.remix_vocals_db_var.get(), 0.0)))
        i_db = max(-36.0, min(18.0, self._parse_float(self.remix_inst_db_var.get(), -12.0)))
        # 於主執行緒快照所有 UI 參數，避免背景執行緒讀取 Tk 變數引發非執行緒安全錯誤
        snap_custom_model = self.custom_model_var.get().strip()
        snap_output_format = self.output_format_var.get().upper()
        snap_stem_mode = self.stem_mode_var.get()
        snap_use_autocast = bool(self.use_autocast_var.get())
        snap_chain_deverb = bool(self.chain_deverb_var.get())
        snap_remux_vocals = bool(self.remux_vocals_var.get())
        snap_remux_inst = bool(self.remux_inst_var.get())
        snap_export_remix = bool(self.export_remix_var.get())
        snap_remix_remux = bool(self.remix_remux_var.get())
        self._on_audio_track_selected()
        snap_item_tracks: Dict[str, Optional[int]] = {
            str(it.path): it.audio_track_index for it in self._items
        }

        self._running = True
        self._cancel_event.clear()
        self.start_btn.configure(state="disabled")
        self.install_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.progress_bar.configure(mode="determinate", value=0)
        self.progress_text_var.set(tr_log("準備開始..."))

        # 觸發主程式儲存設定
        try:
            if hasattr(self.app, "_save_config"):
                self.app._save_config()
        except Exception:
            pass

        work_items = list(self._items)

        def _worker() -> None:
            total = len(work_items)
            ok_cnt = 0
            fail_cnt = 0
            for idx, it in enumerate(work_items):
                if self._cancel_event.is_set():
                    break
                it.status = "處理中..."
                it.output_summary = ""
                self.after(0, self._refresh_tree)
                self.log(tr_log(f"=== [{idx + 1}/{total}] 開始分離：{it.path.name} ==="))

                def _prog(pct: int, msg: str, _i: int = idx) -> None:
                    def _upd() -> None:
                        if not self.winfo_exists():
                            return
                        if pct >= 0:
                            overall = int(((_i * 100) + pct) / max(1, total))
                            self.progress_bar.configure(value=overall)
                        self.progress_text_var.set(f"[{_i + 1}/{total}] {msg}")

                    try:
                        self.after(0, _upd)
                    except Exception:
                        pass

                eff_track_idx = snap_item_tracks.get(str(it.path))
                if eff_track_idx is not None and eff_track_idx >= 0:
                    actual_tracks = probe_audio_tracks(it.path)
                    if len(actual_tracks) <= 1:
                        if eff_track_idx > 0:
                            self.log(tr_log(f"[多音軌防呆] {it.path.name} 僅有單一音軌，已安全退回預設音軌 0。"))
                        eff_track_idx = None
                    elif eff_track_idx >= len(actual_tracks):
                        self.log(
                            tr_log(f"[多音軌防呆] {it.path.name} 實際僅有 {len(actual_tracks)} 條音軌（無索引 {eff_track_idx}），已安全退回音軌 0。")
                        )
                        eff_track_idx = 0

                item_out_dir = resolve_item_output_dir(it.path, snap_same_dir, snap_out_dir_str)
                self._last_output_dir = item_out_dir
                job = SeparationJob(
                    input_path=it.path,
                    output_dir=item_out_dir,
                    preset_key=preset.key,
                    custom_model_filename=snap_custom_model,
                    output_format=snap_output_format,
                    stem_mode=snap_stem_mode,
                    use_autocast=snap_use_autocast,
                    chain_deverb=snap_chain_deverb,
                    remux_video_vocals=snap_remux_vocals,
                    remux_video_inst=snap_remux_inst,
                    export_remix=snap_export_remix,
                    remix_vocals_db=v_db,
                    remix_inst_db=i_db,
                    remix_remux_video=snap_remix_remux,
                    audio_track_index=eff_track_idx,
                )
                try:
                    res: SeparationResult = run_separation_job(
                        job,
                        log_cb=self.log,
                        progress_cb=_prog,
                        cancel_event=self._cancel_event,
                        local_only=local_only,
                    )
                    all_out = res.output_files + res.extra_outputs
                    it.outputs = all_out
                    it.vocals_path = res.vocals_path
                    it.status = f"✅ 完成 ({res.elapsed_sec:.1f}s)"
                    it.output_summary = "、".join(p.name for p in all_out[:3])
                    if len(all_out) > 3:
                        it.output_summary += f" 等共 {len(all_out)} 檔"
                    ok_cnt += 1
                    self.log(tr_log(f"[完成] {it.path.name} → 共輸出 {len(all_out)} 個檔案（耗時 {res.elapsed_sec:.1f}s，{res.device_used}）"))
                except Exception as exc:
                    it.status = "❌ 失敗" if not self._cancel_event.is_set() else "⏹ 已取消"
                    it.output_summary = str(exc).splitlines()[0][:80]
                    fail_cnt += 1
                    self.log(tr_log(f"[錯誤] {it.path.name}：{exc}"))
                self.after(0, self._refresh_tree)

            def _finish() -> None:
                self._running = False
                if not self.winfo_exists():
                    return
                self.start_btn.configure(state="normal")
                self.install_btn.configure(state="normal")
                self.stop_btn.configure(state="disabled")
                self.progress_bar.configure(value=100 if (ok_cnt and not fail_cnt) else 0)
                self.progress_text_var.set(tr_log(f"完成 {ok_cnt} / 失敗 {fail_cnt}"))
                self._refresh_env_status_async()

            try:
                self.after(0, _finish)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _stop_run(self) -> None:
        self._cancel_event.set()
        try:
            self.stop_btn.configure(state="disabled")
            self.progress_text_var.set(tr_log("正在停止中..."))
        except tk.TclError:
            pass
        self.progress_text_var.set(tr_log("正在取消..."))
        self.log(tr_log("[提示] 已發送取消訊號，等待背景行程安全結束..."))

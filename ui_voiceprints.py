"""ui_voiceprints.py - 「🎤 主播聲紋庫（Speaker Voiceprint Library）」管理視窗

設計規範：
- 固定底列（狀態回饋＋取消＋儲存變更）＋響應式可捲動內容區，量測內層實際寬度並自動夾限於工作區內，
  確保四語於一般螢幕與 800×600 下皆 100% 零右側裁切。
- 擷取樣本流程：先挑選本機音檔／影片 → 開啟既有剪裁試聽視窗（Qt6 優先、無 PySide6 自動退回 Tk，
  採 pick_range_only=True 隱藏單支輸出）拉選 IN/OUT → 套用後背景執行緒自動擷取聲紋並更新質心。
- 頂部附四語「本機純辨識・不可逆」安心提示，長文字一律動態綁定 wraplength 自動換行。
- 嚴守全站 Dirty State：初始「✓ 儲存變更」呈 disabled，任何增刪改樣本／改名／調門檻亮起 normal，
  還原回原值恢復 disabled；未儲存關閉走共用 ask_unsaved_changes_three_way() 三鍵防呆。
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Dict, List, Optional

from i18n import t
from media_ops import get_video_duration
from models import HighlightClip
from speaker_diarization import (
    DEFAULT_VOICEPRINT_THRESHOLD,
    DEFAULT_VOICEPRINTS_PATH,
    MAX_VOICEPRINT_THRESHOLD,
    MIN_VOICEPRINT_THRESHOLD,
    add_voiceprint_sample,
    add_voiceprint_speaker,
    clamp_voiceprint_threshold,
    delete_voiceprint_speaker,
    extract_voiceprint_embedding,
    format_time_sec_short,
    identify_audio_against_voiceprints,
    is_diarization_installed,
    load_voiceprint_store,
    normalize_voiceprint_store,
    remove_voiceprint_sample,
    rename_voiceprint_speaker,
    save_voiceprint_store,
)
from trim_shortcuts import PRESET_DAVINCI, clamp_trim_range
from ui_theme import (
    THEME_PALETTES,
    ask_unsaved_changes_three_way,
    bind_tree_standard_shortcuts,
    center_window_on_parent,
    create_scrollable_frame,
    enable_drag_multi_select,
    get_screen_work_area,
    resolve_theme_name,
    style_toplevel_window,
)

_MEDIA_FILETYPES = (
    ("Media Files", "*.mp4 *.mkv *.webm *.mov *.avi *.flv *.ts *.m4v *.wav *.mp3 *.flac *.m4a *.aac *.ogg *.opus"),
    ("All Files", "*.*"),
)


class VoiceprintLibraryDialog(tk.Toplevel):
    """「🎤 主播聲紋庫」獨立管理視窗（含視覺化試聽選區間擷取、質心計算、門檻微調與試比對）。"""

    def __init__(
        self,
        app: Any,
        *,
        store_path: Optional[Path] = None,
    ) -> None:
        super().__init__(app)
        self.withdraw()
        self.app = app
        self._store_path: Path = Path(store_path) if store_path is not None else DEFAULT_VOICEPRINTS_PATH
        self._working_store: Dict[str, Any] = load_voiceprint_store(self._store_path)
        self._selected_speaker: str = ""
        self._busy: bool = False
        self._picker_open: bool = False
        self._cancel_event = threading.Event()
        self._syncing_threshold: bool = False

        self.threshold_var = tk.DoubleVar(
            value=clamp_voiceprint_threshold(self._working_store.get("threshold"), DEFAULT_VOICEPRINT_THRESHOLD)
        )
        self.threshold_str_var = tk.StringVar(value=f"{self.threshold_var.get():.2f}")
        self.status_var = tk.StringVar(value="")
        self.test_result_var = tk.StringVar(value=t("voiceprint.test_idle_hint"))

        self.title(t("voiceprint.title"))
        self.transient(app)

        self._build_ui()
        self._initial_snapshot: str = self._serialize_snapshot()
        self._refresh_speakers_tree()
        self._update_dirty_state()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Escape>", self._on_close)

        self._fit_initial_geometry()

    def _fit_initial_geometry(self) -> None:
        """依據 Canvas 內層實際需求寬高＋捲軸寬度量測視窗大小，並於工作區內安全夾限與置中。"""
        self.update_idletasks()
        try:
            wl, wt, wr, wb = get_screen_work_area(self)
            work_w = max(1, wr - wl)
            work_h = max(1, wb - wt)
        except Exception:
            work_w = max(800, int(self.winfo_screenwidth()))
            work_h = max(600, int(self.winfo_screenheight()))

        limit_w = max(1, int(work_w * 0.90))
        limit_h = max(1, int(work_h * 0.85))
        sb_w = max(18, int(self._scrollbar.winfo_reqwidth()))
        inner_req_w = int(self._content.winfo_reqwidth()) + sb_w + 28
        inner_req_h = int(self._content.winfo_reqheight()) + int(self._footer.winfo_reqheight()) + 32

        target_w = min(limit_w, max(min(680, limit_w), min(820, inner_req_w)))
        target_h = min(limit_h, max(min(460, limit_h), min(580, inner_req_h)))

        canvas_req_w = max(320, target_w - sb_w - 24)
        try:
            self._canvas.configure(width=canvas_req_w)
        except Exception:
            pass

        if hasattr(self.app, "_fit_dialog_to_content"):
            self.app._fit_dialog_to_content(
                self,
                min_w=min(target_w, limit_w),
                max_w=min(max(target_w, 720), limit_w),
                min_h=min(target_h, limit_h),
                max_h=min(max(target_h, 520), limit_h),
            )
        else:
            try:
                style_toplevel_window(self)
            except Exception:
                pass
            self.geometry(f"{target_w}x{target_h}")
            self.update_idletasks()
            center_window_on_parent(self, self.app)
            self.deiconify()

        try:
            self.resizable(True, True)
            cur_w = max(1, int(self.winfo_width()))
            cur_h = max(1, int(self.winfo_height()))
            self.minsize(min(620, cur_w, limit_w), min(420, cur_h, limit_h))
        except Exception:
            pass

    # ------------------------------------------------------------------
    # UI 建置
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        # 1. 底部固定 footer（先 pack，確保低解析度與四語下按鈕永不被裁切）
        footer = ttk.Frame(self)
        footer.pack(side="bottom", fill="x", padx=12, pady=(6, 10))
        self._footer = footer

        self.save_btn = ttk.Button(
            footer,
            text=t("voiceprint.btn_save"),
            style="Primary.TButton",
            state="disabled",
            command=self._save_and_close,
        )
        self.save_btn.pack(side="right", padx=(6, 0))

        self.cancel_btn = ttk.Button(
            footer,
            text=t("dialog.btn_cancel"),
            command=self._on_close,
        )
        self.cancel_btn.pack(side="right")

        self.status_lbl = ttk.Label(
            footer,
            textvariable=self.status_var,
            wraplength=320,
            justify="left",
        )
        self.status_lbl.pack(side="left", fill="x", expand=True, padx=(0, 8))

        def _sync_footer_wrap(event: tk.Event) -> None:
            try:
                btn_w = self.save_btn.winfo_reqwidth() + self.cancel_btn.winfo_reqwidth() + 24
                self.status_lbl.configure(wraplength=max(140, int(event.width) - btn_w))
            except Exception:
                pass

        footer.bind("<Configure>", _sync_footer_wrap, add="+")

        # 2. 中段可捲動主內容區
        scroll_outer, content, canvas, scrollbar = create_scrollable_frame(self)
        self._scroll_outer = scroll_outer
        self._content = content
        self._canvas = canvas
        self._scrollbar = scrollbar
        scroll_outer.pack(fill="both", expand=True, padx=10, pady=(8, 2))

        # 頂部一行「本機純辨識・不可逆」安心提示
        notice_bar = ttk.Frame(content)
        notice_bar.pack(fill="x", padx=2, pady=(0, 6))
        self.privacy_lbl = ttk.Label(
            notice_bar,
            text=t("voiceprint.privacy_notice"),
            style="Muted.TLabel",
            wraplength=560,
            justify="left",
            font=("Microsoft JhengHei UI", 8),
        )
        self.privacy_lbl.pack(anchor="w", fill="x")
        notice_bar.bind(
            "<Configure>",
            lambda e: self.privacy_lbl.configure(wraplength=max(200, int(e.width) - 8)),
            add="+",
        )

        # 兩欄響應式 grid
        body = ttk.Frame(content)
        body.pack(fill="both", expand=True, padx=2, pady=2)
        body.columnconfigure(0, weight=0)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        # 左欄：主播清單
        self.lf_speakers = ttk.LabelFrame(body, text=t("voiceprint.lf_speakers"))
        self.lf_speakers.grid(row=0, column=0, sticky="nsew", padx=(0, 8), pady=2)

        spk_tree_f = ttk.Frame(self.lf_speakers)
        spk_tree_f.pack(fill="both", expand=True, padx=6, pady=(6, 4))

        self.speakers_tree = ttk.Treeview(
            spk_tree_f,
            columns=("name", "count"),
            show="headings",
            height=9,
            selectmode="extended",
        )
        enable_drag_multi_select(self.speakers_tree)
        self.speakers_tree.heading("name", text=t("voiceprint.col_speaker"))
        self.speakers_tree.heading("count", text=t("voiceprint.col_samples"))
        self.speakers_tree.column("name", width=110, minwidth=70, anchor="w", stretch=True)
        self.speakers_tree.column("count", width=46, minwidth=38, anchor="center", stretch=False)
        self.speakers_tree.pack(side="left", fill="both", expand=True)
        spk_sb = ttk.Scrollbar(spk_tree_f, orient="vertical", command=self.speakers_tree.yview)
        spk_sb.pack(side="right", fill="y")
        self.speakers_tree.configure(yscrollcommand=spk_sb.set)
        self.speakers_tree.bind("<<TreeviewSelect>>", self._on_speaker_selected)
        self.speakers_tree.bind("<F2>", lambda _e: (self._on_rename_speaker(), "break")[1])
        self.speakers_tree.bind("<Double-1>", self._on_speakers_double_click)
        self.speakers_tree.bind("<Button-3>", self._on_speakers_right_click)
        bind_tree_standard_shortcuts(self.speakers_tree, on_delete=self._on_delete_speaker)

        spk_btns = ttk.Frame(self.lf_speakers)
        spk_btns.pack(fill="x", padx=6, pady=(2, 6))
        spk_btns.columnconfigure(0, weight=1)
        spk_btns.columnconfigure(1, weight=1)
        spk_btns.columnconfigure(2, weight=1)
        self.add_spk_btn = ttk.Button(
            spk_btns,
            text=t("voiceprint.btn_add_speaker"),
            command=self._on_add_speaker,
        )
        self.add_spk_btn.grid(row=0, column=0, sticky="ew", padx=(0, 3))
        self.rename_spk_btn = ttk.Button(
            spk_btns,
            text=t("voiceprint.btn_rename_speaker"),
            command=self._on_rename_speaker,
        )
        self.rename_spk_btn.grid(row=0, column=1, sticky="ew", padx=(0, 3))
        self.del_spk_btn = ttk.Button(
            spk_btns,
            text=t("voiceprint.btn_delete_speaker"),
            style="Danger.TButton",
            command=self._on_delete_speaker,
        )
        self.del_spk_btn.grid(row=0, column=2, sticky="ew")

        # 右欄：樣本清單＋試聽選區間擷取＋門檻與試比對
        right_col = ttk.Frame(body)
        right_col.grid(row=0, column=1, sticky="nsew", pady=2)
        right_col.columnconfigure(0, weight=1)
        right_col.rowconfigure(0, weight=1)

        # 右上：該主播的樣本清單與試聽擷取按鈕
        self.lf_samples = ttk.LabelFrame(right_col, text=t("voiceprint.lf_samples"))
        self.lf_samples.grid(row=0, column=0, sticky="nsew", pady=(0, 6))

        smp_tree_f = ttk.Frame(self.lf_samples)
        smp_tree_f.pack(fill="both", expand=True, padx=6, pady=(6, 4))

        self.samples_tree = ttk.Treeview(
            smp_tree_f,
            columns=("label", "range", "date"),
            show="headings",
            height=5,
            selectmode="extended",
        )
        enable_drag_multi_select(self.samples_tree)
        self.samples_tree.heading("label", text=t("voiceprint.col_source"))
        self.samples_tree.heading("range", text=t("voiceprint.col_range"))
        self.samples_tree.heading("date", text=t("voiceprint.col_date"))
        self.samples_tree.column("label", width=145, minwidth=80, anchor="w", stretch=True)
        self.samples_tree.column("range", width=78, minwidth=60, anchor="center", stretch=False)
        self.samples_tree.column("date", width=96, minwidth=74, anchor="center", stretch=False)
        self.samples_tree.pack(side="left", fill="both", expand=True)
        smp_sb = ttk.Scrollbar(smp_tree_f, orient="vertical", command=self.samples_tree.yview)
        smp_sb.pack(side="right", fill="y")
        self.samples_tree.configure(yscrollcommand=smp_sb.set)
        self.samples_tree.bind("<Button-3>", self._on_samples_right_click)
        bind_tree_standard_shortcuts(self.samples_tree, on_delete=self._on_delete_sample)

        self.extract_guide_lbl = ttk.Label(
            self.lf_samples,
            text=t("voiceprint.extract_guide_hint"),
            style="Muted.TLabel",
            wraplength=320,
            justify="left",
            font=("Microsoft JhengHei UI", 8),
        )
        self.extract_guide_lbl.pack(anchor="w", fill="x", padx=6, pady=(2, 4))

        smp_btns = ttk.Frame(self.lf_samples)
        smp_btns.pack(fill="x", padx=6, pady=(0, 6))
        self.extract_btn = ttk.Button(
            smp_btns,
            text=t("voiceprint.btn_extract_sample"),
            style="Primary.TButton",
            command=self._on_extract_sample,
        )
        self.extract_btn.pack(side="left", padx=(0, 6))
        self.del_sample_btn = ttk.Button(
            smp_btns,
            text=t("voiceprint.btn_delete_sample"),
            style="Danger.TButton",
            command=self._on_delete_sample,
        )
        self.del_sample_btn.pack(side="left")

        self.lf_samples.bind(
            "<Configure>",
            lambda e: self.extract_guide_lbl.configure(wraplength=max(180, int(e.width) - 20)),
            add="+",
        )

        # 右下：比對門檻微調與試比對
        self.lf_test = ttk.LabelFrame(right_col, text=t("voiceprint.lf_threshold_test"))
        self.lf_test.grid(row=1, column=0, sticky="ew")

        th_row = ttk.Frame(self.lf_test)
        th_row.pack(fill="x", padx=6, pady=(6, 2))
        th_row.columnconfigure(1, weight=1)
        self.threshold_lbl = ttk.Label(th_row, text=t("voiceprint.threshold_lbl"))
        self.threshold_lbl.grid(row=0, column=0, sticky="w", padx=(0, 4))
        self.threshold_scale = ttk.Scale(
            th_row,
            from_=MIN_VOICEPRINT_THRESHOLD,
            to=MAX_VOICEPRINT_THRESHOLD,
            orient="horizontal",
            variable=self.threshold_var,
            length=120,
            command=self._on_threshold_scale_changed,
        )
        self.threshold_scale.grid(row=0, column=1, sticky="ew", padx=(0, 6))
        self.threshold_spin = ttk.Spinbox(
            th_row,
            from_=MIN_VOICEPRINT_THRESHOLD,
            to=MAX_VOICEPRINT_THRESHOLD,
            increment=0.01,
            width=6,
            textvariable=self.threshold_str_var,
            command=self._on_threshold_spin_changed,
        )
        self.threshold_spin.grid(row=0, column=2, sticky="e")
        self.threshold_spin.bind("<FocusOut>", lambda _e: self._on_threshold_spin_changed(), add="+")
        self.threshold_spin.bind("<Return>", lambda _e: self._on_threshold_spin_changed(), add="+")
        self.threshold_str_var.trace_add("write", lambda *_a: self._on_threshold_str_trace())

        self.threshold_tip_lbl = ttk.Label(
            self.lf_test,
            text=t("voiceprint.threshold_tip"),
            style="Muted.TLabel",
            wraplength=320,
            justify="left",
            font=("Microsoft JhengHei UI", 8),
        )
        self.threshold_tip_lbl.pack(anchor="w", fill="x", padx=6, pady=(0, 4))

        test_action_row = ttk.Frame(self.lf_test)
        test_action_row.pack(fill="x", padx=6, pady=(0, 4))
        self.test_audio_btn = ttk.Button(
            test_action_row,
            text=t("voiceprint.btn_test_audio"),
            command=self._on_test_audio,
        )
        self.test_audio_btn.pack(side="left")

        self.prog_bar = ttk.Progressbar(self.lf_test, mode="indeterminate", maximum=100.0)
        self.test_result_lbl = ttk.Label(
            self.lf_test,
            textvariable=self.test_result_var,
            wraplength=320,
            justify="left",
        )
        self.test_result_lbl.pack(anchor="w", fill="x", padx=6, pady=(2, 6))

        def _sync_test_wrap(event: tk.Event) -> None:
            w_lim = max(180, int(event.width) - 20)
            try:
                self.threshold_tip_lbl.configure(wraplength=w_lim)
                self.test_result_lbl.configure(wraplength=w_lim)
            except Exception:
                pass

        self.lf_test.bind("<Configure>", _sync_test_wrap, add="+")

    # ------------------------------------------------------------------
    # Dirty State 與快照
    # ------------------------------------------------------------------

    def _serialize_snapshot(self) -> str:
        norm = normalize_voiceprint_store(self._working_store)
        norm["threshold"] = clamp_voiceprint_threshold(
            self._working_store.get("threshold"),
            DEFAULT_VOICEPRINT_THRESHOLD,
        )
        return json.dumps(norm, ensure_ascii=False, sort_keys=True)

    def _is_dirty(self) -> bool:
        return self._serialize_snapshot() != self._initial_snapshot

    def _update_dirty_state(self) -> None:
        if not self.winfo_exists():
            return
        dirty = self._is_dirty()
        st = "normal" if (dirty and not self._busy) else "disabled"
        self.save_btn.configure(state=st)

    def _set_status(self, text: str, *, success: bool = False) -> None:
        self.status_var.set(text)
        if not self.winfo_exists() or not hasattr(self, "status_lbl"):
            return
        try:
            if success:
                theme_name = ""
                try:
                    theme_name = str(getattr(self.app, "ui_theme_var", None).get() or "")
                except Exception:
                    theme_name = ""
                pal = THEME_PALETTES.get(resolve_theme_name(theme_name), {})
                self.status_lbl.configure(foreground=pal.get("success", "#16A34A"))
            else:
                self.status_lbl.configure(foreground="")
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 四語刷新
    # ------------------------------------------------------------------

    def refresh_i18n(self) -> None:
        if not self.winfo_exists():
            return
        try:
            self.title(t("voiceprint.title"))
            self.privacy_lbl.configure(text=t("voiceprint.privacy_notice"))
            self.save_btn.configure(text=t("voiceprint.btn_save"))
            self.cancel_btn.configure(text=t("dialog.btn_cancel"))
            self.lf_speakers.configure(text=t("voiceprint.lf_speakers"))
            self.speakers_tree.heading("name", text=t("voiceprint.col_speaker"))
            self.speakers_tree.heading("count", text=t("voiceprint.col_samples"))
            self.add_spk_btn.configure(text=t("voiceprint.btn_add_speaker"))
            self.rename_spk_btn.configure(text=t("voiceprint.btn_rename_speaker"))
            self.del_spk_btn.configure(text=t("voiceprint.btn_delete_speaker"))
            self.lf_samples.configure(text=t("voiceprint.lf_samples"))
            self.samples_tree.heading("label", text=t("voiceprint.col_source"))
            self.samples_tree.heading("range", text=t("voiceprint.col_range"))
            self.samples_tree.heading("date", text=t("voiceprint.col_date"))
            self.extract_guide_lbl.configure(text=t("voiceprint.extract_guide_hint"))
            self.extract_btn.configure(text=t("voiceprint.btn_extract_sample"))
            self.del_sample_btn.configure(text=t("voiceprint.btn_delete_sample"))
            self.lf_test.configure(text=t("voiceprint.lf_threshold_test"))
            self.threshold_lbl.configure(text=t("voiceprint.threshold_lbl"))
            self.threshold_tip_lbl.configure(text=t("voiceprint.threshold_tip"))
            self.test_audio_btn.configure(text=t("voiceprint.btn_test_audio"))
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 清單與門檻同步
    # ------------------------------------------------------------------

    def _find_speaker_entry(self, name: str) -> Optional[Dict[str, Any]]:
        for spk in self._working_store.get("speakers") or []:
            if str(spk.get("name", "")).strip() == name:
                return spk
        return None

    def _refresh_speakers_tree(self, select_name: Optional[str] = None) -> None:
        target_sel = select_name if select_name is not None else self._selected_speaker
        for iid in self.speakers_tree.get_children():
            self.speakers_tree.delete(iid)
        speakers = self._working_store.get("speakers") or []
        chosen_iid = ""
        for spk in speakers:
            nm = str(spk.get("name", "")).strip()
            cnt = len(spk.get("samples") or [])
            iid = self.speakers_tree.insert("", "end", values=(nm, str(cnt)))
            if nm == target_sel:
                chosen_iid = iid
        if not chosen_iid and speakers:
            children = self.speakers_tree.get_children()
            if children:
                chosen_iid = children[0]
        if chosen_iid:
            self.speakers_tree.selection_set(chosen_iid)
            self.speakers_tree.see(chosen_iid)
            vals = self.speakers_tree.item(chosen_iid, "values")
            self._selected_speaker = str(vals[0]) if vals else ""
        else:
            self._selected_speaker = ""
        self._refresh_samples_tree()

    def _refresh_samples_tree(self) -> None:
        for iid in self.samples_tree.get_children():
            self.samples_tree.delete(iid)
        entry = self._find_speaker_entry(self._selected_speaker)
        if not entry:
            return
        for smp in entry.get("samples") or []:
            sid = str(smp.get("id", ""))
            lbl = str(smp.get("label", "") or "-")
            s_sec = smp.get("start_sec")
            e_sec = smp.get("end_sec")
            if s_sec is not None or e_sec is not None:
                rng = f"{format_time_sec_short(s_sec or 0.0)}-{format_time_sec_short(e_sec) if e_sec is not None else 'end'}"
            else:
                rng = t("voiceprint.range_auto")
            dt = str(smp.get("created_at", "") or "-")
            self.samples_tree.insert("", "end", iid=sid or None, values=(lbl, rng, dt))

    def _get_selected_speaker_names(self) -> List[str]:
        names: List[str] = []
        seen = set()
        for iid in self.speakers_tree.selection():
            vals = self.speakers_tree.item(iid, "values")
            nm = str(vals[0]).strip() if vals else ""
            if nm and nm not in seen:
                seen.add(nm)
                names.append(nm)
        return names

    def _on_speaker_selected(self, _event: object = None) -> None:
        sel = self.speakers_tree.selection()
        if not sel:
            self._selected_speaker = ""
        else:
            focused = self.speakers_tree.focus()
            pick_iid = focused if (focused and focused in sel) else sel[0]
            vals = self.speakers_tree.item(pick_iid, "values")
            self._selected_speaker = str(vals[0]) if vals else ""
        self._refresh_samples_tree()

    def _on_speakers_double_click(self, event: tk.Event) -> None:
        if self._busy:
            return
        try:
            region = self.speakers_tree.identify_region(event.x, event.y)
            row = self.speakers_tree.identify_row(event.y)
        except Exception:
            return
        if region not in ("cell", "tree") or not row:
            return
        self.speakers_tree.selection_set(row)
        self.speakers_tree.focus(row)
        self._on_speaker_selected()
        self._on_rename_speaker()

    def _on_speakers_right_click(self, event: tk.Event) -> None:
        if self._busy:
            return
        row = self.speakers_tree.identify_row(event.y)
        if row:
            if row not in self.speakers_tree.selection():
                self.speakers_tree.selection_set(row)
            self.speakers_tree.focus(row)
            self._on_speaker_selected()
        names = self._get_selected_speaker_names()
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(
            label=t("voiceprint.menu_rename"),
            command=self._on_rename_speaker,
            state="normal" if len(names) == 1 else "disabled",
        )
        menu.add_command(
            label=t("voiceprint.menu_extract"),
            command=self._on_extract_sample,
            state="normal" if len(names) == 1 else "disabled",
        )
        menu.add_separator()
        menu.add_command(
            label=t("voiceprint.menu_delete_speakers", count=len(names)),
            command=self._on_delete_speaker,
            state="normal" if names else "disabled",
        )
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    def _on_samples_right_click(self, event: tk.Event) -> None:
        if self._busy:
            return
        row = self.samples_tree.identify_row(event.y)
        if row and row not in self.samples_tree.selection():
            self.samples_tree.selection_set(row)
            self.samples_tree.focus(row)
        sel = self.samples_tree.selection()
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(
            label=t("voiceprint.menu_extract"),
            command=self._on_extract_sample,
            state="normal" if self._selected_speaker else "disabled",
        )
        menu.add_separator()
        menu.add_command(
            label=t("voiceprint.menu_delete_samples", count=len(sel)),
            command=self._on_delete_sample,
            state="normal" if (self._selected_speaker and sel) else "disabled",
        )
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                menu.grab_release()
            except Exception:
                pass

    def _on_threshold_scale_changed(self, raw_val: str) -> None:
        if self._syncing_threshold:
            return
        self._syncing_threshold = True
        try:
            val = clamp_voiceprint_threshold(raw_val)
            self._working_store["threshold"] = val
            self.threshold_str_var.set(f"{val:.2f}")
        finally:
            self._syncing_threshold = False
        self._update_dirty_state()

    def _on_threshold_str_trace(self) -> None:
        if self._syncing_threshold:
            return
        raw = self.threshold_str_var.get().strip()
        try:
            val = float(raw)
        except ValueError:
            return
        if MIN_VOICEPRINT_THRESHOLD <= val <= MAX_VOICEPRINT_THRESHOLD:
            self._syncing_threshold = True
            try:
                clamped = clamp_voiceprint_threshold(val)
                self._working_store["threshold"] = clamped
                self.threshold_var.set(clamped)
            finally:
                self._syncing_threshold = False
            self._update_dirty_state()

    def _on_threshold_spin_changed(self) -> None:
        if self._syncing_threshold:
            return
        self._syncing_threshold = True
        try:
            val = clamp_voiceprint_threshold(
                self.threshold_str_var.get(),
                default=clamp_voiceprint_threshold(self._working_store.get("threshold")),
            )
            self._working_store["threshold"] = val
            self.threshold_var.set(val)
            self.threshold_str_var.set(f"{val:.2f}")
        finally:
            self._syncing_threshold = False
        self._update_dirty_state()

    # ------------------------------------------------------------------
    # 主播 CRUD
    # ------------------------------------------------------------------

    def _prompt_name_dialog(self, title: str, prompt: str, initial: str = "") -> Optional[str]:
        res: List[Optional[str]] = [None]
        dlg = tk.Toplevel(self)
        dlg.title(title)
        dlg.transient(self)
        dlg.grab_set()
        dlg.resizable(False, False)

        box = ttk.Frame(dlg, padding=12)
        box.pack(fill="both", expand=True)
        btn_bar = ttk.Frame(box)
        btn_bar.pack(side="bottom", fill="x", pady=(10, 0))

        ttk.Label(box, text=prompt, wraplength=340, justify="left").pack(anchor="w", pady=(0, 6))
        val_var = tk.StringVar(value=initial)
        ent = ttk.Entry(box, textvariable=val_var, width=32)
        ent.pack(fill="x")

        def _ok(_e: object = None) -> None:
            txt = val_var.get().strip()
            if not txt:
                return
            res[0] = txt
            if dlg.winfo_exists():
                dlg.destroy()

        def _cancel(_e: object = None) -> None:
            res[0] = None
            if dlg.winfo_exists():
                dlg.destroy()

        ttk.Button(btn_bar, text=t("voiceprint.btn_ok"), style="Primary.TButton", command=_ok).pack(side="right", padx=(6, 0))
        ttk.Button(btn_bar, text=t("dialog.btn_cancel"), command=_cancel).pack(side="right")
        dlg.bind("<Return>", _ok)
        dlg.bind("<Escape>", _cancel)
        dlg.protocol("WM_DELETE_WINDOW", _cancel)
        if hasattr(self.app, "_fit_dialog_to_content"):
            self.app._fit_dialog_to_content(dlg, min_w=340, max_w=440, min_h=140, max_h=220)
        else:
            center_window_on_parent(dlg, self)
        ent.focus_set()
        ent.select_range(0, "end")
        self.wait_window(dlg)
        return res[0]

    def _on_add_speaker(self) -> None:
        if self._busy:
            return
        name = self._prompt_name_dialog(
            t("voiceprint.add_speaker_title"),
            t("voiceprint.add_speaker_prompt"),
        )
        if not name:
            return
        try:
            add_voiceprint_speaker(self._working_store, name)
        except ValueError as exc:
            messagebox.showwarning(t("voiceprint.title"), str(exc), parent=self)
            return
        self._refresh_speakers_tree(select_name=name)
        self._update_dirty_state()
        self._set_status(t("voiceprint.status_speaker_added", name=name), success=True)

    def _on_rename_speaker(self) -> None:
        if self._busy or not self._selected_speaker:
            return
        old_name = self._selected_speaker
        new_name = self._prompt_name_dialog(
            t("voiceprint.rename_speaker_title"),
            t("voiceprint.rename_speaker_prompt", name=old_name),
            initial=old_name,
        )
        if not new_name or new_name == old_name:
            return
        try:
            rename_voiceprint_speaker(self._working_store, old_name, new_name)
        except ValueError as exc:
            messagebox.showwarning(t("voiceprint.title"), str(exc), parent=self)
            return
        self._refresh_speakers_tree(select_name=new_name)
        self._update_dirty_state()
        self._set_status(t("voiceprint.status_speaker_renamed", old=old_name, new=new_name), success=True)

    def _on_delete_speaker(self) -> None:
        if self._busy:
            return
        names = self._get_selected_speaker_names()
        if not names and self._selected_speaker:
            names = [self._selected_speaker]
        if not names:
            return
        if len(names) == 1:
            confirm_msg = t("voiceprint.delete_speaker_confirm", name=names[0])
        else:
            preview = "、".join(names[:6]) + ("…" if len(names) > 6 else "")
            confirm_msg = t("voiceprint.delete_speakers_batch_confirm", count=len(names), names=preview)
        if not messagebox.askyesno(
            t("voiceprint.delete_speaker_title"),
            confirm_msg,
            parent=self,
        ):
            return
        deleted = 0
        for nm in names:
            if delete_voiceprint_speaker(self._working_store, nm):
                deleted += 1
        if deleted > 0:
            self._selected_speaker = ""
            self._refresh_speakers_tree()
            self._update_dirty_state()
            if deleted == 1:
                self._set_status(t("voiceprint.status_speaker_deleted", name=names[0]), success=False)
            else:
                self._set_status(t("voiceprint.status_speakers_batch_deleted", count=deleted), success=False)

    # ------------------------------------------------------------------
    # 視覺化試聽選區間擷取、刪除與試比對
    # ------------------------------------------------------------------

    def _set_busy(self, busy: bool, status_msg: str = "") -> None:
        self._busy = bool(busy)
        st = "disabled" if busy else "normal"
        for btn in (
            self.add_spk_btn,
            self.rename_spk_btn,
            self.del_spk_btn,
            self.extract_btn,
            self.del_sample_btn,
            self.test_audio_btn,
        ):
            try:
                btn.configure(state=st)
            except Exception:
                pass
        if busy:
            if not self.prog_bar.winfo_manager():
                self.prog_bar.pack(before=self.test_result_lbl, fill="x", padx=6, pady=(2, 4))
            self.prog_bar.start(12)
            if status_msg:
                self._set_status(status_msg, success=False)
        else:
            self.prog_bar.stop()
            if self.prog_bar.winfo_manager():
                self.prog_bar.pack_forget()
        self._update_dirty_state()

    def _ensure_engine_ready_or_guide(self) -> bool:
        if is_diarization_installed():
            return True
        local_only_now = bool(
            getattr(self.app, "local_only_privacy_var", None) and self.app.local_only_privacy_var.get()
        ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")
        if local_only_now:
            messagebox.showwarning(
                t("env_check.diar_install_fail_title"),
                t("env_check.diar_install_local_only"),
                parent=self,
            )
            return False
        if messagebox.askyesno(
            t("diar.install_prompt_title"),
            t("voiceprint.need_engine_prompt"),
            parent=self,
        ):
            if hasattr(self.app, "open_env_check_dialog"):
                self.app.open_env_check_dialog()
        return False

    def _open_tk_range_picker(
        self,
        media_path: Path,
        *,
        speaker_name: str,
        duration: float,
        init_start: float,
        init_end: float,
        on_range_picked: Callable[[float, float], None],
        on_cancelled: Callable[[], None],
    ) -> None:
        from ui_trim_tk import ClipTrimDialog

        dummy_clip = HighlightClip(
            is_highlight=True,
            start_time=init_start,
            end_time=init_end,
            title=media_path.name,
            reason="",
            peak_sec=int(init_start),
        )

        def _on_apply(trimmed_clip: HighlightClip) -> None:
            on_range_picked(float(trimmed_clip.start_time), float(trimmed_clip.end_time))

        ClipTrimDialog(
            self.app,
            0,
            initial_playhead_sec=init_start,
            clip_override=dummy_clip,
            on_apply=_on_apply,
            video_path=media_path,
            pick_range_only=True,
            window_title=t("voiceprint.trim_window_title", name=speaker_name),
            range_tip=t("voiceprint.trim_guide_tip"),
            apply_btn_text=t("voiceprint.trim_apply_btn"),
            on_cancel=on_cancelled,
        )

    def _launch_qt_range_picker(
        self,
        media_path: Path,
        *,
        speaker_name: str,
        duration: float,
        init_start: float,
        init_end: float,
        on_range_picked: Callable[[float, float], None],
        on_cancelled: Callable[[], None],
    ) -> bool:
        trim_qt_script = Path(__file__).resolve().parent / "trim_qt.py"
        if not trim_qt_script.is_file() or importlib.util.find_spec("PySide6") is None:
            return False

        start_s, end_s, playhead_s, _ = clamp_trim_range(init_start, init_end, init_start, duration)
        tmp_dir = Path(tempfile.mkdtemp(prefix="vtp_vp_trim_"))
        job_path = tmp_dir / "job.json"
        res_path = tmp_dir / "result.json"
        ready_path = tmp_dir / "ready"
        err_log_path = tmp_dir / "qt_stderr.log"

        job_data: Dict[str, Any] = {
            "clip_idx": 0,
            "pending_preview": True,
            "pick_range_only": True,
            "window_title": t("voiceprint.trim_window_title", name=speaker_name),
            "video_path": str(media_path),
            "video_dur": float(duration),
            "start_sec": start_s,
            "end_sec": end_s,
            "playhead_sec": playhead_s,
            "title": media_path.name,
            "summary": t("voiceprint.trim_guide_tip"),
            "shortcut_preset": getattr(self.app, "trim_shortcut_preset", PRESET_DAVINCI),
            "custom_shortcuts": dict(getattr(self.app, "trim_custom_shortcuts", {}) or {}),
            "ui_labels": {
                "custom_shortcuts_btn": t("trim.custom_shortcuts_btn"),
                "shortcut_dialog_title": t("trim.shortcut_dialog_title"),
                "shortcut_load_preset": t("trim.shortcut_load_preset"),
                "shortcut_guide": t("trim.shortcut_guide"),
                "shortcut_set_btn": t("trim.shortcut_set_btn"),
                "shortcut_press_key": t("trim.shortcut_press_key"),
                "shortcut_waiting": t("trim.shortcut_waiting"),
                "shortcut_cancelled": t("trim.shortcut_cancelled"),
                "shortcut_loaded_preset": t("trim.shortcut_loaded_preset"),
                "shortcut_assigned": t("trim.shortcut_assigned"),
                "shortcut_assigned_conflict": t("trim.shortcut_assigned_conflict"),
                "shortcut_reset_btn": t("trim.shortcut_reset_btn"),
                "shortcut_save_btn": t("trim.shortcut_save_btn"),
                "shortcut_cancel_btn": t("trim.shortcut_cancel_btn"),
                "shortcut_unsaved_title": t("dialog.unsaved_title"),
                "shortcut_unsaved_msg": t("dialog.unsaved_three_way_save_discard_msg"),
                "shortcut_unsaved_save_btn": t("dialog.btn_save"),
                "shortcut_unsaved_discard_btn": t("dialog.btn_discard"),
                "shortcut_unsaved_cancel_btn": t("dialog.btn_cancel"),
                "invalid_range_hint": t("trim.invalid_range_hint"),
                "apply_range_btn": t("voiceprint.trim_apply_btn"),
                "cancel_btn": t("dialog.btn_cancel"),
            },
            "accurate_cut": False,
            "ready_file": str(ready_path),
        }

        had_grab = False
        try:
            if self.grab_current() is self:
                self.grab_release()
                had_grab = True
        except Exception:
            had_grab = False

        child_env = dict(os.environ)
        child_env["PYTHONUTF8"] = "1"
        child_env["PYTHONIOENCODING"] = "utf-8"
        child_env.setdefault("QT_LOGGING_RULES", "qt.multimedia.ffmpeg*=false;qt.multimedia.playbackengine*=false")

        err_fh = None
        try:
            job_path.write_text(json.dumps(job_data, ensure_ascii=False, indent=2), encoding="utf-8")
            qt_py = Path(sys.executable)
            if os.name == "nt" and qt_py.name.lower() == "python.exe":
                qt_pyw = qt_py.with_name("pythonw.exe")
                if qt_pyw.is_file():
                    qt_py = qt_pyw
            qt_cf = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
            err_fh = open(err_log_path, "w", encoding="utf-8", errors="replace")
            proc = subprocess.Popen(
                [str(qt_py), str(trim_qt_script), str(job_path), str(res_path)],
                cwd=str(Path(__file__).resolve().parent),
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_fh,
                creationflags=qt_cf,
            )
        except Exception:
            if had_grab:
                try:
                    self.grab_set()
                except Exception:
                    pass
            shutil.rmtree(str(tmp_dir), ignore_errors=True)
            return False
        finally:
            if err_fh is not None:
                try:
                    err_fh.close()
                except Exception:
                    pass

        self._picker_open = True

        def _wait_qt() -> None:
            try:
                rc = proc.wait()
                qt_was_ready = ready_path.is_file()
                payload: Optional[Dict[str, Any]] = None
                if res_path.is_file():
                    try:
                        payload = json.loads(res_path.read_text(encoding="utf-8"))
                    except Exception:
                        payload = None
                err_tail = ""
                if rc != 0 and err_log_path.is_file():
                    try:
                        raw_err = err_log_path.read_text(encoding="utf-8", errors="replace").strip()
                        if raw_err:
                            err_tail = " | ".join(ln.strip() for ln in raw_err.splitlines()[-4:] if ln.strip())[:240]
                    except Exception:
                        err_tail = ""

                def _finish_on_ui() -> None:
                    self._picker_open = False
                    if not self.winfo_exists():
                        return
                    if had_grab:
                        try:
                            self.grab_set()
                        except Exception:
                            pass
                    if isinstance(payload, dict) and payload.get("action") == "apply":
                        s_v = float(payload.get("start_sec", start_s))
                        e_v = float(payload.get("end_sec", end_s))
                        on_range_picked(s_v, e_v)
                    elif rc != 0 and payload is None:
                        if hasattr(self.app, "log"):
                            try:
                                detail = f" ({err_tail})" if err_tail else ""
                                self.app.log(t("diar.log_tag_msg", msg=f"Qt6 trim exited rc={rc}{detail}"))
                            except Exception:
                                pass
                        if not qt_was_ready:
                            # 僅於 Qt6 視窗真正啟動前即失敗時自動安全降級至 Tk 剪裁器
                            self._open_tk_range_picker(
                                media_path,
                                speaker_name=speaker_name,
                                duration=duration,
                                init_start=init_start,
                                init_end=init_end,
                                on_range_picked=on_range_picked,
                                on_cancelled=on_cancelled,
                            )
                        else:
                            on_cancelled()
                    else:
                        on_cancelled()

                try:
                    self.after(0, _finish_on_ui)
                except (tk.TclError, RuntimeError):
                    self._picker_open = False
            finally:
                shutil.rmtree(str(tmp_dir), ignore_errors=True)

        threading.Thread(target=_wait_qt, daemon=True, name="vtp-vp-qt-trim").start()
        return True

    def _open_range_picker(
        self,
        media_path: Path,
        *,
        speaker_name: str,
        duration: float,
        init_start: float,
        init_end: float,
        on_range_picked: Callable[[float, float], None],
        on_cancelled: Callable[[], None],
    ) -> None:
        """優先以 Qt6 剪裁視窗試聽選取區間；無 PySide6 或啟動失敗時自動退回 Tk 剪裁視窗。"""
        if self._launch_qt_range_picker(
            media_path,
            speaker_name=speaker_name,
            duration=duration,
            init_start=init_start,
            init_end=init_end,
            on_range_picked=on_range_picked,
            on_cancelled=on_cancelled,
        ):
            return
        self._open_tk_range_picker(
            media_path,
            speaker_name=speaker_name,
            duration=duration,
            init_start=init_start,
            init_end=init_end,
            on_range_picked=on_range_picked,
            on_cancelled=on_cancelled,
        )

    def _start_voiceprint_extraction(
        self,
        media_p: Path,
        target_speaker: str,
        start_sec: float,
        end_sec: float,
    ) -> None:
        if float(end_sec) <= float(start_sec):
            messagebox.showwarning(t("voiceprint.title"), t("voiceprint.err_invalid_range"), parent=self)
            return
        self._cancel_event.clear()
        self._set_busy(True, t("voiceprint.status_extracting", name=target_speaker))

        def _worker() -> None:
            try:
                emb = extract_voiceprint_embedding(
                    media_p,
                    start_sec=start_sec,
                    end_sec=end_sec,
                    cancel_event=self._cancel_event,
                )
                err = ""
            except Exception as exc:
                emb = []
                err = str(exc)[:220]

            def _done() -> None:
                if not self.winfo_exists():
                    return
                self._set_busy(False)
                if err or not emb:
                    self._set_status(t("voiceprint.status_extract_failed", error=err or "empty"), success=False)
                    messagebox.showwarning(
                        t("voiceprint.title"),
                        t("voiceprint.status_extract_failed", error=err or "empty"),
                        parent=self,
                    )
                    return
                add_voiceprint_sample(
                    self._working_store,
                    target_speaker,
                    emb,
                    label=media_p.name,
                    start_sec=round(float(start_sec), 2),
                    end_sec=round(float(end_sec), 2),
                )
                self._refresh_speakers_tree(select_name=target_speaker)
                self._update_dirty_state()
                self._set_status(t("voiceprint.status_sample_added", name=target_speaker), success=True)

            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_worker, daemon=True, name="vtp-vp-extract").start()

    def _on_extract_sample(self) -> None:
        if self._busy or self._picker_open:
            return
        if not self._selected_speaker:
            messagebox.showwarning(t("voiceprint.title"), t("voiceprint.err_select_speaker_first"), parent=self)
            return
        if not self._ensure_engine_ready_or_guide():
            return

        picked = filedialog.askopenfilename(
            parent=self,
            title=t("voiceprint.pick_sample_title"),
            filetypes=_MEDIA_FILETYPES,
        )
        if not picked:
            return
        media_p = Path(picked)
        target_speaker = self._selected_speaker
        dur = get_video_duration(media_p)
        eff_dur = float(dur) if (dur is not None and float(dur) > 0.5) else 30.0
        init_start = 0.0
        init_end = min(15.0, max(1.0, eff_dur))

        def _on_picked(s_sec: float, e_sec: float) -> None:
            if self.winfo_exists():
                self._start_voiceprint_extraction(media_p, target_speaker, s_sec, e_sec)

        def _on_cancelled() -> None:
            pass

        self._open_range_picker(
            media_p,
            speaker_name=target_speaker,
            duration=eff_dur,
            init_start=init_start,
            init_end=init_end,
            on_range_picked=_on_picked,
            on_cancelled=_on_cancelled,
        )

    def _on_delete_sample(self) -> None:
        if self._busy or not self._selected_speaker:
            return
        sel = list(self.samples_tree.selection())
        if not sel:
            return
        if len(sel) == 1:
            vals = self.samples_tree.item(sel[0], "values")
            smp_lbl = str(vals[0]) if vals else str(sel[0])
            confirm_msg = t("voiceprint.delete_sample_confirm", speaker=self._selected_speaker, label=smp_lbl)
        else:
            confirm_msg = t("voiceprint.delete_samples_batch_confirm", speaker=self._selected_speaker, count=len(sel))
        if not messagebox.askyesno(
            t("voiceprint.delete_sample_title"),
            confirm_msg,
            parent=self,
        ):
            return
        deleted = 0
        for sample_id in sel:
            if remove_voiceprint_sample(self._working_store, self._selected_speaker, str(sample_id)):
                deleted += 1
        if deleted > 0:
            self._refresh_speakers_tree(select_name=self._selected_speaker)
            self._update_dirty_state()
            if deleted == 1:
                self._set_status(t("voiceprint.status_sample_deleted"), success=False)
            else:
                self._set_status(t("voiceprint.status_samples_batch_deleted", count=deleted), success=False)

    def _on_test_audio(self) -> None:
        if self._busy:
            return
        speakers = self._working_store.get("speakers") or []
        has_any_centroid = any(bool(s.get("centroid") or s.get("samples")) for s in speakers)
        if not has_any_centroid:
            messagebox.showwarning(t("voiceprint.title"), t("voiceprint.err_empty_library"), parent=self)
            return
        if not self._ensure_engine_ready_or_guide():
            return

        picked = filedialog.askopenfilename(
            parent=self,
            title=t("voiceprint.pick_test_title"),
            filetypes=_MEDIA_FILETYPES,
        )
        if not picked:
            return
        media_p = Path(picked)
        store_copy = copy.deepcopy(self._working_store)
        eff_th = clamp_voiceprint_threshold(store_copy.get("threshold"))
        self._cancel_event.clear()
        self._set_busy(True, t("voiceprint.status_testing"))

        def _worker() -> None:
            try:
                ranked = identify_audio_against_voiceprints(
                    media_p,
                    store_copy,
                    threshold=eff_th,
                    cancel_event=self._cancel_event,
                )
                err = ""
            except Exception as exc:
                ranked = []
                err = str(exc)[:220]

            def _done() -> None:
                if not self.winfo_exists():
                    return
                self._set_busy(False)
                if err:
                    self.test_result_var.set(t("voiceprint.status_test_failed", error=err))
                    self._set_status(t("voiceprint.status_test_failed", error=err), success=False)
                    return
                if not ranked:
                    self.test_result_var.set(t("voiceprint.err_empty_library"))
                    return
                top3 = ranked[:3]
                parts: List[str] = []
                for idx, (nm, score, passed) in enumerate(top3, start=1):
                    badge = t("voiceprint.badge_pass") if passed else t("voiceprint.badge_below")
                    parts.append(f"#{idx} {nm}: {score:.2f} ({badge})")
                summary = t("voiceprint.test_result_line", threshold=f"{eff_th:.2f}", results=" ｜ ".join(parts))
                self.test_result_var.set(summary)
                self._set_status(t("voiceprint.status_test_done"), success=True)

            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_worker, daemon=True, name="vtp-vp-test").start()

    # ------------------------------------------------------------------
    # 儲存與關閉防呆
    # ------------------------------------------------------------------

    def _save_changes(self) -> bool:
        if self._busy:
            return False
        self._working_store["threshold"] = clamp_voiceprint_threshold(self.threshold_var.get())
        try:
            save_voiceprint_store(self._working_store, path=self._store_path)
        except Exception as exc:
            messagebox.showwarning(
                t("voiceprint.title"),
                t("voiceprint.status_save_failed", error=str(exc)[:180]),
                parent=self,
            )
            return False
        self._initial_snapshot = self._serialize_snapshot()
        self._update_dirty_state()
        done_msg = t("voiceprint.status_saved")
        self._set_status(f"✓ {done_msg}", success=True)
        if hasattr(self.app, "status_var"):
            try:
                self.app.status_var.set(f"✓ {done_msg}")
            except Exception:
                pass
        if hasattr(self.app, "log"):
            try:
                self.app.log(t("diar.log_tag_msg", msg=done_msg))
            except Exception:
                pass
        return True

    def _save_and_close(self) -> bool:
        if self._busy:
            return False
        if not self._save_changes():
            return False
        if self.winfo_exists():
            self.destroy()
        return True

    def _on_close(self, _event: object = None) -> None:
        if self._busy:
            self._cancel_event.set()
        if self._is_dirty():
            ans = ask_unsaved_changes_three_way(self)
            if ans is None:
                return
            if ans is True:
                if not self._save_changes():
                    return
        if self.winfo_exists():
            self.destroy()

"""ui_voiceprints.py - 「🎤 主播聲紋庫（Speaker Voiceprint Library）」管理視窗

設計規範：
- 固定底列（狀態回饋＋取消＋儲存變更）＋可捲動內容區，確保四語於 800×600 下零裁切。
- 嚴守全站 Dirty State：初始「✓ 儲存變更」呈 disabled，任何增刪改樣本／改名／調門檻亮起 normal，
  還原回原值恢復 disabled；未儲存關閉走共用 ask_unsaved_changes_three_way() 三鍵防呆。
- 不可逆刪除採 Danger.TButton 搭配單次確認；一般儲存與擷取完成採行內綠字／狀態列回饋（無冗餘 showinfo）。
- 所有背景聲紋抽取與試比對一律於 daemon 執行緒進行，並透過 after(0, ...) 安全回寫介面。
"""

from __future__ import annotations

import copy
import json
import os
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, List, Optional, Tuple

from i18n import t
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
    parse_optional_time_sec,
    remove_voiceprint_sample,
    rename_voiceprint_speaker,
    save_voiceprint_store,
)
from ui_theme import (
    THEME_PALETTES,
    ask_unsaved_changes_three_way,
    center_window_on_parent,
    create_scrollable_frame,
    resolve_theme_name,
)

_MEDIA_FILETYPES = (
    ("Media Files", "*.mp4 *.mkv *.webm *.mov *.avi *.flv *.ts *.m4v *.wav *.mp3 *.flac *.m4a *.aac *.ogg *.opus"),
    ("All Files", "*.*"),
)


class VoiceprintLibraryDialog(tk.Toplevel):
    """「🎤 主播聲紋庫」獨立管理視窗（含樣本擷取、質心自動計算、門檻微調與試比對）。"""

    def __init__(
        self,
        app: Any,
        *,
        store_path: Optional[Path] = None,
    ) -> None:
        super().__init__(app)
        self.app = app
        self._store_path: Path = Path(store_path) if store_path is not None else DEFAULT_VOICEPRINTS_PATH
        self._working_store: Dict[str, Any] = load_voiceprint_store(self._store_path)
        self._selected_speaker: str = ""
        self._busy: bool = False
        self._cancel_event = threading.Event()
        self._syncing_threshold: bool = False

        self.threshold_var = tk.DoubleVar(
            value=clamp_voiceprint_threshold(self._working_store.get("threshold"), DEFAULT_VOICEPRINT_THRESHOLD)
        )
        self.threshold_str_var = tk.StringVar(value=f"{self.threshold_var.get():.2f}")
        self.range_start_var = tk.StringVar(value="")
        self.range_end_var = tk.StringVar(value="")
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

        if hasattr(self.app, "_fit_dialog_to_content"):
            self.app._fit_dialog_to_content(self, min_w=640, max_w=730, min_h=440, max_h=520)
        else:
            self.update_idletasks()
            center_window_on_parent(self, app)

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
            command=self._save_changes,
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
            wraplength=420,
            justify="left",
        )
        self.status_lbl.pack(side="left", fill="x", expand=True, padx=(0, 8))

        # 2. 中段可捲動主內容區
        scroll_outer, content, _canvas, _sb = create_scrollable_frame(self)
        self._scroll_outer = scroll_outer
        self._content = content
        scroll_outer.pack(fill="both", expand=True, padx=10, pady=(8, 2))

        body = ttk.Frame(content)
        body.pack(fill="both", expand=True, padx=2, pady=2)

        # 左欄：主播清單
        self.lf_speakers = ttk.LabelFrame(body, text=t("voiceprint.lf_speakers"))
        self.lf_speakers.pack(side="left", fill="y", padx=(0, 8), pady=2)

        spk_tree_f = ttk.Frame(self.lf_speakers)
        spk_tree_f.pack(fill="both", expand=True, padx=6, pady=(6, 4))

        self.speakers_tree = ttk.Treeview(
            spk_tree_f,
            columns=("name", "count"),
            show="headings",
            height=9,
            selectmode="browse",
        )
        self.speakers_tree.heading("name", text=t("voiceprint.col_speaker"))
        self.speakers_tree.heading("count", text=t("voiceprint.col_samples"))
        self.speakers_tree.column("name", width=118, minwidth=80, anchor="w")
        self.speakers_tree.column("count", width=54, minwidth=44, anchor="center")
        self.speakers_tree.pack(side="left", fill="both", expand=True)
        spk_sb = ttk.Scrollbar(spk_tree_f, orient="vertical", command=self.speakers_tree.yview)
        spk_sb.pack(side="right", fill="y")
        self.speakers_tree.configure(yscrollcommand=spk_sb.set)
        self.speakers_tree.bind("<<TreeviewSelect>>", self._on_speaker_selected)
        self.speakers_tree.bind("<F2>", lambda _e: self._on_rename_speaker())
        self.speakers_tree.bind("<Delete>", lambda _e: self._on_delete_speaker())

        spk_btns = ttk.Frame(self.lf_speakers)
        spk_btns.pack(fill="x", padx=6, pady=(2, 6))
        self.add_spk_btn = ttk.Button(
            spk_btns,
            text=t("voiceprint.btn_add_speaker"),
            command=self._on_add_speaker,
        )
        self.add_spk_btn.pack(side="left", padx=(0, 4))
        self.rename_spk_btn = ttk.Button(
            spk_btns,
            text=t("voiceprint.btn_rename_speaker"),
            command=self._on_rename_speaker,
        )
        self.rename_spk_btn.pack(side="left", padx=(0, 4))
        self.del_spk_btn = ttk.Button(
            spk_btns,
            text=t("voiceprint.btn_delete_speaker"),
            style="Danger.TButton",
            command=self._on_delete_speaker,
        )
        self.del_spk_btn.pack(side="left")

        # 右欄：樣本清單＋擷取＋門檻與試比對
        right_col = ttk.Frame(body)
        right_col.pack(side="left", fill="both", expand=True, pady=2)

        # 右上：該主播的樣本清單與擷取工具
        self.lf_samples = ttk.LabelFrame(right_col, text=t("voiceprint.lf_samples"))
        self.lf_samples.pack(fill="both", expand=True, pady=(0, 6))

        smp_tree_f = ttk.Frame(self.lf_samples)
        smp_tree_f.pack(fill="both", expand=True, padx=6, pady=(6, 4))

        self.samples_tree = ttk.Treeview(
            smp_tree_f,
            columns=("label", "range", "date"),
            show="headings",
            height=5,
            selectmode="browse",
        )
        self.samples_tree.heading("label", text=t("voiceprint.col_source"))
        self.samples_tree.heading("range", text=t("voiceprint.col_range"))
        self.samples_tree.heading("date", text=t("voiceprint.col_date"))
        self.samples_tree.column("label", width=180, minwidth=100, anchor="w")
        self.samples_tree.column("range", width=92, minwidth=70, anchor="center")
        self.samples_tree.column("date", width=108, minwidth=80, anchor="center")
        self.samples_tree.pack(side="left", fill="both", expand=True)
        smp_sb = ttk.Scrollbar(smp_tree_f, orient="vertical", command=self.samples_tree.yview)
        smp_sb.pack(side="right", fill="y")
        self.samples_tree.configure(yscrollcommand=smp_sb.set)
        self.samples_tree.bind("<Delete>", lambda _e: self._on_delete_sample())

        # 區間設定列
        rng_row = ttk.Frame(self.lf_samples)
        rng_row.pack(fill="x", padx=6, pady=(2, 4))
        self.start_lbl = ttk.Label(rng_row, text=t("voiceprint.start_lbl"))
        self.start_lbl.pack(side="left", padx=(0, 2))
        self.start_entry = ttk.Entry(rng_row, textvariable=self.range_start_var, width=9)
        self.start_entry.pack(side="left", padx=(0, 8))
        self.end_lbl = ttk.Label(rng_row, text=t("voiceprint.end_lbl"))
        self.end_lbl.pack(side="left", padx=(0, 2))
        self.end_entry = ttk.Entry(rng_row, textvariable=self.range_end_var, width=9)
        self.end_entry.pack(side="left", padx=(0, 8))
        self.range_hint_lbl = ttk.Label(
            rng_row,
            text=t("voiceprint.range_hint"),
            style="Muted.TLabel",
            font=("Microsoft JhengHei UI", 8),
        )
        self.range_hint_lbl.pack(side="left", fill="x", expand=True)

        # 樣本操作按鈕列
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

        # 右下：比對門檻微調與試比對
        self.lf_test = ttk.LabelFrame(right_col, text=t("voiceprint.lf_threshold_test"))
        self.lf_test.pack(fill="x")

        th_row = ttk.Frame(self.lf_test)
        th_row.pack(fill="x", padx=6, pady=(6, 2))
        self.threshold_lbl = ttk.Label(th_row, text=t("voiceprint.threshold_lbl"))
        self.threshold_lbl.pack(side="left", padx=(0, 4))
        self.threshold_scale = ttk.Scale(
            th_row,
            from_=MIN_VOICEPRINT_THRESHOLD,
            to=MAX_VOICEPRINT_THRESHOLD,
            orient="horizontal",
            variable=self.threshold_var,
            length=130,
            command=self._on_threshold_scale_changed,
        )
        self.threshold_scale.pack(side="left", padx=(0, 6))
        self.threshold_spin = ttk.Spinbox(
            th_row,
            from_=MIN_VOICEPRINT_THRESHOLD,
            to=MAX_VOICEPRINT_THRESHOLD,
            increment=0.01,
            width=6,
            textvariable=self.threshold_str_var,
            command=self._on_threshold_spin_changed,
        )
        self.threshold_spin.pack(side="left", padx=(0, 8))
        self.threshold_spin.bind("<FocusOut>", lambda _e: self._on_threshold_spin_changed(), add="+")
        self.threshold_spin.bind("<Return>", lambda _e: self._on_threshold_spin_changed(), add="+")
        self.threshold_str_var.trace_add("write", lambda *_a: self._on_threshold_str_trace())

        self.test_audio_btn = ttk.Button(
            th_row,
            text=t("voiceprint.btn_test_audio"),
            command=self._on_test_audio,
        )
        self.test_audio_btn.pack(side="right")

        self.threshold_tip_lbl = ttk.Label(
            self.lf_test,
            text=t("voiceprint.threshold_tip"),
            style="Muted.TLabel",
            wraplength=420,
            justify="left",
            font=("Microsoft JhengHei UI", 8),
        )
        self.threshold_tip_lbl.pack(anchor="w", padx=6, pady=(0, 4))

        self.prog_bar = ttk.Progressbar(self.lf_test, mode="indeterminate", maximum=100.0)
        self.test_result_lbl = ttk.Label(
            self.lf_test,
            textvariable=self.test_result_var,
            wraplength=420,
            justify="left",
        )
        self.test_result_lbl.pack(anchor="w", fill="x", padx=6, pady=(2, 6))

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
            self.start_lbl.configure(text=t("voiceprint.start_lbl"))
            self.end_lbl.configure(text=t("voiceprint.end_lbl"))
            self.range_hint_lbl.configure(text=t("voiceprint.range_hint"))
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

    def _on_speaker_selected(self, _event: object = None) -> None:
        sel = self.speakers_tree.selection()
        if not sel:
            self._selected_speaker = ""
        else:
            vals = self.speakers_tree.item(sel[0], "values")
            self._selected_speaker = str(vals[0]) if vals else ""
        self._refresh_samples_tree()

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
        if self._busy or not self._selected_speaker:
            return
        name = self._selected_speaker
        if not messagebox.askyesno(
            t("voiceprint.delete_speaker_title"),
            t("voiceprint.delete_speaker_confirm", name=name),
            parent=self,
        ):
            return
        if delete_voiceprint_speaker(self._working_store, name):
            self._selected_speaker = ""
            self._refresh_speakers_tree()
            self._update_dirty_state()
            self._set_status(t("voiceprint.status_speaker_deleted", name=name), success=False)

    # ------------------------------------------------------------------
    # 樣本擷取、刪除與試比對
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

    def _on_extract_sample(self) -> None:
        if self._busy:
            return
        if not self._selected_speaker:
            messagebox.showwarning(t("voiceprint.title"), t("voiceprint.err_select_speaker_first"), parent=self)
            return
        if not self._ensure_engine_ready_or_guide():
            return

        try:
            start_sec = parse_optional_time_sec(self.range_start_var.get())
            end_sec = parse_optional_time_sec(self.range_end_var.get())
            if start_sec is not None and end_sec is not None and end_sec <= start_sec:
                raise ValueError(t("voiceprint.err_invalid_range"))
        except ValueError as exc:
            messagebox.showwarning(t("voiceprint.title"), str(exc), parent=self)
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
        self._cancel_event.clear()
        self._set_busy(True, t("voiceprint.status_extracting", name=target_speaker))

        def _worker() -> None:
            try:
                emb = extract_voiceprint_embedding(
                    media_p,
                    start_sec=start_sec,
                    end_sec=end_sec,
                    default_duration_sec=20.0,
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
                    start_sec=start_sec,
                    end_sec=end_sec,
                )
                self._refresh_speakers_tree(select_name=target_speaker)
                self._update_dirty_state()
                self._set_status(t("voiceprint.status_sample_added", name=target_speaker), success=True)

            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_worker, daemon=True, name="vtp-vp-extract").start()

    def _on_delete_sample(self) -> None:
        if self._busy or not self._selected_speaker:
            return
        sel = self.samples_tree.selection()
        if not sel:
            return
        sample_id = str(sel[0])
        if remove_voiceprint_sample(self._working_store, self._selected_speaker, sample_id):
            self._refresh_speakers_tree(select_name=self._selected_speaker)
            self._update_dirty_state()
            self._set_status(t("voiceprint.status_sample_deleted"), success=False)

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
        if hasattr(self.app, "log"):
            try:
                self.app.log(t("diar.log_tag_msg", msg=done_msg))
            except Exception:
                pass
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

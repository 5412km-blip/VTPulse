"""跨世代／自訂語音模型（Custom ASR）圖形化管理與安裝視窗"""

from __future__ import annotations

import threading
from i18n import tr_text
from i18n import tr_log
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any, Callable, List, Optional

from custom_asr import (
    BACKEND_EXTERNAL_CMD,
    BACKEND_FASTER_WHISPER,
    BACKEND_GGML_BIN,
    BACKEND_HF_TRANSFORMERS,
    BACKEND_KEY_TO_LABEL,
    BACKEND_LABEL_TO_KEY,
    BACKEND_NEMO,
    CustomAsrModel,
    delete_custom_asr_model,
    get_custom_model_install_status,
    install_custom_asr_model,
    load_custom_asr_models,
    make_custom_model_id,
    upsert_custom_asr_model,
)
from whisper_engine import sync_custom_asr_engines
from ui_theme import create_scrollable_frame


class CustomAsrManagerDialog(tk.Toplevel):
    """讓使用者自行下載、匯入並管理跨世代語音模型（全隔離安裝，不動主 .venv）"""

    def __init__(
        self,
        parent: tk.Misc,
        *,
        on_changed: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.on_changed = on_changed
        self._models: List[CustomAsrModel] = []
        self._editing_id: Optional[str] = None
        self._installing: bool = False
        self._cancel_event = threading.Event()

        self.title(tr_text("🧩 自訂語音模型管理（獨立隔離環境）"))
        self.transient(parent)

        self.name_var = tk.StringVar()
        self.backend_lbl_var = tk.StringVar(value=BACKEND_KEY_TO_LABEL[BACKEND_HF_TRANSFORMERS])
        self.source_var = tk.StringVar()
        self.token_var = tk.StringVar()
        self.extra_pip_var = tk.StringVar()
        self.custom_cmd_var = tk.StringVar()
        self.notes_var = tk.StringVar()
        self.trust_remote_code_var = tk.BooleanVar(value=False)
        self._loading_form: bool = False
        self._restoring_sel: bool = False
        self._form_snapshot: Optional[tuple[Any, ...]] = None

        self._build_ui()
        for _v in (
            self.name_var,
            self.backend_lbl_var,
            self.source_var,
            self.token_var,
            self.extra_pip_var,
            self.custom_cmd_var,
            self.notes_var,
            self.trust_remote_code_var,
        ):
            _v.trace_add("write", self._update_dirty_state)
        self._reload_list()
        self._sync_form_field_states()
        self._reset_form_snapshot()
        self.bind("<Escape>", self._on_close)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        fit_owner = parent if hasattr(parent, "_fit_dialog_to_content") else getattr(parent, "app", None)
        if fit_owner is not None and hasattr(fit_owner, "_fit_dialog_to_content"):
            self.update_idletasks()
            self._custom_canvas.configure(width=880, height=min(620, max(300, self._custom_content.winfo_reqheight() + 8)))
            fit_owner._fit_dialog_to_content(self, min_w=600, max_w=920, min_h=360, max_h=760)

    def _build_ui(self) -> None:
        scroll_outer, content, canvas, _scrollbar = create_scrollable_frame(self)
        self._custom_content = content
        self._custom_canvas = canvas
        scroll_outer.pack(fill="both", expand=True)
        intro = ttk.Label(
            content,
            text=(
                "可自行下載或匯入任何語音模型（Hugging Face Transformers、NeMo／BlackBear-ASR、faster-whisper CT2、"
                "本機 GGML .bin 或自訂外部指令）。所有隔離環境皆安裝於 bin/custom_asr/，絕不影響原本主程式環境；新增後立即出現在所有「轉錄引擎」下拉選單。"
            ),
            foreground="#334155",
            wraplength=820,
            justify="left",
        )
        intro.pack(fill="x", padx=12, pady=(10, 6))

        # 1. 已新增模型清單
        list_frame = ttk.LabelFrame(content, text="1. 已註冊的自訂語音模型")
        list_frame.pack(fill="both", expand=False, padx=12, pady=(0, 6))

        cols = ("name", "backend", "source", "status")
        self.tree = ttk.Treeview(list_frame, columns=cols, show="headings", height=5, selectmode="browse")
        self.tree.heading("name", text="顯示名稱")
        self.tree.heading("backend", text="模型框架")
        self.tree.heading("source", text="來源（Repo ID / 路徑 / URL）")
        self.tree.heading("status", text="狀態")
        self.tree.column("name", width=150, anchor="w")
        self.tree.column("backend", width=190, anchor="w")
        self.tree.column("source", width=310, anchor="w")
        self.tree.column("status", width=155, anchor="w")
        self.tree.pack(fill="x", padx=8, pady=(6, 6))
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        from ui_theme import bind_tree_standard_shortcuts
        bind_tree_standard_shortcuts(self.tree, on_delete=self._delete_selected)

        # 2. 快速範例列
        tpl_row = ttk.Frame(content)
        tpl_row.pack(fill="x", padx=12, pady=(0, 4))
        ttk.Label(tpl_row, text="快速範本：", foreground="#475569").pack(side="left")
        ttk.Button(
            tpl_row,
            text="範例：NeMo（如 BlackBear-ASR）",
            command=self._fill_example_nemo,
        ).pack(side="left", padx=(4, 4))
        ttk.Button(
            tpl_row,
            text="範例：HF Transformers 新模型",
            command=self._fill_example_hf,
        ).pack(side="left", padx=4)
        ttk.Button(
            tpl_row,
            text="範例：本機 GGML .bin",
            command=self._fill_example_ggml,
        ).pack(side="left", padx=4)
        ttk.Button(
            tpl_row,
            text="＋ 清空新增",
            command=self._clear_form,
        ).pack(side="right")

        # 3. 編輯／安裝表單
        form = ttk.LabelFrame(content, text="2. 模型設定與下載安裝")
        form.pack(fill="x", padx=12, pady=(0, 6))
        form.columnconfigure(1, weight=1)

        ttk.Label(form, text="顯示名稱：").grid(row=0, column=0, sticky="w", padx=(10, 4), pady=4)
        ttk.Entry(form, textvariable=self.name_var).grid(row=0, column=1, columnspan=2, sticky="ew", padx=(0, 10), pady=4)

        ttk.Label(form, text="模型框架：").grid(row=1, column=0, sticky="w", padx=(10, 4), pady=4)
        self.backend_cb = ttk.Combobox(
            form,
            textvariable=self.backend_lbl_var,
            values=list(BACKEND_LABEL_TO_KEY.keys()),
            state="readonly",
        )
        self.backend_cb.grid(row=1, column=1, columnspan=2, sticky="ew", padx=(0, 10), pady=4)
        self.backend_cb.bind("<<ComboboxSelected>>", lambda _e: self._sync_form_field_states())

        ttk.Label(form, text="模型來源：").grid(row=2, column=0, sticky="w", padx=(10, 4), pady=4)
        src_box = ttk.Frame(form)
        src_box.grid(row=2, column=1, columnspan=2, sticky="ew", padx=(0, 10), pady=4)
        ttk.Entry(src_box, textvariable=self.source_var).pack(side="left", fill="x", expand=True)
        ttk.Button(src_box, text="選檔案...", command=self._pick_source_file).pack(side="left", padx=(4, 0))
        ttk.Button(src_box, text="選資料夾...", command=self._pick_source_dir).pack(side="left", padx=(4, 0))

        ttk.Label(form, text="HF Token（選填）：").grid(row=3, column=0, sticky="w", padx=(10, 4), pady=4)
        self.token_entry = ttk.Entry(form, textvariable=self.token_var, show="*")
        self.token_entry.grid(row=3, column=1, sticky="ew", padx=(0, 6), pady=4)
        ttk.Label(
            form,
            text="需授權模型（如 BlackBear-ASR）才需填",
            foreground="#64748b",
            font=("Microsoft JhengHei UI", 8),
        ).grid(row=3, column=2, sticky="w", padx=(0, 10), pady=4)

        ttk.Label(form, text="額外套件（選填）：").grid(row=4, column=0, sticky="w", padx=(10, 4), pady=4)
        self.extra_pip_entry = ttk.Entry(form, textvariable=self.extra_pip_var)
        self.extra_pip_entry.grid(row=4, column=1, sticky="ew", padx=(0, 6), pady=4)
        ttk.Label(
            form,
            text="空白分隔，例如：librosa einops",
            foreground="#64748b",
            font=("Microsoft JhengHei UI", 8),
        ).grid(row=4, column=2, sticky="w", padx=(0, 10), pady=4)

        ttk.Label(form, text="外部指令範本：").grid(row=5, column=0, sticky="w", padx=(10, 4), pady=4)
        self.cmd_entry = ttk.Entry(form, textvariable=self.custom_cmd_var)
        self.cmd_entry.grid(row=5, column=1, columnspan=2, sticky="ew", padx=(0, 10), pady=4)

        self.trust_remote_cb = ttk.Checkbutton(
            form,
            text="允許執行模型倉庫遠端程式碼（HF trust_remote_code，預設關閉・僅信任來源時勾選）",
            variable=self.trust_remote_code_var,
        )
        self.trust_remote_cb.grid(row=6, column=0, columnspan=3, sticky="w", padx=10, pady=(2, 2))

        self.backend_tip_var = tk.StringVar(value="")
        ttk.Label(
            form,
            textvariable=self.backend_tip_var,
            foreground="#0369a1",
            font=("Microsoft JhengHei UI", 8),
            wraplength=800,
            justify="left",
        ).grid(row=7, column=0, columnspan=3, sticky="w", padx=10, pady=(2, 6))

        # 4. 操作按鈕列
        btn_row = ttk.Frame(self)
        btn_row.pack(side="bottom", fill="x", padx=12, pady=(0, 6))
        self.btn_save = ttk.Button(btn_row, text="✓ 僅儲存設定", command=self._save_only, state="disabled")
        self.btn_save.pack(side="left", padx=(0, 6))
        self.btn_install = ttk.Button(btn_row, text="⬇️ 下載並安裝模型（獨立隔離環境）", command=self._start_install)
        self.btn_install.pack(side="left", padx=(0, 6))
        self.btn_stop = ttk.Button(btn_row, text="⏹ 停止", state="disabled", style="Danger.TButton", command=self._stop_install)
        self.btn_stop.pack(side="left", padx=(0, 6))
        self.btn_delete = ttk.Button(btn_row, text="🗑️ 移除選取模型", command=self._delete_selected)
        self.btn_delete.pack(side="left", padx=(12, 0))
        ttk.Button(btn_row, text="關閉", command=self._on_close).pack(side="right")

        # 5. 即時安裝與下載日誌（頂部附輕量進度條）
        log_frame = ttk.LabelFrame(content, text="3. 安裝／下載即時日誌")
        log_frame.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        self.install_status_var = tk.StringVar(value="")
        self.install_prog_var = tk.DoubleVar(value=0.0)
        self._install_prog_indet = False
        prog_row = ttk.Frame(log_frame)
        prog_row.pack(fill="x", padx=6, pady=(4, 0))
        ttk.Label(prog_row, textvariable=self.install_status_var, foreground="#0369a1", font=("Microsoft JhengHei UI", 8)).pack(side="left", padx=(0, 6))
        self.install_prog_bar = ttk.Progressbar(
            prog_row,
            variable=self.install_prog_var,
            maximum=100.0,
            mode="determinate",
        )
        self.install_prog_bar.pack(side="left", fill="x", expand=True)
        self.log_box = scrolledtext.ScrolledText(
            log_frame,
            height=8,
            font=("Consolas", 9),
            bg="#0f172a",
            fg="#e2e8f0",
            state="disabled",
        )
        self.log_box.pack(fill="both", expand=True, padx=6, pady=6)

    def _append_log(self, msg: str) -> None:
        def _ui() -> None:
            if not self.winfo_exists():
                return
            self.log_box.configure(state="normal")
            self.log_box.insert("end", msg + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")

        self.after(0, _ui)

    def _reload_list(self, select_id: Optional[str] = None) -> None:
        self._models = load_custom_asr_models()
        self.tree.delete(*self.tree.get_children())
        for m in self._models:
            _ok, status_txt = get_custom_model_install_status(m)
            b_short = BACKEND_KEY_TO_LABEL.get(m.backend, m.backend).split("（", 1)[0]
            self.tree.insert(
                "",
                "end",
                iid=m.model_id,
                values=(m.name, b_short, m.source or m.local_path or m.custom_cmd, status_txt),
            )
        if select_id and self.tree.exists(select_id):
            self.tree.selection_set(select_id)
            self.tree.see(select_id)

    def _notify_parent(self) -> None:
        sync_custom_asr_engines()
        if self.on_changed is not None:
            try:
                self.on_changed()
            except Exception:
                pass

    def _capture_form_snapshot(self) -> tuple[Any, ...]:
        return (
            self.name_var.get().strip(),
            self.backend_lbl_var.get().strip(),
            self.source_var.get().strip(),
            self.token_var.get().strip(),
            self.extra_pip_var.get().strip(),
            self.custom_cmd_var.get().strip(),
            self.notes_var.get().strip(),
            bool(self.trust_remote_code_var.get()),
        )

    def _reset_form_snapshot(self) -> None:
        self._form_snapshot = self._capture_form_snapshot()
        self._update_dirty_state()

    def _is_dirty(self) -> bool:
        if self._loading_form or self._form_snapshot is None:
            return False
        return self._capture_form_snapshot() != self._form_snapshot

    def _update_dirty_state(self, *_args: object) -> None:
        if self._loading_form:
            return
        if hasattr(self, "btn_save") and self.btn_save.winfo_exists():
            if self._installing:
                self.btn_save.configure(state="disabled")
            else:
                self.btn_save.configure(state="normal" if self._is_dirty() else "disabled")

    def _on_tree_select(self, _event: object = None) -> None:
        if self._restoring_sel:
            return
        sel = self.tree.selection()
        if not sel:
            return
        mid = sel[0]
        if mid == self._editing_id:
            return
        if self._is_dirty():
            from ui_theme import ask_unsaved_changes_three_way

            ans = ask_unsaved_changes_three_way(self)
            if ans is None:
                self._restoring_sel = True
                try:
                    if self._editing_id and self.tree.exists(self._editing_id):
                        self.tree.selection_set(self._editing_id)
                    else:
                        self.tree.selection_remove(self.tree.selection())
                finally:
                    self._restoring_sel = False
                return
            if ans is True:
                if not self._save_only():
                    self._restoring_sel = True
                    try:
                        if self._editing_id and self.tree.exists(self._editing_id):
                            self.tree.selection_set(self._editing_id)
                        else:
                            self.tree.selection_remove(self.tree.selection())
                    finally:
                        self._restoring_sel = False
                    return
        target = next((m for m in self._models if m.model_id == mid), None)
        if target is None:
            return
        self._loading_form = True
        try:
            self._editing_id = target.model_id
            self.name_var.set(target.name)
            self.backend_lbl_var.set(BACKEND_KEY_TO_LABEL.get(target.backend, BACKEND_KEY_TO_LABEL[BACKEND_HF_TRANSFORMERS]))
            self.source_var.set(target.source)
            self.token_var.set(target.hf_token)
            self.extra_pip_var.set(target.extra_pip)
            self.custom_cmd_var.set(target.custom_cmd)
            self.notes_var.set(target.notes)
            self.trust_remote_code_var.set(bool(getattr(target, "trust_remote_code", False)))
            self._sync_form_field_states()
        finally:
            self._loading_form = False
        self._reset_form_snapshot()

    def _clear_form(self) -> None:
        self._loading_form = True
        try:
            self._editing_id = None
            self.tree.selection_remove(self.tree.selection())
            self.name_var.set("")
            self.backend_lbl_var.set(BACKEND_KEY_TO_LABEL[BACKEND_HF_TRANSFORMERS])
            self.source_var.set("")
            self.token_var.set("")
            self.extra_pip_var.set("")
            self.custom_cmd_var.set("")
            self.notes_var.set("")
            self.trust_remote_code_var.set(False)
            self._sync_form_field_states()
        finally:
            self._loading_form = False
        self._reset_form_snapshot()

    def _fill_example_nemo(self) -> None:
        self._clear_form()
        self.name_var.set("BlackBear-ASR")
        self.backend_lbl_var.set(BACKEND_KEY_TO_LABEL[BACKEND_NEMO])
        self.source_var.set("OpenFormosa/blackbear-asr")
        self._sync_form_field_states()
        self._append_log(tr_log("[提示] 已帶入 NeMo 範例（BlackBear-ASR）。若為需授權模型，請先至 Hugging Face 頁面點選同意授權並填入 HF Token，再按「下載並安裝模型」。"))

    def _fill_example_hf(self) -> None:
        self._clear_form()
        self.name_var.set("新世代 HF 語音模型")
        self.backend_lbl_var.set(BACKEND_KEY_TO_LABEL[BACKEND_HF_TRANSFORMERS])
        self.source_var.set("openai/whisper-large-v3-turbo")
        self._sync_form_field_states()

    def _fill_example_ggml(self) -> None:
        self._clear_form()
        self.name_var.set("自訂 GGML 模型")
        self.backend_lbl_var.set(BACKEND_KEY_TO_LABEL[BACKEND_GGML_BIN])
        self.source_var.set("")
        self._sync_form_field_states()

    def _sync_form_field_states(self) -> None:
        bk = BACKEND_LABEL_TO_KEY.get(self.backend_lbl_var.get(), BACKEND_HF_TRANSFORMERS)
        self.cmd_entry.configure(state="normal" if bk == BACKEND_EXTERNAL_CMD else "disabled")
        self.extra_pip_entry.configure(
            state="normal" if bk in (BACKEND_HF_TRANSFORMERS, BACKEND_NEMO) else "disabled"
        )
        self.trust_remote_cb.configure(
            state="normal" if bk == BACKEND_HF_TRANSFORMERS else "disabled"
        )
        tips = {
            BACKEND_HF_TRANSFORMERS: "【實驗性・不保證相容未來模型】填入 Hugging Face Repo ID 或本機資料夾，建獨立 Python 3.11 + CUDA 環境。預設不啟用 trust_remote_code。",
            BACKEND_NEMO: "【實驗性・不保證相容未來模型】填入 NeMo Repo ID（如 OpenFormosa/blackbear-asr）或本機 .nemo 檔，建專屬隔離環境並安裝 nemo_toolkit[asr]。",
            BACKEND_FASTER_WHISPER: "說明：填入 CTranslate2 格式的 HF Repo ID 或本機資料夾，直接由內建 faster-whisper 引擎加速推論（推薦・穩定）。",
            BACKEND_GGML_BIN: "說明：選擇本機已下載的 .bin 模型檔，或貼上 .bin 直連下載網址，將以全顯卡 DirectCompute GPU 加速（推薦・穩定）。",
            BACKEND_EXTERNAL_CMD: "說明：以參數陣列直接執行（不經系統 Shell，支援含空白路徑，不支援 | 或重導向）。可用 {audio}、{output}、{lang}；輸出 {\"segments\": [{\"start\": 0, \"end\": 3, \"text\": \"...\"}]}。",
        }
        self.backend_tip_var.set(tips.get(bk, ""))

    def _pick_source_file(self) -> None:
        p = filedialog.askopenfilename(
            title="選擇模型檔案（.bin / .nemo / 其他權重）",
            filetypes=[("模型檔案 (*.bin;*.nemo;*.pt;*.safetensors)", "*.bin;*.nemo;*.pt;*.safetensors"), ("所有檔案", "*.*")],
            parent=self,
        )
        if p:
            self.source_var.set(p)

    def _pick_source_dir(self) -> None:
        p = filedialog.askdirectory(title="選擇已下載的模型資料夾", parent=self)
        if p:
            self.source_var.set(p)

    def _collect_model_from_form(self) -> Optional[CustomAsrModel]:
        name = self.name_var.get().strip()
        bk = BACKEND_LABEL_TO_KEY.get(self.backend_lbl_var.get(), BACKEND_HF_TRANSFORMERS)
        src = self.source_var.get().strip()
        cmd = self.custom_cmd_var.get().strip()
        if not name:
            messagebox.showwarning(tr_log("欄位未填"), tr_log("請填寫「顯示名稱」（將顯示在轉錄引擎下拉選單中）。"), parent=self)
            return None
        if bk == BACKEND_EXTERNAL_CMD:
            if not cmd:
                messagebox.showwarning(tr_log("欄位未填"), tr_log("使用「自訂外部指令」時，請填寫外部指令範本。"), parent=self)
                return None
        elif not src:
            messagebox.showwarning(tr_log("欄位未填"), tr_log("請填寫「模型來源」（Hugging Face Repo ID、下載網址或本機路徑）。"), parent=self)
            return None

        existing_ids = {m.model_id for m in self._models}
        if self._editing_id:
            mid = self._editing_id
            old = next((m for m in self._models if m.model_id == mid), None)
            old_local = old.local_path if old is not None else ""
        else:
            mid = make_custom_model_id(name, existing_ids)
            old_local = ""

        return CustomAsrModel(
            model_id=mid,
            name=name,
            backend=bk,
            source=src,
            hf_token=self.token_var.get().strip(),
            extra_pip=self.extra_pip_var.get().strip(),
            custom_cmd=cmd,
            local_path=old_local,
            notes=self.notes_var.get().strip(),
            trust_remote_code=bool(self.trust_remote_code_var.get()) if bk == BACKEND_HF_TRANSFORMERS else False,
        )

    def _confirm_security_if_needed(self, model: CustomAsrModel) -> bool:
        """對具備執行外部程式或遠端程式碼能力之模式彈出明確安全風險確認"""
        if model.backend == BACKEND_EXTERNAL_CMD:
            return bool(
                messagebox.askyesno(
                    tr_log("⚠️ 安全提醒：自訂外部指令"),
                    tr_log("「自訂外部指令」會直接執行您指定的外部執行檔或腳本（以參數陣列執行、不經系統 Shell）。\n\n"
                    f"即將儲存的指令：\n{model.custom_cmd}\n\n"
                    "請確認您完全信任此程式來源後再繼續，確定要儲存嗎？"),
                    parent=self,
                )
            )
        if model.backend == BACKEND_HF_TRANSFORMERS and model.trust_remote_code:
            return bool(
                messagebox.askyesno(
                    tr_log("⚠️ 安全警告：啟用 trust_remote_code"),
                    tr_log(f"您已勾選允許「{model.source}」執行模型倉庫內的遠端 Python 程式碼（trust_remote_code=True）。\n\n"
                    "請確認您信任該模型發布者，確定要繼續嗎？"),
                    parent=self,
                )
            )
        return True

    def _save_only(self) -> bool:
        model = self._collect_model_from_form()
        if model is None:
            return False
        if not self._confirm_security_if_needed(model):
            return False
        upsert_custom_asr_model(model)
        self._editing_id = model.model_id
        self._reload_list(select_id=model.model_id)
        self._notify_parent()
        self._reset_form_snapshot()
        self._append_log(tr_log(f"[已儲存] 「{model.name}」已加入全專案轉錄引擎下拉選單（顯示為 {model.engine_label}）。"))
        return True

    def _start_install(self) -> None:
        if self._installing:
            return
        model = self._collect_model_from_form()
        if model is None:
            return
        if not self._confirm_security_if_needed(model):
            return
        upsert_custom_asr_model(model)
        self._editing_id = model.model_id
        self._reload_list(select_id=model.model_id)
        self._notify_parent()

        self._installing = True
        self._cancel_event.clear()
        self.btn_install.configure(state="disabled")
        self.btn_save.configure(state="disabled")
        self.btn_delete.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self._set_install_progress(-1.0, tr_log(f"正在安裝：{model.name}..."))
        self._append_log(tr_log(f"=== 開始安裝自訂模型：{model.name} ({model.backend}) ==="))

        def _worker() -> None:
            try:
                installed = install_custom_asr_model(
                    model,
                    cancel_event=self._cancel_event,
                    log=self._append_log,
                    progress_cb=lambda p, m: self.after(0, lambda pv=p, mv=m: self._set_install_progress(pv, mv)),
                )

                def _ok() -> None:
                    self._installing = False
                    if not self.winfo_exists():
                        return
                    self._set_install_progress(100.0, tr_log(f"✓ 已完成安裝：{installed.name}"))
                    self.btn_install.configure(state="normal")
                    self.btn_save.configure(state="normal")
                    self.btn_delete.configure(state="normal")
                    self.btn_stop.configure(state="disabled")
                    self._reload_list(select_id=installed.model_id)
                    self._notify_parent()
                    self._append_log(tr_log(f"=== 安裝完成！「{installed.engine_label}」已可於所有轉錄引擎選單直接使用 ==="))
                    self._append_log(
                        tr_log(f"✅ 「{installed.name}」已安裝完成！現在可在轉錄引擎選單中選擇「{installed.engine_label}」。")
                    )
                    if hasattr(self.app, "srt_status_var"):
                        self.app.srt_status_var.set(tr_log(f"✓ 自訂語音模型「{installed.name}」已安裝完成"))

                self.after(0, _ok)
            except Exception as exc:
                err_msg = str(exc)

                def _err() -> None:
                    self._installing = False
                    if not self.winfo_exists():
                        return
                    self._set_install_progress(0.0, tr_log("安裝未完成"))
                    self.btn_install.configure(state="normal")
                    self.btn_save.configure(state="normal")
                    self.btn_delete.configure(state="normal")
                    self.btn_stop.configure(state="disabled")
                    self._reload_list(select_id=model.model_id)
                    self._append_log(tr_log(f"[失敗] {err_msg}"))
                    messagebox.showerror(tr_log("安裝未完成"), err_msg, parent=self)

                self.after(0, _err)

        threading.Thread(target=_worker, daemon=True).start()

    def _set_install_progress(self, pct: float, status: str) -> None:
        if not self.winfo_exists():
            return
        bar = getattr(self, "install_prog_bar", None)
        if pct < 0.0:
            if bar is not None and not getattr(self, "_install_prog_indet", False):
                bar.configure(mode="indeterminate")
                bar.start(12)
                self._install_prog_indet = True
            self.install_status_var.set(status)
        else:
            v = max(0.0, min(100.0, float(pct)))
            if bar is not None and getattr(self, "_install_prog_indet", False):
                bar.stop()
                bar.configure(mode="determinate")
                self._install_prog_indet = False
            self.install_prog_var.set(v)
            self.install_status_var.set(f"{status} ({v:.0f}%)" if 0.0 < v < 100.0 else status)

    def _stop_install(self) -> None:
        if self._installing:
            self._cancel_event.set()
            self._append_log(tr_log("[中止] 正在中止安裝程序..."))

    def _delete_selected(self) -> None:
        if self._installing:
            return
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo(tr_log("提示"), tr_log("請先在上方清單點選要移除的模型。"), parent=self)
            return
        mid = sel[0]
        target = next((m for m in self._models if m.model_id == mid), None)
        if target is None:
            return
        if not messagebox.askyesno(
            tr_log("確認移除"),
            tr_log(f"確定要從清單移除「{target.name}」嗎？"),
            parent=self,
        ):
            return
        rm_files = messagebox.askyesno(
            tr_log("刪除隔離檔案？"),
            tr_log(f"是否一併刪除該模型在 bin/custom_asr/{target.slug()}/ 下的隔離環境與下載檔以釋放空間？"),
            parent=self,
        )
        delete_custom_asr_model(mid, remove_files=rm_files)
        self._clear_form()
        self._reload_list()
        self._notify_parent()
        self._append_log(tr_log(f"[已移除] 已刪除「{target.name}」{'（含隔離資料夾）' if rm_files else ''}。"))

    def _on_close(self, _event: object = None) -> None:
        if self._installing:
            if not messagebox.askyesno(tr_log("安裝進行中"), tr_log("模型仍在下載／安裝中，確定要中止並關閉視窗嗎？"), parent=self):
                return
            self._cancel_event.set()
        elif self._is_dirty():
            from ui_theme import ask_unsaved_changes_three_way

            ans = ask_unsaved_changes_three_way(self)
            if ans is None:
                return
            if ans is True and not self._save_only():
                return
        self.destroy()

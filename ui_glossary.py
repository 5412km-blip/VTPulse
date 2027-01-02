"""ui_glossary.py - Whisper 專名詞庫管理視窗"""



from __future__ import annotations



import copy
from i18n import (
    canonicalize_builtin_glossary_terms,
    canonicalize_builtin_name,
    canonicalize_builtin_path,
    localize_builtin_glossary_terms,
    localize_builtin_name,
    localize_builtin_path,
    t,
    to_canonical_zh,
    tr_log,
    tr_text,
)
import tkinter as tk
from ui_theme import enable_drag_multi_select



from models import (

    GLOSSARY_SCOPE_DAILY,

    GLOSSARY_SCOPE_KEY_TO_LABEL,

    GLOSSARY_SCOPE_LABEL_TO_KEY,

    GLOSSARY_SCOPE_SHORT_LABEL,

    VOD_GROUP_PALETTE,

    VOD_GROUP_SEP,

    _pick_contrast_fg,

    format_vod_group_key,

    resolve_glossary_scope,

    resolve_vod_group_color,

    split_vod_group_key,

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

from ui_tags_groups import (

    _FolderTreeDragHelper,

    is_group_descendant_or_self,

    move_group_subtree,

    remap_group_subtree_paths,

)



class WhisperGlossaryDialog(tk.Toplevel):

    """獨立分群組的 Whisper 專有名詞詞庫管理視窗（支援多層資料夾樹狀結構、半透明拖曳排序／放入／拉出、透明顯色與快速改色）"""



    _TOP_LEVEL_LABEL = "（無，設為頂層資料夾）"



    def __init__(self, app: "ClipperApp") -> None:

        super().__init__(app)

        self.app = app

        self.title(tr_text("📖 Whisper 專有名詞詞庫（多層資料夾樹狀管理）"))

        sw = self.winfo_screenwidth()

        sh = self.winfo_screenheight()

        dw = min(max(780, int(sw * 0.56)), max(680, sw - 60))

        dh = min(max(620, int(sh * 0.74)), max(540, sh - 80))

        dx = max(10, (sw - dw) // 2)

        dy = max(10, (sh - dh) // 2)

        self.geometry(f"{dw}x{dh}+{dx}+{dy}")

        self.minsize(660, 540)

        self.transient(app)



        self._selected_idx: Optional[int] = None

        self._drag_helper: Optional[_FolderTreeDragHelper] = None

        self._default_bg = self.cget("bg")

        self.name_var = tk.StringVar()

        self.parent_var = tk.StringVar(value=t("glossary.top_level"))

        self.scope_lbl_var = tk.StringVar(value=tr_text(GLOSSARY_SCOPE_KEY_TO_LABEL[GLOSSARY_SCOPE_DAILY]))

        self.match_hint_var = tk.StringVar()

        self.enabled_var = tk.BooleanVar(value=True)

        self.color_var = tk.StringVar(value="")  # 預設透明顯色

        self._default_drag_hint = t("glossary.tree_hint")

        self.drag_hint_var = tk.StringVar(value=self._default_drag_hint)

        self._undo_stack: List[List[dict[str, Any]]] = []
        self._loading_form: bool = False
        self._restoring_sel: bool = False
        self._form_snapshot: Optional[tuple[str, str, str, str, bool, str, str]] = None

        self._build_ui()
        for _v in (self.name_var, self.parent_var, self.scope_lbl_var, self.match_hint_var, self.enabled_var, self.color_var):
            _v.trace_add("write", self._update_apply_btn_state)
        self.terms_text.edit_modified(False)
        self.terms_text.bind("<<Modified>>", self._on_terms_modified)
        self._reset_form_snapshot()

        self._refresh_list()

        self.bind("<Escape>", self._request_close)
        self.protocol("WM_DELETE_WINDOW", self._request_close)



    def _build_ui(self) -> None:

        top_opt = ttk.Frame(self)

        top_opt.pack(fill="x", padx=12, pady=(8, 2))

        ttk.Checkbutton(

            top_opt,

            text="🤖 讀取詞庫前先由 AI 確認需要載入哪些詞庫（依影片標題／主播／遊戲自動挑庫，防止其他主播或遊戲詞庫誤觸亂改）",

            variable=self.app.glossary_ai_select_var,

            command=self.app._save_config,

        ).pack(anchor="w")

        ttk.Label(

            self,

            text="建議分門別類：🌐 日常詞庫（總是載入）、👤 個人主播名詞庫、🎮 遊戲名詞庫、🏷️ 企劃主題詞庫；關閉 AI 或無 API Key 時會自動以本機關鍵字規則比對。",

            foreground="#555",

            font=("Microsoft JhengHei UI", 8),

            wraplength=740,

        ).pack(anchor="w", padx=12, pady=(0, 4))



        list_frame = ttk.LabelFrame(

            self,

            text="詞庫資料夾階層（可展開／收合｜拖曳放入母資料夾、拉出或調整同層順位）",

        )

        list_frame.pack(fill="both", expand=True, padx=12, pady=4)



        tree_wrap = ttk.Frame(list_frame)

        tree_wrap.pack(fill="both", expand=True, padx=6, pady=(6, 4))



        cols = ("enabled", "scope", "count", "preview")

        self.tree = ttk.Treeview(tree_wrap, columns=cols, show="tree headings", height=8, selectmode="extended")
        enable_drag_multi_select(self.tree, exclude_drag=lambda ev: self.tree.identify_region(ev.x, ev.y) == "tree")

        self.tree.heading("#0", text="資料夾名稱（樹狀階層）")

        self.tree.heading("enabled", text="啟用")

        self.tree.heading("scope", text="類型")

        self.tree.heading("count", text="詞彙數")

        self.tree.heading("preview", text="專有名詞預覽")

        self.tree.column("#0", width=200, anchor="w")

        self.tree.column("enabled", width=44, anchor="center", stretch=False)

        self.tree.column("scope", width=72, anchor="center", stretch=False)

        self.tree.column("count", width=56, anchor="center", stretch=False)

        self.tree.column("preview", width=310, anchor="w")



        sb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview)

        self.tree.configure(yscrollcommand=sb.set)

        self.tree.pack(side="left", fill="both", expand=True)

        sb.pack(side="right", fill="y")



        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        self.tree.bind("<Button-3>", self._on_right_click)

        self.tree.bind("<F2>", lambda _e: (self._quick_rename_selected(), "break")[1])

        self.tree.bind("<Double-1>", lambda _e: self._toggle_selected_enabled())

        self.tree.bind("<space>", lambda _e: (self._toggle_selected_enabled(), "break")[1])

        self.tree.bind("<Delete>", lambda _e: (self._delete_selected(), "break")[1])

        self.tree.bind("<BackSpace>", lambda _e: (self._delete_selected(), "break")[1])

        self.tree.bind("<Control-a>", lambda _e: (self._select_all_items(), "break")[1])

        self.tree.bind("<Control-A>", lambda _e: (self._select_all_items(), "break")[1])

        self.tree.bind("<Alt-Up>", lambda _e: (self._move_selected(-1), "break")[1])

        self.tree.bind("<Alt-Down>", lambda _e: (self._move_selected(1), "break")[1])

        self.bind("<Control-z>", self._undo_glossary)

        self.bind("<Control-Z>", self._undo_glossary)



        self._drag_helper = _FolderTreeDragHelper(

            owner=self,

            tree=self.tree,

            get_groups=lambda: self.app.whisper_glossary_groups,

            on_drop=self._apply_drag_drop,

            hint_var=self.drag_hint_var,

            default_hint=self._default_drag_hint,

        )



        order_bar = ttk.Frame(list_frame)

        order_bar.pack(fill="x", padx=6, pady=(0, 2))

        ttk.Button(order_bar, text="▲ 同層上移", command=lambda: self._move_selected(-1)).pack(side="left", padx=(0, 4))

        ttk.Button(order_bar, text="▼ 同層下移", command=lambda: self._move_selected(1)).pack(side="left", padx=(0, 4))

        ttk.Button(order_bar, text="↖ 拉出上一層", command=self._outdent_selected).pack(side="left", padx=(0, 4))

        ttk.Button(order_bar, text="⤒ 移至頂層", command=self._move_selected_top).pack(side="left", padx=(0, 8))



        ttk.Label(

            list_frame,

            textvariable=self.drag_hint_var,

            foreground="#1d4ed8",

            font=("Microsoft JhengHei UI", 8),

        ).pack(anchor="w", padx=8, pady=(0, 5))



        edit_frame = ttk.LabelFrame(self, text="新增或編輯詞庫資料夾")

        edit_frame.pack(fill="x", padx=12, pady=4)



        r1 = ttk.Frame(edit_frame)

        r1.pack(fill="x", padx=8, pady=(6, 4))

        ttk.Label(r1, text="名稱：").pack(side="left")

        ttk.Entry(r1, textvariable=self.name_var, width=16).pack(side="left", padx=(4, 8))

        ttk.Label(r1, text="母資料夾：").pack(side="left")

        self.parent_cb = ttk.Combobox(

            r1,

            textvariable=self.parent_var,

            state="readonly",

            width=18,

        )

        self.parent_cb.pack(side="left", padx=(4, 8))

        ttk.Checkbutton(r1, text="啟用", variable=self.enabled_var).pack(side="left", padx=(0, 8))

        self.color_preview = tk.Label(r1, text="透明", width=5, relief="groove", bd=1)
        setattr(self.color_preview, "_vtp_keep_colors", True)
        setattr(self.color_preview, "_vtp_i18n_skip", True)

        self.color_preview.pack(side="left", padx=(0, 4))

        ttk.Button(r1, text="🎨 選色", command=self._pick_custom_color).pack(side="left", padx=(0, 4))

        ttk.Button(r1, text="✕ 透明", command=lambda: self._set_color("")).pack(side="left")



        r_scope = ttk.Frame(edit_frame)

        r_scope.pack(fill="x", padx=8, pady=(0, 4))

        ttk.Label(r_scope, text="詞庫類型：").pack(side="left")

        ttk.Combobox(

            r_scope,

            textvariable=self.scope_lbl_var,

            values=list(GLOSSARY_SCOPE_LABEL_TO_KEY.keys()),

            state="readonly",

            width=30,

        ).pack(side="left", padx=(4, 10))

        ttk.Label(r_scope, text="適用對象／關鍵字(選填)：").pack(side="left")

        ttk.Entry(r_scope, textvariable=self.match_hint_var).pack(side="left", fill="x", expand=True, padx=(4, 0))



        pal_row = ttk.Frame(edit_frame)

        pal_row.pack(fill="x", padx=8, pady=(0, 4))

        ttk.Label(pal_row, text="快速選色（預設透明不著色）：").pack(side="left", padx=(0, 4))

        self._color_swatch_buttons: List[tk.Button] = []

        for _cname, hex_c in VOD_GROUP_PALETTE:

            sw_btn = tk.Button(

                pal_row,

                text="  ",

                width=2,

                bg=hex_c,

                activebackground=hex_c,

                relief="solid",

                bd=1,

                cursor="hand2",

                command=lambda c=hex_c: self._set_color(c),

            )

            setattr(sw_btn, "_vtp_keep_colors", True)

            setattr(sw_btn, "_vtp_i18n_skip", True)

            setattr(sw_btn, "_vtp_swatch_color", hex_c)

            sw_btn.pack(side="left", padx=2)

            self._color_swatch_buttons.append(sw_btn)



        pair_row = ttk.Frame(edit_frame)

        pair_row.pack(fill="x", padx=8, pady=(2, 4))

        ttk.Label(pair_row, text="原文").pack(side="left")

        self.quick_src_var = tk.StringVar()

        self.quick_dst_var = tk.StringVar()

        self._quick_lang_map: dict[str, str] = {

            "通用(全部)": "",

            "繁中 (zh-TW)": "zh-TW",

            "簡中 (zh-CN)": "zh-CN",

            "日文 (ja)": "ja",

            "英文 (en)": "en",

            "韓文 (ko)": "ko",

            "粵語 (yue)": "yue",

            "印尼文 (id)": "id",

            "德文 (de)": "de",

            "法文 (fr)": "fr",

        }

        self.quick_lang_var = tk.StringVar(value="英文 (en)")

        src_ent = ttk.Entry(pair_row, textvariable=self.quick_src_var, width=13)

        src_ent.pack(side="left", padx=(4, 6))

        ttk.Label(pair_row, text="翻成").pack(side="left")

        ttk.Combobox(

            pair_row,

            textvariable=self.quick_lang_var,

            values=list(self._quick_lang_map.keys()),

            state="readonly",

            width=12,

        ).pack(side="left", padx=(4, 6))

        ttk.Label(pair_row, text="譯文（選填）").pack(side="left")

        dst_ent = ttk.Entry(pair_row, textvariable=self.quick_dst_var, width=14)

        dst_ent.pack(side="left", padx=(4, 6))

        ttk.Button(pair_row, text="＋ 加入", command=self._append_quick_pair).pack(side="left")

        src_ent.bind("<Return>", lambda _e: self._append_quick_pair())

        dst_ent.bind("<Return>", lambda _e: self._append_quick_pair())



        ttk.Label(edit_frame, text="已加入的專有名詞（也可直接手動編輯，以逗號或換行分隔）：").pack(

            anchor="w", padx=8, pady=(0, 2)

        )

        self.terms_text = scrolledtext.ScrolledText(edit_frame, height=4, font=("Microsoft JhengHei UI", 9))

        self.terms_text.pack(fill="x", padx=8, pady=(0, 6))



        btn_row = ttk.Frame(edit_frame)

        btn_row.pack(fill="x", padx=8, pady=(0, 8))

        ttk.Button(btn_row, text="＋ 新增資料夾", command=self._add_group).pack(side="left", padx=(0, 6))

        self.apply_btn = ttk.Button(btn_row, text="✓ 套用修改至選中資料夾", command=self._update_selected, state="disabled")
        self.apply_btn.pack(side="left", padx=(0, 6))

        ttk.Button(btn_row, text="刪除選中資料夾", command=self._delete_selected).pack(side="right")



        close_bar = ttk.Frame(self)

        close_bar.pack(fill="x", padx=12, pady=(4, 10))

        self.prompt_preview_var = tk.StringVar()

        ttk.Label(close_bar, textvariable=self.prompt_preview_var, foreground="#555", font=("Microsoft JhengHei UI", 8)).pack(

            side="left"

        )

        ttk.Button(close_bar, text="完成並關閉", command=self._request_close).pack(side="right")

        self._set_color("")



    def _select_all_items(self) -> None:

        all_iids: List[str] = []

        def _walk(node: str) -> None:

            for ch in self.tree.get_children(node):

                if ch.isdigit():

                    all_iids.append(ch)

                _walk(ch)

        _walk("")

        self.tree.selection_set(all_iids)



    def _append_quick_pair(self) -> None:

        src = self.quick_src_var.get().strip()

        dst = self.quick_dst_var.get().strip()

        if not src:

            return

        lang_tag = self._quick_lang_map.get(to_canonical_zh(self.quick_lang_var.get()), "")

        if dst:

            entry = f"{src}[{lang_tag}]={dst}" if lang_tag else f"{src}={dst}"

        else:

            entry = src

        cur = self.terms_text.get("1.0", "end-1c").strip()

        new_txt = f"{cur}, {entry}" if cur else entry

        self.terms_text.delete("1.0", "end")

        self.terms_text.insert("1.0", new_txt)

        self.quick_src_var.set("")

        self.quick_dst_var.set("")



    def _split_terms(self, raw: str) -> List[str]:

        s = (raw or "").replace("\r", "\n").replace("，", ",").replace("、", ",").replace("\n", ",")

        return [t.strip() for t in s.split(",") if t.strip()]



    def _set_color(self, hex_c: str) -> None:

        c = (hex_c or "").strip()

        self.color_var.set(c)

        if c:

            self.color_preview.configure(
                text=tr_text("預覽"),
                bg=c,
                fg=_pick_contrast_fg(c),
                relief="solid",
                bd=1,
            )

        else:

            from ui_theme import get_theme_palette

            pal = get_theme_palette()
            self.color_preview.configure(
                text=tr_text("透明"),
                bg=pal.get("card_alt", self._default_bg),
                fg=pal.get("muted", "#374151"),
                relief="groove",
                bd=1,
            )

    def refresh_theme(self) -> None:
        if not self.winfo_exists():
            return
        self._set_color(self.color_var.get())
        for btn in getattr(self, "_color_swatch_buttons", []):
            hex_c = getattr(btn, "_vtp_swatch_color", "")
            if hex_c and btn.winfo_exists():
                btn.configure(bg=hex_c, activebackground=hex_c, relief="solid", bd=1)

    def refresh_i18n(self) -> None:
        if self.winfo_exists():
            self._default_drag_hint = t("glossary.tree_hint")
            self.drag_hint_var.set(self._default_drag_hint)
            self._set_color(self.color_var.get())
            self._refresh_list(select_idx=self._selected_idx)
            if self._selected_idx is not None and 0 <= self._selected_idx < len(self.app.whisper_glossary_groups):
                g = self.app.whisper_glossary_groups[self._selected_idx]
                g_name = str(g.get("name", "")).strip()
                g_parent = str(g.get("parent", "")).strip()
                sc = resolve_glossary_scope(g, self.app.whisper_glossary_groups)
                self._loading_form = True
                try:
                    self.name_var.set(localize_builtin_name("glossary_group", g_name))
                    self.parent_var.set(
                        localize_builtin_path("glossary_group", g_parent) if g_parent else t("glossary.top_level")
                    )
                    self.scope_lbl_var.set(
                        tr_text(GLOSSARY_SCOPE_KEY_TO_LABEL.get(sc, GLOSSARY_SCOPE_KEY_TO_LABEL[GLOSSARY_SCOPE_DAILY]))
                    )
                    self.terms_text.delete("1.0", "end")
                    self.terms_text.insert("1.0", localize_builtin_glossary_terms(str(g.get("terms", ""))))
                finally:
                    self._loading_form = False
                self._reset_form_snapshot()



    def _pick_custom_color(self) -> None:

        init_c = self.color_var.get().strip() or "#dbeafe"

        chosen = colorchooser.askcolor(color=init_c, title="選擇詞庫資料夾顏色", parent=self)

        if chosen and chosen[1]:

            self._set_color(str(chosen[1]))



    def _refresh_parent_choices(self, exclude_path: str = "") -> None:

        top_lbl = t("glossary.top_level")
        prev_canon = self._get_selected_parent_value()
        opts = [top_lbl]
        canon_keys: List[str] = []

        for g in self.app.whisper_glossary_groups:

            k = format_vod_group_key(g)

            if not k:

                continue

            if exclude_path and is_group_descendant_or_self(k, exclude_path):

                continue

            if k not in canon_keys:

                canon_keys.append(k)
                opts.append(localize_builtin_path("glossary_group", k))

        self.parent_cb._vtp_i18n_skip = True
        self.parent_cb.configure(values=opts)

        if prev_canon and prev_canon in canon_keys:
            self.parent_var.set(localize_builtin_path("glossary_group", prev_canon))
        elif self.parent_var.get() not in opts:

            self.parent_var.set(top_lbl)



    def _get_selected_parent_value(self) -> str:

        raw = self.parent_var.get().strip()

        if not raw or raw in (self._TOP_LEVEL_LABEL, t("glossary.top_level")):
            return ""
        return canonicalize_builtin_path("glossary_group", raw)



    def _refresh_list(self, select_idx: Optional[int] = None) -> None:

        open_state: dict[str, bool] = {}

        def _collect_open(node: str) -> None:

            for ch in self.tree.get_children(node):

                if ch.isdigit() and int(ch) < len(self.app.whisper_glossary_groups):

                    open_state[format_vod_group_key(self.app.whisper_glossary_groups[int(ch)])] = bool(self.tree.item(ch, "open"))

                _collect_open(ch)

        _collect_open("")



        for item in self.tree.get_children():

            self.tree.delete(item)



        total_enabled_terms = 0

        key_to_iid: dict[str, str] = {}

        remaining = list(enumerate(self.app.whisper_glossary_groups))

        max_rounds = len(remaining) + 2



        def _insert_one(idx: int, g: dict[str, Any], parent_iid: str) -> None:

            nonlocal total_enabled_terms

            gname = str(g.get("name", "")).strip()

            gkey = format_vod_group_key(g)

            bg = resolve_vod_group_color(gkey, self.app.whisper_glossary_groups)

            enabled = bool(g.get("enabled", True))

            raw_terms_str = str(g.get("terms", ""))
            disp_terms_str = localize_builtin_glossary_terms(raw_terms_str)
            terms = self._split_terms(disp_terms_str)

            if enabled:

                total_enabled_terms += len(terms)

            tags: tuple[str, ...] = ()

            if not enabled:

                tag = f"wg_off_{idx}"

                self.tree.tag_configure(tag, background="#f3f4f6", foreground="#6b7280")

                tags = (tag,)

            elif bg:

                tag = f"wg_{idx}"

                self.tree.tag_configure(tag, background=bg, foreground=_pick_contrast_fg(bg))

                tags = (tag,)

            preview = "、".join(terms[:10]) + ("…" if len(terms) > 10 else "")

            sc = resolve_glossary_scope(g, self.app.whisper_glossary_groups)

            sc_short = tr_text(GLOSSARY_SCOPE_SHORT_LABEL.get(sc, "🌐 日常"))

            iid = str(idx)

            self.tree.insert(

                parent_iid,

                "end",

                iid=iid,

                text=f"📁 {localize_builtin_name('glossary_group', gname)}",

                values=("☑" if enabled else "☐", sc_short, t("glossary.term_count", count=len(terms)), preview or t("glossary.empty_preview")),

                tags=tags,

                open=open_state.get(gkey, True),

            )

            key_to_iid[gkey] = iid



        for _ in range(max_rounds):

            if not remaining:

                break

            next_rem: List[tuple[int, dict[str, Any]]] = []

            progressed = False

            for idx, g in remaining:

                if not str(g.get("name", "")).strip():

                    continue

                parent = str(g.get("parent", "")).strip()

                if parent and parent not in key_to_iid:

                    next_rem.append((idx, g))

                    continue

                _insert_one(idx, g, key_to_iid.get(parent, ""))

                progressed = True

            if not progressed:

                for idx, g in next_rem:

                    if str(g.get("name", "")).strip():

                        _insert_one(idx, g, "")

                break

            remaining = next_rem



        self._refresh_parent_choices()

        self.prompt_preview_var.set(tr_text(f"目前共啟用 {total_enabled_terms} 個自訂專有名詞（將自動與本場主播名合併餵給 Whisper）"))

        if select_idx is not None and 0 <= select_idx < len(self.app.whisper_glossary_groups):

            iid = str(select_idx)

            if self.tree.exists(iid):

                self.tree.selection_set(iid)

                self.tree.focus(iid)

                self.tree.see(iid)

                self._selected_idx = select_idx



    def _capture_form_snapshot(self) -> tuple[str, str, str, str, bool, str, str]:
        return (
            self.name_var.get().strip(),
            self._get_selected_parent_value(),
            self.scope_lbl_var.get().strip(),
            self.match_hint_var.get().strip(),
            bool(self.enabled_var.get()),
            self.color_var.get().strip(),
            self.terms_text.get("1.0", "end-1c").strip(),
        )

    def _reset_form_snapshot(self) -> None:
        self._form_snapshot = self._capture_form_snapshot()
        try:
            self.terms_text.edit_modified(False)
        except Exception:
            pass
        self._update_apply_btn_state()

    def _is_form_dirty(self) -> bool:
        if self._loading_form or self._form_snapshot is None:
            return False
        if self._selected_idx is None:
            nm, _p, _sc, mh, _en, _col, trm = self._capture_form_snapshot()
            return bool(nm or mh or trm)
        return self._capture_form_snapshot() != self._form_snapshot

    def _on_terms_modified(self, _event: object = None) -> None:
        try:
            if self.terms_text.edit_modified():
                self.terms_text.edit_modified(False)
        except Exception:
            pass
        self._update_apply_btn_state()

    def _update_apply_btn_state(self, *_args: object) -> None:
        if self._loading_form:
            return
        if hasattr(self, "apply_btn") and self.apply_btn.winfo_exists():
            can_apply = (self._selected_idx is not None) and (self._form_snapshot is not None) and (self._capture_form_snapshot() != self._form_snapshot)
            self.apply_btn.configure(state="normal" if can_apply else "disabled")

    def _on_select(self, _event: object = None) -> None:
        if self._restoring_sel:
            return

        sel = self.tree.selection()
        target_idx = int(sel[0]) if (sel and sel[0].isdigit()) else None
        if target_idx == self._selected_idx:
            return
        if self._selected_idx is not None and self._is_form_dirty():
            from ui_theme import ask_unsaved_changes_three_way

            ans = ask_unsaved_changes_three_way(self)
            if ans is None:
                self._restoring_sel = True
                try:
                    old_iid = str(self._selected_idx)
                    if self.tree.exists(old_iid):
                        self.tree.selection_set(old_iid)
                        self.tree.focus(old_iid)
                finally:
                    self._restoring_sel = False
                return
            if ans is True:
                if not self._update_selected():
                    self._restoring_sel = True
                    try:
                        old_iid = str(self._selected_idx)
                        if self.tree.exists(old_iid):
                            self.tree.selection_set(old_iid)
                            self.tree.focus(old_iid)
                    finally:
                        self._restoring_sel = False
                    return

        if target_idx is None:

            self._selected_idx = None

            self._refresh_parent_choices()
            self._reset_form_snapshot()

            return

        if 0 <= target_idx < len(self.app.whisper_glossary_groups):

            self._selected_idx = target_idx

            g = self.app.whisper_glossary_groups[target_idx]

            g_name = str(g.get("name", "")).strip()

            g_parent = str(g.get("parent", "")).strip()

            self._loading_form = True
            try:
                self._refresh_parent_choices(exclude_path=format_vod_group_key(g))

                self.name_var.set(localize_builtin_name("glossary_group", g_name))

                self.parent_var.set(
                    localize_builtin_path("glossary_group", g_parent) if g_parent else t("glossary.top_level")
                )

                sc = resolve_glossary_scope(g, self.app.whisper_glossary_groups)

                self.scope_lbl_var.set(tr_text(GLOSSARY_SCOPE_KEY_TO_LABEL.get(sc, GLOSSARY_SCOPE_KEY_TO_LABEL[GLOSSARY_SCOPE_DAILY])))

                self.match_hint_var.set(str(g.get("match_hint", "")).strip())

                self.enabled_var.set(bool(g.get("enabled", True)))

                self._set_color(str(g.get("color", "")).strip())

                self.terms_text.delete("1.0", "end")

                self.terms_text.insert("1.0", localize_builtin_glossary_terms(str(g.get("terms", ""))))
            finally:
                self._loading_form = False
            self._reset_form_snapshot()



    # ---------- 右鍵快速改色／透明與拖曳搬移 ----------

    def _quick_apply_color(self, idx: int, hex_c: str) -> None:

        if not (0 <= idx < len(self.app.whisper_glossary_groups)):

            return

        self._push_undo()

        self.app.whisper_glossary_groups[idx]["color"] = (hex_c or "").strip()

        if self._selected_idx == idx:

            self._set_color(hex_c)

        self.app._save_config()

        self._refresh_list(select_idx=idx)



    def _quick_pick_color(self, idx: int) -> None:

        if not (0 <= idx < len(self.app.whisper_glossary_groups)):

            return

        init_c = str(self.app.whisper_glossary_groups[idx].get("color", "")).strip() or "#dbeafe"

        chosen = colorchooser.askcolor(color=init_c, title="變更詞庫資料夾顏色", parent=self)

        if chosen and chosen[1]:

            self._quick_apply_color(idx, str(chosen[1]))



    def _quick_rename_selected(self) -> None:

        if self._selected_idx is not None and 0 <= self._selected_idx < len(self.app.whisper_glossary_groups):

            self._quick_rename_dialog(self._selected_idx)



    def _quick_rename_dialog(self, idx: int) -> None:

        """右鍵或 F2 快速重新命名詞庫資料夾（支援 Ctrl+Z 復原並自動連動子孫路徑）"""

        if not (0 <= idx < len(self.app.whisper_glossary_groups)):

            return

        old_g = self.app.whisper_glossary_groups[idx]

        old_name = str(old_g.get("name", "")).strip()

        old_parent = str(old_g.get("parent", "")).strip()

        old_key = format_vod_group_key(old_g)



        dlg = tk.Toplevel(self)

        dlg.title(tr_text("重新命名詞庫資料夾"))

        dlg.resizable(False, False)

        dlg.transient(self)

        dlg.grab_set()

        box = ttk.Frame(dlg, padding=12)

        box.pack(fill="both", expand=True)

        btn_f = ttk.Frame(box)

        btn_f.pack(side="bottom", fill="x", pady=(10, 0))

        ttk.Label(box, text=f"目前名稱：{old_key}", foreground="#555").pack(anchor="w", pady=(0, 6))

        name_v = tk.StringVar(value=old_name)

        ttk.Label(box, text="新資料夾名稱：").pack(anchor="w")

        ent = ttk.Entry(box, textvariable=name_v, width=34)

        ent.pack(fill="x", pady=(2, 0))



        def _is_dirty() -> bool:

            return name_v.get().strip() != old_name



        def _submit(_e: object = None) -> None:

            if not _is_dirty():

                return

            new_name = name_v.get().strip()

            if not new_name:

                messagebox.showwarning(tr_log("提示"), tr_log("資料夾名稱不可空白。"), parent=dlg)

                return

            if VOD_GROUP_SEP.strip() in new_name:

                messagebox.showwarning(tr_log("提示"), tr_log("名稱請勿包含「/」符號。"), parent=dlg)

                return

            if new_name == old_name:

                dlg.destroy()

                return

            new_key = f"{old_parent}{VOD_GROUP_SEP}{new_name}" if old_parent else new_name

            if any(

                i != idx and format_vod_group_key(g) == new_key

                for i, g in enumerate(self.app.whisper_glossary_groups)

            ):

                messagebox.showwarning(tr_log("提示"), tr_log(f"同層已存在同名資料夾「{new_key}」。"), parent=dlg)

                return

            self._push_undo()

            self.app.whisper_glossary_groups[idx]["name"] = new_name

            remap_group_subtree_paths(self.app.whisper_glossary_groups, old_key, new_key, group_map=None)

            self.app._save_config()

            dlg.destroy()

            self._refresh_list(select_idx=idx)

            self.name_var.set(new_name)



        def _request_close(_e: object = None) -> None:

            if _is_dirty():

                from ui_theme import ask_unsaved_changes_three_way



                ans = ask_unsaved_changes_three_way(dlg)

                if ans is None:

                    return

                if ans is True:

                    _submit()

                    return

            dlg.destroy()



        save_btn = ttk.Button(btn_f, text="✓ 確定改名", command=_submit, style="Primary.TButton", state="disabled")

        save_btn.pack(side="left")

        ttk.Button(btn_f, text="取消", command=_request_close).pack(side="right")



        def _sync_dirty(*_args: object) -> None:

            if save_btn.winfo_exists():

                save_btn.configure(state="normal" if _is_dirty() else "disabled")



        name_v.trace_add("write", _sync_dirty)

        dlg._vtp_save_btn = save_btn  # type: ignore[attr-defined]

        dlg._vtp_is_dirty = _is_dirty  # type: ignore[attr-defined]

        ent.bind("<Return>", _submit)

        dlg.protocol("WM_DELETE_WINDOW", _request_close)

        dlg.bind("<Escape>", _request_close)

        if hasattr(self.app, "_fit_dialog_to_content"):

            self.app._fit_dialog_to_content(dlg, min_w=380, max_w=540, min_h=150, max_h=260)

        ent.focus_set()

        ent.selection_range(0, "end")



    def _quick_add_child_dialog(self, parent_key: str) -> None:

        """右鍵快速於指定母資料夾底下新增詞庫子資料夾（parent_key 為空則新增頂層資料夾）"""

        dlg = tk.Toplevel(self)

        dlg.title(tr_text("新增詞庫子資料夾" if parent_key else "新增頂層詞庫資料夾"))

        dlg.resizable(False, False)

        dlg.transient(self)

        dlg.grab_set()



        box = ttk.Frame(dlg, padding=12)

        box.pack(fill="both", expand=True)

        btn_f = ttk.Frame(box)

        btn_f.pack(side="bottom", fill="x", pady=(8, 0))

        loc_txt = f"母資料夾：{parent_key}" if parent_key else "位置：最頂層"

        ttk.Label(box, text=loc_txt, foreground="#1d4ed8", font=("Microsoft JhengHei UI", 9, "bold")).pack(anchor="w", pady=(0, 6))



        name_v = tk.StringVar()

        terms_v = tk.StringVar()

        hint_v = tk.StringVar()

        # 預設繼承母資料夾的詞庫類型

        init_sc = GLOSSARY_SCOPE_DAILY

        if parent_key:

            pg = next((g for g in self.app.whisper_glossary_groups if format_vod_group_key(g) == parent_key), None)

            if pg is not None:

                init_sc = resolve_glossary_scope(pg, self.app.whisper_glossary_groups)

        scope_v = tk.StringVar(value=tr_text(GLOSSARY_SCOPE_KEY_TO_LABEL.get(init_sc, GLOSSARY_SCOPE_KEY_TO_LABEL[GLOSSARY_SCOPE_DAILY])))

        en_v = tk.BooleanVar(value=True)

        ttk.Label(box, text="資料夾名稱：").pack(anchor="w")

        ent_name = ttk.Entry(box, textvariable=name_v, width=38)

        ent_name.pack(fill="x", pady=(2, 6))

        ttk.Label(box, text="詞庫類型：").pack(anchor="w")

        ttk.Combobox(

            box,

            textvariable=scope_v,

            values=list(GLOSSARY_SCOPE_LABEL_TO_KEY.keys()),

            state="readonly",

            width=36,

        ).pack(fill="x", pady=(2, 6))

        ttk.Label(box, text="適用對象／觸發關鍵字（選填，例：Gawr Gura, 古拉 或 音遊）：").pack(anchor="w")

        ent_hint = ttk.Entry(box, textvariable=hint_v, width=38)

        ent_hint.pack(fill="x", pady=(2, 6))

        ttk.Label(box, text="專有名詞（選填，逗號分隔）：").pack(anchor="w")

        ent_terms = ttk.Entry(box, textvariable=terms_v, width=38)

        ent_terms.pack(fill="x", pady=(2, 6))

        ttk.Checkbutton(box, text="啟用此資料夾", variable=en_v).pack(anchor="w", pady=(0, 8))



        def _submit(_e: object = None) -> None:

            nm = canonicalize_builtin_name("glossary_group", name_v.get().strip())

            if not nm:

                messagebox.showwarning(tr_log("提示"), tr_log("請輸入資料夾名稱。"), parent=dlg)

                return

            if VOD_GROUP_SEP.strip() in nm:

                messagebox.showwarning(tr_log("提示"), tr_log("名稱請勿包含「/」符號。"), parent=dlg)

                return

            new_entry: dict[str, Any] = {

                "name": nm,

                "parent": parent_key,

                "color": "",

                "scope": GLOSSARY_SCOPE_LABEL_TO_KEY.get(to_canonical_zh(scope_v.get()), GLOSSARY_SCOPE_DAILY),

                "match_hint": hint_v.get().strip(),

                "enabled": bool(en_v.get()),

                "terms": canonicalize_builtin_glossary_terms(terms_v.get().strip()),

            }

            new_key = format_vod_group_key(new_entry)

            if any(format_vod_group_key(g) == new_key for g in self.app.whisper_glossary_groups):

                messagebox.showwarning(tr_log("提示"), tr_log(f"已存在同名資料夾「{new_key}」。"), parent=dlg)

                return

            self._push_undo()

            ins_idx = len(self.app.whisper_glossary_groups)

            if parent_key:

                last_fam = -1

                for i, g in enumerate(self.app.whisper_glossary_groups):

                    if is_group_descendant_or_self(format_vod_group_key(g), parent_key):

                        last_fam = i

                if last_fam >= 0:

                    ins_idx = last_fam + 1

            self.app.whisper_glossary_groups.insert(ins_idx, new_entry)

            self.app._save_config()

            dlg.destroy()

            self._refresh_list(select_idx=ins_idx)



        ttk.Button(btn_f, text="＋ 新增", command=_submit).pack(side="left")

        ttk.Button(btn_f, text="取消", command=dlg.destroy).pack(side="right")

        ent_name.bind("<Return>", _submit)

        ent_terms.bind("<Return>", _submit)

        dlg.bind("<Escape>", lambda _e: dlg.destroy())

        if hasattr(self.app, "_fit_dialog_to_content"):

            self.app._fit_dialog_to_content(dlg, min_w=420, max_w=600, min_h=260, max_h=420)

        ent_name.focus_set()



    def _on_right_click(self, event: tk.Event) -> None:

        row = self.tree.identify_row(event.y)

        menu = tk.Menu(self, tearoff=0)

        if not row or not row.isdigit():

            menu.add_command(label=tr_text("＋ 新增頂層資料夾..."), command=lambda: self._quick_add_child_dialog(""))

            try:

                menu.tk_popup(event.x_root, event.y_root)

            finally:

                menu.grab_release()

            return

        idx = int(row)

        if not (0 <= idx < len(self.app.whisper_glossary_groups)):

            return

        self.tree.selection_set(row)

        self._on_select()

        g = self.app.whisper_glossary_groups[idx]

        gname = str(g.get("name", "")).strip()

        gkey = format_vod_group_key(g)

        menu.add_command(

            label=tr_text(f"＋ 在「{gname}」底下新增子資料夾..."),

            command=lambda pk=gkey: self._quick_add_child_dialog(pk),

        )

        menu.add_command(

            label=tr_text(f"✏️ 重新命名「{gname}」..."),

            command=lambda i=idx: self._quick_rename_dialog(i),

        )

        menu.add_separator()

        menu.add_command(

            label=tr_text("☐ 停用此資料夾" if bool(g.get("enabled", True)) else "☑ 啟用此資料夾"),

            command=self._toggle_selected_enabled,

        )

        menu.add_separator()

        menu.add_command(label=tr_text(f"🎨 變更「{gname}」顏色..."), command=lambda i=idx: self._quick_pick_color(i))

        pal_menu = tk.Menu(menu, tearoff=0)

        for cname, hex_c in VOD_GROUP_PALETTE:

            pal_menu.add_command(

                label=f"● {cname} ({hex_c})",

                command=lambda i=idx, c=hex_c: self._quick_apply_color(i, c),

            )

        menu.add_cascade(label=tr_text("🎨 快速著色"), menu=pal_menu)

        menu.add_command(label=tr_text("✕ 恢復透明顯色（跟隨背景）"), command=lambda i=idx: self._quick_apply_color(i, ""))

        menu.add_separator()

        menu.add_command(label=tr_text("↖ 拉出上一層"), command=self._outdent_selected)

        menu.add_command(label=tr_text("⤒ 移至頂層"), command=self._move_selected_top)

        menu.add_separator()

        menu.add_command(label=tr_text("🗑 刪除資料夾"), command=self._delete_selected)

        try:

            menu.tk_popup(event.x_root, event.y_root)

        finally:

            menu.grab_release()



    def _apply_drag_drop(self, src_idx: int, tgt_idx: Optional[int], action: str) -> None:

        self._push_undo()

        ok, new_pos, err = move_group_subtree(

            self.app.whisper_glossary_groups,

            src_idx,

            tgt_idx,

            action,

            group_map=None,

        )

        if not ok:

            if self._undo_stack:

                self._undo_stack.pop()

            if err:

                messagebox.showwarning(tr_log("提示"), err, parent=self)

            return

        self.app._save_config()

        self._refresh_list(select_idx=new_pos)



    def _move_selected(self, delta: int) -> None:

        if self._selected_idx is None or not (0 <= self._selected_idx < len(self.app.whisper_glossary_groups)):

            messagebox.showinfo(tr_log("提示"), tr_log("請先在樹狀清單點選一個要調整順序的資料夾。"), parent=self)

            return

        src_idx = self._selected_idx

        src_parent = str(self.app.whisper_glossary_groups[src_idx].get("parent", "")).strip()

        siblings = [

            i for i, g in enumerate(self.app.whisper_glossary_groups)

            if str(g.get("parent", "")).strip() == src_parent

        ]

        if src_idx not in siblings:

            return

        pos = siblings.index(src_idx)

        target_pos = pos + delta

        if not (0 <= target_pos < len(siblings)):

            return

        self._apply_drag_drop(src_idx, siblings[target_pos], "before" if delta < 0 else "after")



    def _outdent_selected(self) -> None:

        if self._selected_idx is None or not (0 <= self._selected_idx < len(self.app.whisper_glossary_groups)):

            return

        src_idx = self._selected_idx

        cur_parent = str(self.app.whisper_glossary_groups[src_idx].get("parent", "")).strip()

        if not cur_parent:

            return

        grand_parent, _ = split_vod_group_key(cur_parent)

        if not grand_parent:

            p_idx = next(

                (i for i, g in enumerate(self.app.whisper_glossary_groups) if format_vod_group_key(g) == cur_parent),

                None,

            )

            self._apply_drag_drop(src_idx, p_idx, "after" if p_idx is not None else "to_root")

        else:

            gp_idx = next(

                (i for i, g in enumerate(self.app.whisper_glossary_groups) if format_vod_group_key(g) == grand_parent),

                None,

            )

            self._apply_drag_drop(src_idx, gp_idx, "into" if gp_idx is not None else "to_root")



    def _move_selected_top(self) -> None:

        if self._selected_idx is None or not (0 <= self._selected_idx < len(self.app.whisper_glossary_groups)):

            return

        src_idx = self._selected_idx

        if len(self.app.whisper_glossary_groups) > 1 and src_idx != 0:

            self._apply_drag_drop(src_idx, 0, "before")

        else:

            self._apply_drag_drop(src_idx, None, "to_root")



    def _toggle_selected_enabled(self) -> None:

        sel = self.tree.selection()

        if not sel:

            return

        indices = [int(i) for i in sel if i.isdigit() and 0 <= int(i) < len(self.app.whisper_glossary_groups)]

        if not indices:

            return

        if len(indices) == 1:

            g = self.app.whisper_glossary_groups[indices[0]]

            g["enabled"] = not bool(g.get("enabled", True))

        else:

            all_on = all(bool(self.app.whisper_glossary_groups[i].get("enabled", True)) for i in indices)

            for i in indices:

                self.app.whisper_glossary_groups[i]["enabled"] = not all_on

        self.app._save_config()

        self._refresh_list()

        self.tree.selection_set([str(i) for i in indices if self.tree.exists(str(i))])

        self._on_select()



    def _add_group(self) -> bool:

        name = canonicalize_builtin_name("glossary_group", self.name_var.get().strip())

        parent = self._get_selected_parent_value()

        if not name:

            messagebox.showwarning(tr_log("提示"), tr_log("請輸入詞庫資料夾名稱（例如：特別企劃、日語歌回、暗影詩章、HOMO）。"), parent=self)

            return False

        if VOD_GROUP_SEP.strip() in name:

            messagebox.showwarning(tr_log("提示"), tr_log("名稱請勿包含「/」符號，多層結構請使用「母資料夾」下拉選單或滑鼠拖曳。"), parent=self)

            return False

        terms = canonicalize_builtin_glossary_terms(self.terms_text.get("1.0", "end-1c").strip())

        new_entry: dict[str, Any] = {

            "name": name,

            "parent": parent,

            "color": self.color_var.get().strip(),

            "scope": GLOSSARY_SCOPE_LABEL_TO_KEY.get(to_canonical_zh(self.scope_lbl_var.get()), GLOSSARY_SCOPE_DAILY),

            "match_hint": self.match_hint_var.get().strip(),

            "enabled": bool(self.enabled_var.get()),

            "terms": terms,

        }

        new_key = format_vod_group_key(new_entry)

        if any(format_vod_group_key(g) == new_key for g in self.app.whisper_glossary_groups):

            messagebox.showwarning(tr_log("提示"), tr_log(f"已存在同名資料夾「{new_key}」，請點選修改或換個名稱。"), parent=self)

            return False

        self._push_undo()

        ins_idx = len(self.app.whisper_glossary_groups)

        if parent:

            last_fam = -1

            for i, g in enumerate(self.app.whisper_glossary_groups):

                if is_group_descendant_or_self(format_vod_group_key(g), parent):

                    last_fam = i

            if last_fam >= 0:

                ins_idx = last_fam + 1

        self.app.whisper_glossary_groups.insert(ins_idx, new_entry)

        self.app._save_config()

        self._loading_form = True
        try:
            self.name_var.set("")

            self.match_hint_var.set("")

            self.terms_text.delete("1.0", "end")

            self._set_color("")
        finally:
            self._loading_form = False
        self._reset_form_snapshot()

        self._refresh_list(select_idx=ins_idx)
        return True



    def _update_selected(self) -> bool:

        if self._selected_idx is None or not (0 <= self._selected_idx < len(self.app.whisper_glossary_groups)):

            messagebox.showinfo(tr_log("提示"), tr_log("請先在上方樹狀清單點選一個要修改的詞庫資料夾。"), parent=self)

            return False

        name = canonicalize_builtin_name("glossary_group", self.name_var.get().strip())

        new_parent = self._get_selected_parent_value()

        if not name:

            messagebox.showwarning(tr_log("提示"), tr_log("資料夾名稱不可空白。"), parent=self)

            return False

        if VOD_GROUP_SEP.strip() in name:

            messagebox.showwarning(tr_log("提示"), tr_log("名稱請勿包含「/」符號。"), parent=self)

            return False

        old_g = self.app.whisper_glossary_groups[self._selected_idx]

        old_key = format_vod_group_key(old_g)

        if new_parent and is_group_descendant_or_self(new_parent, old_key):

            messagebox.showwarning(tr_log("提示"), tr_log("不能將資料夾放入自己或自己的子資料夾底下。"), parent=self)

            return False

        terms = canonicalize_builtin_glossary_terms(self.terms_text.get("1.0", "end-1c").strip())

        updated: dict[str, Any] = {

            "name": name,

            "parent": new_parent,

            "color": self.color_var.get().strip(),

            "scope": GLOSSARY_SCOPE_LABEL_TO_KEY.get(to_canonical_zh(self.scope_lbl_var.get()), GLOSSARY_SCOPE_DAILY),

            "match_hint": self.match_hint_var.get().strip(),

            "enabled": bool(self.enabled_var.get()),

            "terms": terms,

        }

        new_key = format_vod_group_key(updated)

        if new_key != old_key and any(

            i != self._selected_idx and format_vod_group_key(g) == new_key

            for i, g in enumerate(self.app.whisper_glossary_groups)

        ):

            messagebox.showwarning(tr_log("提示"), tr_log(f"已有其他資料夾使用「{new_key}」。"), parent=self)

            return False

        self._push_undo()

        self.app.whisper_glossary_groups[self._selected_idx] = updated

        if new_key != old_key:

            remap_group_subtree_paths(self.app.whisper_glossary_groups, old_key, new_key, group_map=None)

        self.app._save_config()
        self._reset_form_snapshot()

        self._refresh_list(select_idx=self._selected_idx)
        return True



    def _push_undo(self) -> None:

        self._undo_stack.append(copy.deepcopy(self.app.whisper_glossary_groups))

        if len(self._undo_stack) > 20:

            self._undo_stack = self._undo_stack[-20:]



    def _undo_glossary(self, _event: Optional[tk.Event] = None) -> Optional[str]:

        focused = self.focus_get()

        if focused is not None and focused.winfo_class() in ("Entry", "TEntry", "Text", "TCombobox"):

            return None

        if not self._undo_stack:

            return None

        self.app.whisper_glossary_groups = self._undo_stack.pop()

        self.app._save_config()

        self._refresh_list()

        return "break"



    def _delete_selected(self) -> None:

        sel = self.tree.selection()

        indices = sorted({int(i) for i in sel if i.isdigit() and 0 <= int(i) < len(self.app.whisper_glossary_groups)}, reverse=True)
        selected_ids = {id(self.app.whisper_glossary_groups[i]) for i in indices}

        if not indices:

            return

        if not messagebox.askyesno(tr_log("確認刪除"), tr_log(f"確定要刪除選中的 {len(indices)} 個詞庫資料夾嗎？（子資料夾將往上一層保留，誤刪可按 Ctrl+Z 復原）"), parent=self):

            return

        self._push_undo()

        current_indices = [
            i for i in range(len(self.app.whisper_glossary_groups) - 1, -1, -1)
            if id(self.app.whisper_glossary_groups[i]) in selected_ids
        ]
        for idx in current_indices:

            old_g = self.app.whisper_glossary_groups.pop(idx)

            old_parent = str(old_g.get("parent", "")).strip()

            old_key = format_vod_group_key(old_g)

            old_prefix = old_key + VOD_GROUP_SEP

            new_prefix = (old_parent + VOD_GROUP_SEP) if old_parent else ""

            for g in self.app.whisper_glossary_groups:

                gp = str(g.get("parent", "")).strip()

                if gp == old_key:

                    g["parent"] = old_parent

                elif gp.startswith(old_prefix):

                    g["parent"] = new_prefix + gp[len(old_prefix):]

        self._selected_idx = None

        self._loading_form = True
        try:
            self.name_var.set("")

            self.parent_var.set(self._TOP_LEVEL_LABEL)

            self.terms_text.delete("1.0", "end")

            self._set_color("")
        finally:
            self._loading_form = False
        self._reset_form_snapshot()

        self.app._save_config()

        self._refresh_list()



    def _request_close(self, _event: object = None) -> None:
        if self._is_form_dirty():
            from ui_theme import ask_unsaved_changes_three_way

            ans = ask_unsaved_changes_three_way(self)
            if ans is None:
                return
            if ans is True:
                ok = self._update_selected() if self._selected_idx is not None else self._add_group()
                if not ok:
                    return
        self._on_close()

    def _on_close(self) -> None:

        self.app._glossary_window = None

        self.destroy()


"""ui_event_planner.py - 「📅 企劃與預約排程」獨立工具視窗。

第一階段提供完整「⏰ 預約側錄排程」分頁，並以 ttk.Notebook 預留後續
「🚩 接力企劃」與「🤝 連動多視角企劃」分頁擴充位置。
"""

from __future__ import annotations

from datetime import datetime, timedelta
import os
import threading
import time
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence

from i18n import apply_i18n_to_widget_tree, t
from collab_ui import CollabPlannerMixin
from planner_widgets import (sort_schedule_display_items, format_schedule_display_name,
    PlannerTreeTooltip, PlannerRelayDrag, add_readonly_details, set_readonly_details)
from live_scheduler import (
    EventProject,
    MODE_CHANNEL_WINDOW,
    MODE_WAITING_ROOM,
    PROJECT_TYPE_RELAY,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_ERROR,
    STATUS_EXPIRED,
    STATUS_MONITORING,
    STATUS_PAUSED,
    STATUS_PENDING,
    STATUS_RECORDING,
    STATUS_SKIPPED,
    ScheduledLiveItem,
    extract_urls_from_bulk_text,
    probe_live_schedule_url,
    probe_relay_urls_batch,
)
from ui_theme import (
    bind_tree_standard_shortcuts,
    calculate_centered_geometry,
    create_scrollable_frame,
    enable_drag_multi_select,
    get_screen_work_area,
    style_toplevel_window,
)

if TYPE_CHECKING:
    from converter import ClipperApp


_QUALITY_KEYS = ("best", "1080p", "720p", "480p", "audio_only")
_QUALITY_I18N_MAP = {
    "best": "planner.quality_best",
    "1080p": "planner.quality_1080p",
    "720p": "planner.quality_720p",
    "480p": "planner.quality_480p",
    "audio_only": "planner.quality_audio_only",
}
_STATUS_I18N_MAP = {
    STATUS_PENDING: "planner.status_pending",
    STATUS_MONITORING: "planner.status_monitoring",
    STATUS_RECORDING: "planner.status_recording",
    STATUS_COMPLETED: "planner.status_completed",
    STATUS_EXPIRED: "planner.status_expired",
    STATUS_PAUSED: "planner.status_paused",
    STATUS_SKIPPED: "relay.status_skipped",
    STATUS_CANCELLED: "planner.status_cancelled",
    STATUS_ERROR: "planner.status_error",
}


def _parse_local_datetime(text: str) -> Optional[float]:
    raw = str(text or "").strip()
    if not raw:
        return 0.0
    for fmt in ("%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).timestamp()
        except ValueError:
            continue
    return None


def _fmt_local_ts(ts: float) -> str:
    if not ts or ts <= 0.0:
        return "—"
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "—"


class EventPlannerWindow(CollabPlannerMixin, tk.Toplevel):
    """「📅 企劃與預約排程」獨立視窗（固定底列優先＋分頁架構＋防休眠即時狀態）。"""

    def __init__(self, app: "ClipperApp") -> None:
        super().__init__(app)
        self.app = app
        self._vtp_manual_show = True
        self._probing = False
        self._auto_adding = False
        self._default_start_str = ""
        self._item_ids_by_row: Dict[str, str] = {}
        self._relay_item_ids_by_row: Dict[str, str] = {}
        self._relay_project_id_by_label: Dict[str, str] = {}
        self._selected_relay_project_id: str = ""
        self._relay_syncing_opts = False
        self._quality_label_to_key: Dict[str, str] = {}
        self._schedule_sort_by = "time"
        self._schedule_descending = False

        self.withdraw()
        self.title(t("planner.window_title"))
        try:
            self.transient(app)
        except tk.TclError:
            pass

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Escape>", lambda _e: self._on_close())
        self.refresh_view()
        self._prepare_geometry_and_show()

    def _quality_display_values(self) -> List[str]:
        self._quality_label_to_key = {}
        vals: List[str] = []
        for k in _QUALITY_KEYS:
            lbl = t(_QUALITY_I18N_MAP[k])
            self._quality_label_to_key[lbl] = k
            vals.append(lbl)
        return vals

    def _build_ui(self) -> None:
        # 1. 固定底部動作列（Fixed Footer First）
        self.footer_frame = ttk.Frame(self)
        self.footer_frame.pack(side="bottom", fill="x", padx=12, pady=(6, 10))

        self.refresh_btn = ttk.Button(
            self.footer_frame,
            text=t("planner.btn_refresh"),
            command=self.refresh_view,
        )
        self.refresh_btn.pack(side="left")

        self.close_btn = ttk.Button(
            self.footer_frame,
            text=t("planner.btn_close"),
            command=self._on_close,
        )
        self.close_btn.pack(side="right")

        # 2. 頂部防休眠與僅本機模式提示列
        top_banner = ttk.Frame(self)
        top_banner.pack(side="top", fill="x", padx=12, pady=(10, 4))

        self.local_only_banner = ttk.Label(
            top_banner,
            text=t("planner.local_only_banner"),
            foreground="#b45309",
            justify="left",
            wraplength=760,
        )
        self.status_bar_row = ttk.Frame(top_banner)
        self.status_bar_row.pack(fill="x")

        self.sleep_status_var = tk.StringVar(value="")
        ttk.Label(self.status_bar_row, textvariable=self.sleep_status_var).pack(side="left")

        self.open_settings_btn = ttk.Button(
            self.status_bar_row,
            text=t("planner.btn_adjust_limit"),
            command=self._open_settings,
        )
        self.open_settings_btn.pack(side="right", padx=(8, 0))

        self.pool_status_var = tk.StringVar(value="")
        ttk.Label(self.status_bar_row, textvariable=self.pool_status_var).pack(side="right")

        # 3. 中段分頁容器（預留未來接力／多視角分頁）
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(side="top", fill="both", expand=True, padx=12, pady=(4, 4))

        sched_tab = ttk.Frame(self.notebook)
        self.notebook.add(sched_tab, text=t("planner.tab_schedule"))
        self._build_schedule_tab(sched_tab)

        relay_tab = ttk.Frame(self.notebook)
        self.notebook.add(relay_tab, text=t("relay.tab_title"))
        self._relay_tab = relay_tab
        self._build_relay_tab(relay_tab)
        collab_tab = ttk.Frame(self.notebook)
        self.notebook.add(collab_tab, text=t("collab.tab"))
        self._build_collab_tab(collab_tab)

    def _build_schedule_tab(self, parent: ttk.Frame) -> None:
        scroll_outer, body, canvas, _sb = create_scrollable_frame(parent)
        scroll_outer.pack(fill="both", expand=True)
        self._scroll_canvas = canvas
        self._schedule_body = body

        # 新增預約表單卡片
        form_lf = ttk.LabelFrame(body, text=t("planner.form_section"), padding=(10, 8))
        form_lf.pack(fill="x", padx=4, pady=(4, 8))

        # 模式切換
        mode_row = ttk.Frame(form_lf)
        mode_row.pack(fill="x", pady=(0, 6))
        self.mode_var = tk.StringVar(value=MODE_WAITING_ROOM)
        ttk.Radiobutton(
            mode_row,
            text=t("planner.mode_waiting_room"),
            value=MODE_WAITING_ROOM,
            variable=self.mode_var,
            command=self._on_mode_changed,
        ).pack(side="left", padx=(0, 12))
        ttk.Radiobutton(
            mode_row,
            text=t("planner.mode_channel_window"),
            value=MODE_CHANNEL_WINDOW,
            variable=self.mode_var,
            command=self._on_mode_changed,
        ).pack(side="left")

        # 網址 ＋ 讀取按鈕
        url_row = ttk.Frame(form_lf)
        url_row.pack(fill="x", pady=(0, 6))
        ttk.Label(url_row, text=t("planner.label_url")).pack(side="left")
        self.url_var = tk.StringVar(value="")
        self.url_entry = ttk.Entry(url_row, textvariable=self.url_var)
        self.url_entry.pack(side="left", fill="x", expand=True, padx=(6, 6))
        self.probe_btn = ttk.Button(
            url_row,
            text=t("planner.btn_probe_url"),
            command=self._probe_url_async,
        )
        self.probe_btn.pack(side="right")

        # 標題與頻道（選填，探測可自動填入）
        meta_row = ttk.Frame(form_lf)
        meta_row.pack(fill="x", pady=(0, 6))
        ttk.Label(meta_row, text=t("planner.label_title")).pack(side="left")
        self.title_var = tk.StringVar(value="")
        ttk.Entry(meta_row, textvariable=self.title_var, width=28).pack(side="left", fill="x", expand=True, padx=(6, 10))
        ttk.Label(meta_row, text=t("planner.label_streamer")).pack(side="left")
        self.streamer_var = tk.StringVar(value="")
        ttk.Entry(meta_row, textvariable=self.streamer_var, width=16).pack(side="left", padx=(6, 0))

        # 開播時間 ＋ 快捷偏移 ＋ 結束時間（時間窗）＋ 容錯分鐘
        time_row = ttk.Frame(form_lf)
        time_row.pack(fill="x", pady=(0, 6))
        ttk.Label(time_row, text=t("planner.label_start_time")).pack(side="left")
        default_start = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M")
        self._default_start_str = default_start
        self.start_time_var = tk.StringVar(value=default_start)
        ttk.Entry(time_row, textvariable=self.start_time_var, width=17).pack(side="left", padx=(6, 4))
        for mins, label_key in ((10, "planner.quick_10m"), (30, "planner.quick_30m"), (60, "planner.quick_1h")):
            ttk.Button(
                time_row,
                text=t(label_key),
                width=6,
                command=lambda m=mins: self._offset_start_time(m),
            ).pack(side="left", padx=(0, 3))

        self.window_end_lbl = ttk.Label(time_row, text=t("planner.label_end_time"))
        self.window_end_var = tk.StringVar(value=(datetime.now() + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M"))
        self.window_end_entry = ttk.Entry(time_row, textvariable=self.window_end_var, width=17)

        self.grace_lbl = ttk.Label(time_row, text=t("planner.label_grace_min"))
        self.grace_var = tk.IntVar(value=60)
        self.grace_spin = ttk.Spinbox(time_row, from_=5, to=720, width=5, textvariable=self.grace_var)

        # 畫質 ＋ 從開頭錄製 ＋ 加入按鈕
        opt_row = ttk.Frame(form_lf)
        opt_row.pack(fill="x")
        ttk.Label(opt_row, text=t("planner.label_quality")).pack(side="left")
        q_vals = self._quality_display_values()
        self.quality_var = tk.StringVar(value=q_vals[0])
        self.quality_cb = ttk.Combobox(
            opt_row,
            textvariable=self.quality_var,
            values=q_vals,
            state="readonly",
            width=18,
        )
        self.quality_cb.pack(side="left", padx=(6, 10))
        self.live_from_start_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            opt_row,
            text=t("planner.chk_live_from_start"),
            variable=self.live_from_start_var,
        ).pack(side="left", padx=(0, 8))
        self.add_btn = ttk.Button(
            opt_row,
            text=t("planner.btn_add_schedule"),
            command=self._add_schedule,
        )
        self.add_btn.pack(side="right")

        probe_hint_row = ttk.Frame(form_lf)
        probe_hint_row.pack(fill="x", pady=(4, 0))
        self.probe_hint_var = tk.StringVar(value="")
        self.probe_hint_lbl = ttk.Label(
            probe_hint_row,
            textvariable=self.probe_hint_var,
            style="Muted.TLabel",
            justify="left",
            wraplength=640,
        )
        self.probe_hint_lbl.pack(side="left", fill="x", expand=True)
        self.probe_prog_bar = ttk.Progressbar(probe_hint_row, mode="indeterminate", length=90)

        self._on_mode_changed()

        # 排程清單工具列
        list_lf = ttk.LabelFrame(body, text=t("planner.list_section"), padding=(8, 6))
        list_lf.pack(fill="both", expand=True, padx=4, pady=(0, 4))

        tb = ttk.Frame(list_lf)
        tb.pack(fill="x", pady=(0, 6))
        ttk.Button(tb, text=t("planner.btn_check_now"), command=self._check_selected_now).pack(side="left", padx=(0, 6))
        ttk.Button(tb, text=t("planner.btn_toggle_pause"), command=self._toggle_selected_pause).pack(side="left", padx=(0, 6))
        ttk.Button(tb, text=t("planner.btn_remove"), command=self._remove_selected).pack(side="left", padx=(0, 6))
        ttk.Button(tb, text=t("planner.btn_clear_done"), command=self._clear_finished).pack(side="right")

        tree_wrap = ttk.Frame(list_lf)
        tree_wrap.pack(fill="both", expand=True)
        cols = ("status", "title", "mode", "time", "quality", "note")
        self.tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", height=8, selectmode="extended")
        self._schedule_columns = cols
        self._update_schedule_headings()
        for col, width in (("status",85),("title",340),("mode",75),("time",105),("quality",72),("note",125)):
            self.tree.column(col, width=width, minwidth=48, anchor="w" if col in ("title","note") else "center",
                             stretch=col == "title")
        vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self._scroll_schedule_y)
        hsb = ttk.Scrollbar(tree_wrap, orient="horizontal", command=self._scroll_schedule_x)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0,column=0,sticky="nsew")
        vsb.grid(row=0,column=1,sticky="ns")
        hsb.grid(row=1,column=0,sticky="ew")
        tree_wrap.columnconfigure(0,weight=1)
        tree_wrap.rowconfigure(0,weight=1)
        enable_drag_multi_select(self.tree)
        self._schedule_tip = PlannerTreeTooltip(self.tree, lambda row: self._row_details(self._item_ids_by_row.get(row)))
        self._schedule_detail = add_readonly_details(list_lf)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._update_details(self.tree, self._item_ids_by_row, self._schedule_detail))
        self.tree.bind("<Button-3>", self._on_tree_right_click)
        bind_tree_standard_shortcuts(self.tree, on_delete=self._remove_selected)

    def _update_schedule_headings(self):
        for col in self._schedule_columns:
            arrow = (" ▼" if self._schedule_descending else " ▲") if col == self._schedule_sort_by else ""
            self.tree.heading(col, text=t("planner.col_"+col)+arrow,
                              command=lambda c=col: self._sort_schedule_column(c))

    def _sort_schedule_column(self, col):
        self._schedule_descending = not self._schedule_descending if col == self._schedule_sort_by else False
        self._schedule_sort_by = col
        self.refresh_view()

    def _scroll_schedule_y(self, *args):
        self._schedule_tip.hide()
        self.tree.yview(*args)

    def _scroll_schedule_x(self, *args):
        self._schedule_tip.hide()
        self.tree.xview(*args)

    def _row_details(self, item_id):
        mgr = getattr(self.app, "live_scheduler", None)
        item = mgr.get_item(item_id) if mgr and item_id else None
        if not item:
            return ""
        project = mgr.get_project(item.project_id) if item.project_id else None
        project_text = project.name if project else "—"
        if item.project_type == PROJECT_TYPE_RELAY and item.order_index:
            project_text += " #%02d" % item.order_index
        return "\n".join((
            t("planner_detail.title")+" "+(item.title or "—"),
            t("planner_detail.streamer")+" "+(item.streamer or "—"),
            t("planner_detail.project")+" "+project_text,
            t("planner_detail.url")+" "+item.url,
            t("planner.col_status")+" "+t(_STATUS_I18N_MAP.get(item.status,"planner.status_pending")),
            t("planner.col_note")+" "+(item.last_error or "—"),
        ))

    def _update_details(self, tree, mapping, widget):
        selected = tree.selection()
        text = self._row_details(mapping.get(selected[0])) if selected else ""
        if text:
            # Two visible lines, with the full text available for selection and copying.
            lines = text.splitlines()
            text = "  ｜  ".join(lines[:3]) + "\n" + "  ｜  ".join(lines[3:4])
        set_readonly_details(widget, text or t("planner_detail.empty"))

    def _on_mode_changed(self) -> None:
        is_win = self.mode_var.get() == MODE_CHANNEL_WINDOW
        for w in (self.window_end_lbl, self.window_end_entry, self.grace_lbl, self.grace_spin):
            w.pack_forget()
        if is_win:
            self.window_end_lbl.pack(side="left", padx=(8, 4))
            self.window_end_entry.pack(side="left")
        else:
            self.grace_lbl.pack(side="left", padx=(8, 4))
            self.grace_spin.pack(side="left")

    def _offset_start_time(self, minutes: int) -> None:
        dt = datetime.now() + timedelta(minutes=int(minutes))
        self.start_time_var.set(dt.strftime("%Y-%m-%d %H:%M"))
        if self.mode_var.get() == MODE_CHANNEL_WINDOW:
            self.window_end_var.set((dt + timedelta(hours=3)).strftime("%Y-%m-%d %H:%M"))

    def _apply_probe_result_to_form(self, res: Dict[str, Any]) -> None:
        if res.get("title"):
            self.title_var.set(str(res["title"]))
        if res.get("uploader"):
            self.streamer_var.set(str(res["uploader"]))
        rel_ts = float(res.get("scheduled_start_ts") or res.get("release_timestamp") or 0.0)
        if rel_ts > 0.0:
            try:
                formatted = datetime.fromtimestamp(rel_ts).strftime("%Y-%m-%d %H:%M")
                self.start_time_var.set(formatted)
                self._default_start_str = ""
            except (OSError, OverflowError, ValueError):
                pass
        live_status = str(res.get("live_status") or "").strip().lower()
        if bool(res.get("is_live")):
            self.probe_hint_var.set(t("planner.hint_already_live"))
        elif live_status == "was_live":
            self.probe_hint_var.set(t("planner.hint_already_ended"))
        else:
            self.probe_hint_var.set(t("planner.hint_upcoming_loaded"))

    def _start_probe_prog(self) -> None:
        if hasattr(self, "probe_prog_bar") and self.winfo_exists():
            if not self.probe_prog_bar.winfo_manager():
                self.probe_prog_bar.pack(side="right", padx=(6, 0))
            self.probe_prog_bar.start(12)

    def _stop_probe_prog(self) -> None:
        if hasattr(self, "probe_prog_bar") and self.winfo_exists():
            self.probe_prog_bar.stop()
            if self.probe_prog_bar.winfo_manager():
                self.probe_prog_bar.pack_forget()

    def _probe_url_async(self) -> None:
        if self._probing or self._auto_adding:
            return
        url = self.url_var.get().strip()
        if not url:
            messagebox.showinfo(t("planner.window_title"), t("planner.err_url_required"), parent=self)
            return
        local_only = bool(self.app.local_only_privacy_var.get()) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        if local_only:
            messagebox.showinfo(t("planner.window_title"), t("planner.err_local_only"), parent=self)
            return
        self._probing = True
        self.probe_btn.configure(state="disabled")
        self.probe_hint_var.set(t("planner.hint_probing"))
        self._start_probe_prog()

        def _worker() -> None:
            res = probe_live_schedule_url(url, local_only=local_only)

            def _done() -> None:
                self._probing = False
                if not self.winfo_exists():
                    return
                self._stop_probe_prog()
                self.probe_btn.configure(state="normal")
                if not res.get("ok"):
                    self.probe_hint_var.set("")
                    messagebox.showwarning(
                        t("planner.window_title"),
                        t("planner.err_probe_failed", error=str(res.get("error") or "unknown")),
                        parent=self,
                    )
                    return
                self._apply_probe_result_to_form(res)

            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_worker, name="vtp-planner-probe", daemon=True).start()

    def _commit_schedule_item(
        self,
        *,
        url: str,
        mode: str,
        title: str,
        streamer: str,
        start_ts: float,
        end_ts: float,
        grace_min: int,
        quality_key: str,
        live_from_start: bool,
    ) -> None:
        mgr = getattr(self.app, "live_scheduler", None)
        if mgr is None:
            return
        mgr.add_item(
            url=url,
            mode=mode,
            title=title,
            streamer=streamer,
            scheduled_start_ts=start_ts,
            window_end_ts=end_ts,
            grace_minutes=grace_min,
            quality=quality_key,
            live_from_start=live_from_start,
        )
        self.url_var.set("")
        self.title_var.set("")
        self.streamer_var.set("")
        next_default = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M")
        self._default_start_str = next_default
        self.start_time_var.set(next_default)
        self.refresh_view()

    def _add_schedule(self) -> None:
        if self._auto_adding:
            return
        url = self.url_var.get().strip()
        if not url or not url.lower().startswith(("http://", "https://")):
            messagebox.showwarning(t("planner.window_title"), t("planner.err_url_invalid"), parent=self)
            return
        mode = self.mode_var.get()
        raw_title = self.title_var.get().strip()
        raw_start = self.start_time_var.get().strip()
        local_only = bool(self.app.local_only_privacy_var.get()) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        try:
            grace_min = int(self.grace_var.get())
        except (TypeError, ValueError, tk.TclError):
            grace_min = 60
        quality_key = self._quality_label_to_key.get(self.quality_var.get(), "best")
        live_from_start = bool(self.live_from_start_var.get())

        # 懶人防呆：待機室模式貼上網址後未先點「讀取待機室資訊」就直接加入時，自動背景探測一次補齊欄位
        need_auto_probe = (
            mode == MODE_WAITING_ROOM
            and (not local_only)
            and (not raw_title or (bool(self._default_start_str) and raw_start == self._default_start_str))
        )
        if need_auto_probe:
            self._auto_adding = True
            self.add_btn.configure(state="disabled")
            self.probe_btn.configure(state="disabled")
            self.probe_hint_var.set(t("planner.hint_probing"))
            self._start_probe_prog()

            def _auto_worker() -> None:
                res = probe_live_schedule_url(url, local_only=local_only)

                def _auto_done() -> None:
                    self._auto_adding = False
                    if not self.winfo_exists():
                        return
                    self._stop_probe_prog()
                    self.add_btn.configure(state="normal")
                    self.probe_btn.configure(state="normal")
                    if not res.get("ok"):
                        self.probe_hint_var.set("")
                        messagebox.showwarning(
                            t("planner.window_title"),
                            t("planner.err_probe_failed", error=str(res.get("error") or "unknown")),
                            parent=self,
                        )
                        return
                    self._apply_probe_result_to_form(res)
                    parsed_start = _parse_local_datetime(self.start_time_var.get())
                    if parsed_start is None:
                        parsed_start = float(res.get("scheduled_start_ts") or res.get("release_timestamp") or 0.0)
                    self._commit_schedule_item(
                        url=url,
                        mode=mode,
                        title=self.title_var.get().strip(),
                        streamer=self.streamer_var.get().strip(),
                        start_ts=float(parsed_start or 0.0),
                        end_ts=0.0,
                        grace_min=grace_min,
                        quality_key=quality_key,
                        live_from_start=live_from_start,
                    )

                try:
                    self.after(0, _auto_done)
                except (tk.TclError, RuntimeError):
                    pass

            threading.Thread(target=_auto_worker, name="vtp-planner-auto-add", daemon=True).start()
            return

        start_ts = _parse_local_datetime(raw_start)
        if start_ts is None:
            messagebox.showwarning(t("planner.window_title"), t("planner.err_time_format"), parent=self)
            return
        end_ts = 0.0
        if mode == MODE_CHANNEL_WINDOW:
            parsed_end = _parse_local_datetime(self.window_end_var.get())
            if parsed_end is None or (parsed_end > 0.0 and start_ts > 0.0 and parsed_end <= start_ts):
                messagebox.showwarning(t("planner.window_title"), t("planner.err_end_time_invalid"), parent=self)
                return
            end_ts = parsed_end
        self._commit_schedule_item(
            url=url,
            mode=mode,
            title=raw_title,
            streamer=self.streamer_var.get().strip(),
            start_ts=start_ts,
            end_ts=end_ts,
            grace_min=grace_min,
            quality_key=quality_key,
            live_from_start=live_from_start,
        )

    def _selected_item_ids(self) -> List[str]:
        return [self._item_ids_by_row[row] for row in self.tree.selection() if row in self._item_ids_by_row]

    def _check_selected_now(self) -> None:
        ids = self._selected_item_ids()
        mgr = getattr(self.app, "live_scheduler", None)
        if mgr is None:
            return
        local_only = bool(self.app.local_only_privacy_var.get()) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        if local_only:
            messagebox.showinfo(t("planner.window_title"), t("planner.err_local_only"), parent=self)
            return
        target_ids = ids if ids else [it.id for it in mgr.list_items()]
        if not target_ids:
            return

        def _bg() -> None:
            mgr.tick_once(force_ids=target_ids)
            try:
                self.after(0, self.refresh_view)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_bg, name="vtp-planner-check-now", daemon=True).start()

    def _toggle_selected_pause(self) -> None:
        mgr = getattr(self.app, "live_scheduler", None)
        if mgr is None:
            return
        for item_id in self._selected_item_ids():
            mgr.toggle_pause(item_id)
        self.refresh_view()

    def _remove_selected(self) -> None:
        ids = self._selected_item_ids()
        mgr = getattr(self.app, "live_scheduler", None)
        if mgr is None or not ids:
            return
        mgr.remove_items(ids)
        self.refresh_view()

    def _clear_finished(self) -> None:
        mgr = getattr(self.app, "live_scheduler", None)
        if mgr is None:
            return
        mgr.clear_finished()
        self.refresh_view()

    def _on_tree_right_click(self, event: tk.Event) -> None:
        row = self.tree.identify_row(event.y)
        if row and row not in self.tree.selection():
            self.tree.selection_set(row)
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label=t("planner.btn_check_now"), command=self._check_selected_now)
        menu.add_command(label=t("planner.btn_toggle_pause"), command=self._toggle_selected_pause)
        menu.add_separator()
        menu.add_command(label=t("planner.btn_remove"), command=self._remove_selected)
        menu.add_command(label=t("planner.btn_clear_done"), command=self._clear_finished)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _open_settings(self) -> None:
        if hasattr(self.app, "open_settings_dialog"):
            self.app.open_settings_dialog()

    def refresh_view(self) -> None:
        if not self.winfo_exists():
            return
        local_only = bool(self.app.local_only_privacy_var.get()) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        if local_only:
            if not self.local_only_banner.winfo_ismapped():
                self.local_only_banner.pack(side="top", fill="x", pady=(0, 4), before=self.status_bar_row)
        else:
            self.local_only_banner.pack_forget()

        mgr = getattr(self.app, "live_scheduler", None)
        sleep_on = bool(mgr is not None and mgr.sleep_inhibitor.active)
        self.sleep_status_var.set(t("planner.sleep_active") if sleep_on else t("planner.sleep_idle"))

        active_cnt = len(self.app._active_live_records_snapshot()) if hasattr(self.app, "_active_live_records_snapshot") else 0
        limit_cnt = int(getattr(self.app, "MAX_CONCURRENT_LIVE_RECORDS", 3) or 3)
        self.pool_status_var.set(t("planner.pool_status", active=active_cnt, limit=limit_cnt))

        selected_ids = set(self._selected_item_ids())
        self._schedule_tip.hide()
        self._update_schedule_headings()
        for child in self.tree.get_children():
            self.tree.delete(child)
        self._item_ids_by_row.clear()
        projects = mgr.list_projects() if mgr is not None else []
        proj_name_map = {p.id: p.name for p in projects}
        handoff_ids = mgr.get_handoff_watch_ids() if mgr is not None else set()
        items: List[ScheduledLiveItem] = mgr.list_items() if mgr is not None else []
        for it in sort_schedule_display_items(items, self._schedule_sort_by, self._schedule_descending):
            if it.id in handoff_ids and it.status in (STATUS_PENDING, STATUS_MONITORING):
                st_lbl = t("relay.status_handoff_watch")
            else:
                st_lbl = t(_STATUS_I18N_MAP.get(it.status, "planner.status_pending"))
            disp_name = format_schedule_display_name(it)
            mode_lbl = t("planner.mode_short_window" if it.mode == MODE_CHANNEL_WINDOW else "planner.mode_short_waiting")
            if it.mode == MODE_CHANNEL_WINDOW:
                time_txt = f"{_fmt_local_ts(it.scheduled_start_ts)} ~ {_fmt_local_ts(it.window_end_ts)}"
            else:
                time_txt = _fmt_local_ts(it.scheduled_start_ts)
            q_lbl = t("planner_detail.quality_"+it.quality)
            note_txt = it.last_error or (_fmt_local_ts(it.last_checked_ts) if it.last_checked_ts > 0 else "—")
            rid = self.tree.insert("", "end", values=(st_lbl, disp_name, mode_lbl, time_txt, q_lbl, note_txt))
            self._item_ids_by_row[rid] = it.id
            if it.id in selected_ids:
                self.tree.selection_add(rid)
        self._update_details(self.tree, self._item_ids_by_row, self._schedule_detail)

        self._refresh_relay_tab(limit_cnt=limit_cnt, handoff_ids=handoff_ids)
        self._collab_refresh()

    def _build_relay_tab(self, parent: ttk.Frame) -> None:
        scroll_outer, body, _canvas, _sb = create_scrollable_frame(parent)
        scroll_outer.pack(fill="both", expand=True)
        self._relay_body = body

        # 並發上限 < 2 防呆提醒橫幅
        self.relay_cap_warn_frame = ttk.Frame(body)
        self.relay_cap_warn_lbl = ttk.Label(
            self.relay_cap_warn_frame,
            text=t("relay.cap_warn_banner"),
            foreground="#b45309",
            justify="left",
            wraplength=640,
        )
        self.relay_cap_warn_lbl.pack(side="left", fill="x", expand=True)
        ttk.Button(
            self.relay_cap_warn_frame,
            text=t("planner.btn_adjust_limit"),
            command=self._open_settings,
        ).pack(side="right", padx=(8, 0))

        # 1. 企劃管理列
        proj_lf = ttk.LabelFrame(body, text=t("relay.project_section"), padding=(10, 8))
        proj_lf.pack(fill="x", padx=4, pady=(4, 8))
        self._relay_proj_lf = proj_lf

        p_row1 = ttk.Frame(proj_lf)
        p_row1.pack(fill="x", pady=(0, 6))
        ttk.Label(p_row1, text=t("relay.label_select_project")).pack(side="left")
        self.relay_proj_var = tk.StringVar(value="")
        self.relay_proj_cb = ttk.Combobox(
            p_row1,
            textvariable=self.relay_proj_var,
            values=[],
            state="readonly",
            width=26,
        )
        self.relay_proj_cb.pack(side="left", fill="x", expand=True, padx=(6, 8))
        self.relay_proj_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_relay_project_selected())

        ttk.Button(p_row1, text=t("relay.btn_new_project"), command=self._create_relay_project).pack(side="left", padx=(0, 4))
        ttk.Button(p_row1, text=t("relay.btn_rename_project"), command=self._rename_relay_project).pack(side="left", padx=(0, 4))
        self.relay_toggle_btn = ttk.Button(
            p_row1,
            text=t("relay.btn_pause_project"),
            command=self._toggle_relay_project_enabled,
        )
        self.relay_toggle_btn.pack(side="left", padx=(0, 4))
        ttk.Button(p_row1, text=t("relay.btn_delete_project"), command=self._delete_relay_project).pack(side="left")

        p_row2 = ttk.Frame(proj_lf)
        p_row2.pack(fill="x", pady=(0, 4))
        ttk.Label(p_row2, text=t("relay.label_default_quality")).pack(side="left")
        q_vals = self._quality_display_values()
        self.relay_quality_var = tk.StringVar(value=q_vals[0])
        self.relay_quality_cb = ttk.Combobox(
            p_row2,
            textvariable=self.relay_quality_var,
            values=q_vals,
            state="readonly",
            width=18,
        )
        self.relay_quality_cb.pack(side="left", padx=(6, 10))
        self.relay_quality_cb.bind("<<ComboboxSelected>>", lambda _e: self._save_relay_project_opts())

        self.relay_from_start_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            p_row2,
            text=t("planner.chk_live_from_start"),
            variable=self.relay_from_start_var,
            command=self._save_relay_project_opts,
        ).pack(side="left", padx=(0, 10))

        self.relay_auto_group_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            p_row2,
            text=t("relay.chk_auto_group"),
            variable=self.relay_auto_group_var,
            command=self._save_relay_project_opts,
        ).pack(side="left")

        self.relay_progress_var = tk.StringVar(value=t("relay.progress_empty"))
        ttk.Label(proj_lf, textvariable=self.relay_progress_var, style="Muted.TLabel").pack(anchor="w", pady=(2, 0))

        # 2. 棒次清單區
        legs_lf = ttk.LabelFrame(body, text=t("relay.legs_section"), padding=(8, 6))
        legs_lf.pack(fill="both", expand=True, padx=4, pady=(0, 4))

        l_tb = ttk.Frame(legs_lf)
        l_tb.pack(fill="x", pady=(0, 6))
        self.relay_bulk_btn = ttk.Button(
            l_tb,
            text=t("relay.btn_bulk_import"),
            command=self._open_relay_bulk_import,
        )
        self.relay_bulk_btn.pack(side="left", padx=(0, 6))
        ttk.Button(l_tb, text=t("relay.btn_sort_by_time"), command=self._sort_relay_legs_by_time).pack(side="left", padx=(0, 4))
        ttk.Button(l_tb, text=t("planner.btn_check_now"), command=self._check_selected_relay_now).pack(side="left", padx=(0, 4))
        ttk.Button(l_tb, text=t("relay.btn_skip_leg"), command=self._skip_selected_relay_leg).pack(side="left", padx=(0, 4))
        ttk.Button(l_tb, text=t("planner.btn_remove"), command=self._remove_selected_relay_legs).pack(side="right")

        tree_wrap = ttk.Frame(legs_lf)
        tree_wrap.pack(fill="both", expand=True)
        cols = ("leg", "status", "title", "time", "quality", "note")
        self.relay_tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", height=9, selectmode="extended")
        self.relay_tree.heading("leg", text=t("relay.col_leg"))
        self.relay_tree.heading("status", text=t("planner.col_status"))
        self.relay_tree.heading("title", text=t("relay.col_streamer_title"))
        self.relay_tree.heading("time", text=t("planner.col_time"))
        self.relay_tree.heading("quality", text=t("planner.col_quality"))
        self.relay_tree.heading("note", text=t("planner.col_note"))
        for col, width in (("leg",52),("status",85),("title",320),("time",105),("quality",72),("note",125)):
            self.relay_tree.column(col, width=width, minwidth=48,
                                   anchor="w" if col in ("title","note") else "center", stretch=col=="title")
        rvsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self._scroll_relay_y)
        rhsb = ttk.Scrollbar(tree_wrap, orient="horizontal", command=self._scroll_relay_x)
        self.relay_tree.configure(yscrollcommand=rvsb.set, xscrollcommand=rhsb.set)
        self.relay_tree.grid(row=0,column=0,sticky="nsew")
        rvsb.grid(row=0,column=1,sticky="ns")
        rhsb.grid(row=1,column=0,sticky="ew")
        tree_wrap.columnconfigure(0,weight=1)
        tree_wrap.rowconfigure(0,weight=1)
        self._relay_tip = PlannerTreeTooltip(self.relay_tree, lambda row: self._row_details(self._relay_item_ids_by_row.get(row)))
        enable_drag_multi_select(
            self.relay_tree,
            exclude_drag=lambda ev: self.relay_tree.identify_column(ev.x) == "#1",
        )
        self._relay_drag = PlannerRelayDrag(self.relay_tree,
            lambda: [self._relay_item_ids_by_row[r] for r in self.relay_tree.get_children()],
            self._commit_relay_drag)
        self._relay_detail = add_readonly_details(legs_lf)
        self.relay_tree.bind("<<TreeviewSelect>>", lambda e: self._update_details(
            self.relay_tree, self._relay_item_ids_by_row, self._relay_detail))
        self.relay_tree.bind("<MouseWheel>", self._hide_relay_tip, add="+")
        self.relay_tree.bind("<Button-4>", self._hide_relay_tip, add="+")
        self.relay_tree.bind("<Button-5>", self._hide_relay_tip, add="+")
        self.relay_tree.bind("<Button-3>", self._on_relay_tree_right_click)
        bind_tree_standard_shortcuts(self.relay_tree, on_delete=self._remove_selected_relay_legs)

    def _current_relay_project(self) -> Optional[EventProject]:
        mgr = getattr(self.app, "live_scheduler", None)
        if mgr is None or not self._selected_relay_project_id:
            return None
        return mgr.get_project(self._selected_relay_project_id)

    def _on_relay_project_selected(self) -> None:
        lbl = self.relay_proj_var.get()
        pid = self._relay_project_id_by_label.get(lbl, "")
        if pid:
            self._selected_relay_project_id = pid
        self.refresh_view()

    def _create_relay_project(self) -> None:
        mgr = getattr(self.app, "live_scheduler", None)
        if mgr is None:
            return
        name = simpledialog.askstring(
            t("relay.new_project_title"),
            t("relay.new_project_prompt"),
            parent=self,
        )
        if not name or not name.strip():
            return
        proj = mgr.create_project(
            name.strip(),
            project_type=PROJECT_TYPE_RELAY,
            default_quality=self._quality_label_to_key.get(self.relay_quality_var.get(), "best"),
            live_from_start=bool(self.relay_from_start_var.get()),
            auto_group=bool(self.relay_auto_group_var.get()),
        )
        self._selected_relay_project_id = proj.id
        self.refresh_view()

    def _rename_relay_project(self) -> None:
        proj = self._current_relay_project()
        mgr = getattr(self.app, "live_scheduler", None)
        if proj is None or mgr is None:
            return
        new_name = simpledialog.askstring(
            t("relay.rename_project_title"),
            t("relay.rename_project_prompt"),
            initialvalue=proj.name,
            parent=self,
        )
        if not new_name or not new_name.strip():
            return
        mgr.rename_project(proj.id, new_name.strip())
        self.refresh_view()

    def _toggle_relay_project_enabled(self) -> None:
        proj = self._current_relay_project()
        mgr = getattr(self.app, "live_scheduler", None)
        if proj is None or mgr is None:
            return
        mgr.set_project_enabled(proj.id, not proj.enabled)
        self.refresh_view()

    def _delete_relay_project(self) -> None:
        proj = self._current_relay_project()
        mgr = getattr(self.app, "live_scheduler", None)
        if proj is None or mgr is None:
            return
        if not messagebox.askyesno(
            t("relay.delete_project_title"),
            t("relay.delete_project_confirm", name=proj.name),
            parent=self,
        ):
            return
        mgr.delete_project(proj.id)
        self._selected_relay_project_id = ""
        self.refresh_view()

    def _save_relay_project_opts(self) -> None:
        if self._relay_syncing_opts:
            return
        proj = self._current_relay_project()
        mgr = getattr(self.app, "live_scheduler", None)
        if proj is None or mgr is None:
            return
        q_key = self._quality_label_to_key.get(self.relay_quality_var.get(), "best")
        mgr.update_project(
            proj.id,
            default_quality=q_key,
            live_from_start=bool(self.relay_from_start_var.get()),
            auto_group=bool(self.relay_auto_group_var.get()),
        )
        self.refresh_view()

    def _open_relay_bulk_import(self) -> Optional["RelayBulkImportDialog"]:
        proj = self._current_relay_project()
        mgr = getattr(self.app, "live_scheduler", None)
        if mgr is None:
            return None
        if proj is None:
            messagebox.showinfo(t("relay.tab_title"), t("relay.err_select_or_create_project"), parent=self)
            return None
        return RelayBulkImportDialog(self.app, self, proj.id)

    def _selected_relay_item_ids(self) -> List[str]:
        return [self._relay_item_ids_by_row[r] for r in self.relay_tree.selection() if r in self._relay_item_ids_by_row]

    def _scroll_relay_x(self, *args):
        self._relay_tip.hide()
        self.relay_tree.xview(*args)

    def _scroll_relay_y(self, *args):
        self._relay_tip.hide()
        self.relay_tree.yview(*args)

    def _hide_relay_tip(self, event=None):
        self._relay_tip.hide()

    def _commit_relay_drag(self, ids):
        proj = self._current_relay_project()
        if proj and self.app.live_scheduler.reorder_relay_legs(proj.id, ids):
            self.refresh_view()

    def _move_relay_leg(self, delta: int) -> None:
        proj = self._current_relay_project()
        mgr = getattr(self.app, "live_scheduler", None)
        sel_ids = self._selected_relay_item_ids()
        if proj is None or mgr is None or len(sel_ids) != 1:
            return
        items = mgr.list_project_items(proj.id)
        ids = [it.id for it in items]
        target_id = sel_ids[0]
        if target_id not in ids:
            return
        idx = ids.index(target_id)
        new_idx = idx + int(delta)
        if not (0 <= new_idx < len(ids)):
            return
        ids[idx], ids[new_idx] = ids[new_idx], ids[idx]
        mgr.reorder_relay_legs(proj.id, ids)
        self.refresh_view()

    def _sort_relay_legs_by_time(self) -> None:
        proj = self._current_relay_project()
        mgr = getattr(self.app, "live_scheduler", None)
        if proj is None or mgr is None:
            return
        mgr.sort_project_relay_legs(proj.id)
        self.refresh_view()

    def _check_selected_relay_now(self) -> None:
        proj = self._current_relay_project()
        mgr = getattr(self.app, "live_scheduler", None)
        if proj is None or mgr is None:
            return
        local_only = bool(self.app.local_only_privacy_var.get()) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        if local_only:
            messagebox.showinfo(t("planner.window_title"), t("planner.err_local_only"), parent=self)
            return
        sel = self._selected_relay_item_ids()
        target_ids = sel if sel else [it.id for it in mgr.list_project_items(proj.id)]
        if not target_ids:
            return

        def _bg() -> None:
            mgr.tick_once(force_ids=target_ids)
            try:
                self.after(0, self.refresh_view)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_bg, name="vtp-relay-check-now", daemon=True).start()

    def _skip_selected_relay_leg(self) -> None:
        mgr = getattr(self.app, "live_scheduler", None)
        sel = self._selected_relay_item_ids()
        if mgr is None or not sel:
            return
        for iid in sel:
            mgr.skip_relay_leg(iid)
        self.refresh_view()

    def _remove_selected_relay_legs(self) -> None:
        proj = self._current_relay_project()
        mgr = getattr(self.app, "live_scheduler", None)
        sel = self._selected_relay_item_ids()
        if mgr is None or not sel:
            return
        mgr.remove_items(sel)
        if proj is not None:
            remaining = [it.id for it in mgr.list_project_items(proj.id)]
            if remaining:
                mgr.reorder_relay_legs(proj.id, remaining)
        self.refresh_view()

    def _on_relay_tree_right_click(self, event: tk.Event) -> None:
        row = self.relay_tree.identify_row(event.y)
        if row and row not in self.relay_tree.selection():
            self.relay_tree.selection_set(row)
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label=t("relay.btn_bulk_import"), command=self._open_relay_bulk_import)
        menu.add_command(label=t("relay.btn_sort_by_time"), command=self._sort_relay_legs_by_time)
        menu.add_separator()
        menu.add_command(label=t("planner.btn_check_now"), command=self._check_selected_relay_now)
        menu.add_command(label=t("relay.btn_skip_leg"), command=self._skip_selected_relay_leg)
        menu.add_separator()
        menu.add_command(label=t("planner.btn_remove"), command=self._remove_selected_relay_legs)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _refresh_relay_tab(self, *, limit_cnt: int, handoff_ids: Any) -> None:
        if not hasattr(self, "relay_tree") or not self.relay_tree.winfo_exists():
            return
        if limit_cnt < 2:
            if not self.relay_cap_warn_frame.winfo_ismapped():
                self.relay_cap_warn_frame.pack(side="top", fill="x", padx=4, pady=(4, 4), before=self._relay_proj_lf)
        else:
            self.relay_cap_warn_frame.pack_forget()

        mgr = getattr(self.app, "live_scheduler", None)
        projects = mgr.list_projects(PROJECT_TYPE_RELAY) if mgr is not None else []
        self._relay_project_id_by_label = {}
        labels: List[str] = []
        for p in projects:
            st_tag = "" if p.enabled else f" ({t('planner.status_paused')})"
            lbl = f"{p.name}{st_tag}"
            self._relay_project_id_by_label[lbl] = p.id
            labels.append(lbl)
        self.relay_proj_cb.configure(values=labels)

        if projects:
            valid_ids = {p.id for p in projects}
            if self._selected_relay_project_id not in valid_ids:
                self._selected_relay_project_id = projects[0].id
            cur_proj = next(p for p in projects if p.id == self._selected_relay_project_id)
            cur_lbl = next(l for l, pid in self._relay_project_id_by_label.items() if pid == cur_proj.id)
            self.relay_proj_var.set(cur_lbl)
            self.relay_toggle_btn.configure(
                text=t("relay.btn_pause_project" if cur_proj.enabled else "relay.btn_resume_project")
            )
            self._relay_syncing_opts = True
            try:
                q_lbl = t(_QUALITY_I18N_MAP.get(cur_proj.default_quality, "planner.quality_best"))
                self.relay_quality_var.set(q_lbl)
                self.relay_from_start_var.set(bool(cur_proj.live_from_start))
                self.relay_auto_group_var.set(bool(cur_proj.auto_group))
            finally:
                self._relay_syncing_opts = False
            legs = mgr.list_project_items(cur_proj.id) if mgr is not None else []
        else:
            self._selected_relay_project_id = ""
            self.relay_proj_var.set("")
            self.relay_toggle_btn.configure(text=t("relay.btn_pause_project"))
            legs = []

        selected_ids = set(self._selected_relay_item_ids())
        self._relay_tip.hide()
        self._relay_drag.cancel()
        for child in self.relay_tree.get_children():
            self.relay_tree.delete(child)
        self._relay_item_ids_by_row.clear()

        total_legs = len(legs)
        rec_leg_nums: List[int] = []
        handoff_leg_nums: List[int] = []
        done_cnt = 0
        for idx, it in enumerate(legs, start=1):
            leg_no = it.order_index if it.order_index > 0 else idx
            if it.status == STATUS_RECORDING:
                rec_leg_nums.append(leg_no)
            if it.id in handoff_ids and it.status in (STATUS_PENDING, STATUS_MONITORING):
                handoff_leg_nums.append(leg_no)
                st_lbl = t("relay.status_handoff_watch")
            else:
                st_lbl = t(_STATUS_I18N_MAP.get(it.status, "planner.status_pending"))
            if it.status in (STATUS_COMPLETED, STATUS_SKIPPED):
                done_cnt += 1
            disp = f"{it.streamer} — {it.title}" if (it.streamer and it.title) else (it.title or it.streamer or it.url)
            q_lbl = t("planner_detail.quality_"+it.quality)
            note_txt = it.last_error or (_fmt_local_ts(it.last_checked_ts) if it.last_checked_ts > 0 else "—")
            rid = self.relay_tree.insert(
                "",
                "end",
                values=(f"#{leg_no:02d}", st_lbl, disp, _fmt_local_ts(it.scheduled_start_ts), q_lbl, note_txt),
            )
            self._relay_item_ids_by_row[rid] = it.id
            if it.id in selected_ids:
                self.relay_tree.selection_add(rid)
        self._update_details(self.relay_tree, self._relay_item_ids_by_row, self._relay_detail)

        if total_legs == 0:
            self.relay_progress_var.set(t("relay.progress_empty"))
        elif rec_leg_nums:
            rec_str = ", ".join(f"#{n:02d}" for n in rec_leg_nums)
            if handoff_leg_nums:
                ho_str = ", ".join(f"#{n:02d}" for n in handoff_leg_nums)
                self.relay_progress_var.set(
                    t("relay.progress_recording_handoff", rec=rec_str, total=total_legs, handoff=ho_str)
                )
            else:
                self.relay_progress_var.set(t("relay.progress_recording_only", rec=rec_str, total=total_legs))
        else:
            self.relay_progress_var.set(t("relay.progress_summary", done=done_cnt, total=total_legs))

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

            req_w = min(max(860, self.footer_frame.winfo_reqwidth() + 40), max_w)
            req_h = min(600, max_h)
            parent_bounds = None
            if self.app.winfo_exists() and self.app.winfo_viewable():
                parent_bounds = (
                    self.app.winfo_rootx(),
                    self.app.winfo_rooty(),
                    self.app.winfo_width(),
                    self.app.winfo_height(),
                )
            width, height, x, y = calculate_centered_geometry(req_w, req_h, work_area, parent_bounds)
            width = min(width, max_w)
            height = min(height, max_h)
            self.minsize(min(620, width), min(420, height))
            self.geometry(f"{width}x{height}+{x}+{y}")
            self._vtp_prepared = True
        except Exception:
            pass
        try:
            self.deiconify()
            self.lift()
            self.focus_set()
        except tk.TclError:
            pass

    def _on_close(self) -> None:
        self._schedule_tip.hide()
        self._relay_tip.hide()
        self._relay_drag.cancel()
        if getattr(self.app, "_event_planner_window", None) is self:
            self.app._event_planner_window = None
        if self.winfo_exists():
            self.destroy()


class RelayBulkImportDialog(tk.Toplevel):
    """接力企劃批次貼入待機室網址視窗（固定底列優先＋多行捲動輸入＋背景批次探測排序）。"""

    def __init__(self, app: "ClipperApp", planner: EventPlannerWindow, project_id: str) -> None:
        super().__init__(planner)
        self.app = app
        self.planner = planner
        self.project_id = project_id
        self._vtp_manual_show = True
        self._running = False
        self._cancel_evt = threading.Event()

        self.withdraw()
        self.title(t("relay.bulk_title"))
        try:
            self.transient(planner)
        except tk.TclError:
            pass

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<Escape>", lambda _e: self._on_close())
        self._prepare_geometry_and_show()

    def _build_ui(self) -> None:
        # 固定底列優先
        self.footer_frame = ttk.Frame(self)
        self.footer_frame.pack(side="bottom", fill="x", padx=12, pady=(6, 12))

        self.probe_add_btn = ttk.Button(
            self.footer_frame,
            text=t("relay.bulk_btn_probe_add"),
            command=self._probe_and_add,
        )
        self.probe_add_btn.pack(side="left")

        self.direct_add_btn = ttk.Button(
            self.footer_frame,
            text=t("relay.bulk_btn_direct_add"),
            command=self._direct_add,
        )
        self.direct_add_btn.pack(side="left", padx=(8, 0))

        self.cancel_btn = ttk.Button(
            self.footer_frame,
            text=t("planner.btn_close"),
            command=self._on_close,
        )
        self.cancel_btn.pack(side="right")

        # 頂部說明與進度
        body = ttk.Frame(self)
        body.pack(side="top", fill="both", expand=True, padx=12, pady=(10, 4))

        ttk.Label(
            body,
            text=t("relay.bulk_hint"),
            justify="left",
            wraplength=580,
        ).pack(anchor="w", pady=(0, 6))

        txt_wrap = ttk.Frame(body)
        txt_wrap.pack(fill="both", expand=True)
        self.text_box = tk.Text(txt_wrap, width=68, height=12, wrap="word")
        sb = ttk.Scrollbar(txt_wrap, orient="vertical", command=self.text_box.yview)
        self.text_box.configure(yscrollcommand=sb.set)
        self.text_box.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        bulk_prog_row = ttk.Frame(body)
        bulk_prog_row.pack(fill="x", pady=(6, 0))
        self.status_var = tk.StringVar(value="")
        ttk.Label(bulk_prog_row, textvariable=self.status_var, style="Muted.TLabel").pack(side="left", anchor="w", fill="x", expand=True)
        self.bulk_prog_var = tk.DoubleVar(value=0.0)
        self.bulk_prog_bar = ttk.Progressbar(
            bulk_prog_row,
            variable=self.bulk_prog_var,
            maximum=100.0,
            length=140,
            mode="determinate",
        )

    def _extract_urls(self) -> List[str]:
        raw = self.text_box.get("1.0", "end")
        return extract_urls_from_bulk_text(raw)

    def _direct_add(self) -> None:
        if self._running:
            return
        urls = self._extract_urls()
        if not urls:
            messagebox.showinfo(t("relay.bulk_title"), t("relay.bulk_err_no_urls"), parent=self)
            return
        mgr = getattr(self.app, "live_scheduler", None)
        if mgr is not None:
            mgr.add_relay_legs(self.project_id, [{"url": u} for u in urls], sort_by_schedule=False)
        self.planner.refresh_view()
        self._on_close()

    def _probe_and_add(self) -> None:
        if self._running:
            return
        urls = self._extract_urls()
        if not urls:
            messagebox.showinfo(t("relay.bulk_title"), t("relay.bulk_err_no_urls"), parent=self)
            return
        local_only = bool(self.app.local_only_privacy_var.get()) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        if local_only:
            messagebox.showinfo(t("relay.bulk_title"), t("planner.err_local_only"), parent=self)
            return

        self._running = True
        self._cancel_evt.clear()
        self.probe_add_btn.configure(state="disabled")
        self.direct_add_btn.configure(state="disabled")
        self.status_var.set(t("relay.bulk_probing", cur=0, total=len(urls)))
        if hasattr(self, "bulk_prog_bar"):
            self.bulk_prog_var.set(0.0)
            if not self.bulk_prog_bar.winfo_manager():
                self.bulk_prog_bar.pack(side="right", padx=(8, 0))

        def _on_prog(cur: int, total: int, _u: str) -> None:
            pct = min(100.0, (float(cur) / float(max(1, total))) * 100.0)
            def _upd(c: int = cur, tot: int = total, pv: float = pct) -> None:
                if not self.winfo_exists():
                    return
                self.status_var.set(t("relay.bulk_probing", cur=c, total=tot))
                if hasattr(self, "bulk_prog_var"):
                    self.bulk_prog_var.set(pv)

            try:
                self.after(0, _upd)
            except (tk.TclError, RuntimeError):
                pass

        def _worker() -> None:
            rows = probe_relay_urls_batch(
                urls,
                local_only=local_only,
                progress_cb=_on_prog,
                cancel_event=self._cancel_evt,
            )

            def _done() -> None:
                self._running = False
                if not self.winfo_exists():
                    return
                if hasattr(self, "bulk_prog_bar"):
                    self.bulk_prog_var.set(100.0 if not self._cancel_evt.is_set() else 0.0)
                    if self.bulk_prog_bar.winfo_manager():
                        self.bulk_prog_bar.pack_forget()
                self.probe_add_btn.configure(state="normal")
                self.direct_add_btn.configure(state="normal")
                if self._cancel_evt.is_set():
                    return
                mgr = getattr(self.app, "live_scheduler", None)
                if mgr is not None and rows:
                    mgr.add_relay_legs(self.project_id, rows, sort_by_schedule=True)
                self.planner.refresh_view()
                self._on_close()

            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_worker, name="vtp-relay-bulk-probe", daemon=True).start()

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
            max_w = max(320, int((wr - wl) * 0.92))
            max_h = max(240, int((wb - wt) * 0.88))
            req_w = min(max(640, self.footer_frame.winfo_reqwidth() + 40), max_w)
            req_h = min(440, max_h)
            parent_bounds = None
            if self.planner.winfo_exists() and self.planner.winfo_viewable():
                parent_bounds = (
                    self.planner.winfo_rootx(),
                    self.planner.winfo_rooty(),
                    self.planner.winfo_width(),
                    self.planner.winfo_height(),
                )
            width, height, x, y = calculate_centered_geometry(req_w, req_h, work_area, parent_bounds)
            width = min(width, max_w)
            height = min(height, max_h)
            self.minsize(min(480, width), min(320, height))
            self.geometry(f"{width}x{height}+{x}+{y}")
            self._vtp_prepared = True
        except Exception:
            pass
        try:
            self.deiconify()
            self.lift()
            self.focus_set()
        except tk.TclError:
            pass

    def _on_close(self) -> None:
        self._cancel_evt.set()
        if self.winfo_exists():
            self.destroy()

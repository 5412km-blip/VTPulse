"""Collaboration tab for the event planner."""
import os
from pathlib import Path
import subprocess
import threading
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from i18n import t
from live_scheduler import (PROJECT_TYPE_COLLAB, compute_collab_member_offset,
    extract_urls_from_bulk_text, probe_relay_urls_batch, resolve_collab_output_dir,
    ensure_collab_dir, write_collab_manifest)
from ui_theme import (
    bind_tree_standard_shortcuts,
    center_window_on_parent,
    create_scrollable_frame,
    enable_drag_multi_select,
)


def parse_collab_time(value):
    parts = str(value).strip().split(":")
    if not 1 <= len(parts) <= 3:
        raise ValueError()
    nums = [float(p) for p in parts]
    if any(n < 0 for n in nums) or any(n >= 60 for n in nums[1:]):
        raise ValueError()
    return sum(n * 60 ** i for i, n in enumerate(reversed(nums)))


def format_collab_time(value):
    if value is None:
        return "—"
    sign = "-" if value < 0 else ""
    n = int(abs(value))
    return "%s%02d:%02d:%02d" % (sign, n // 3600, n // 60 % 60, n % 60)


class CollabPlannerMixin:
    def _build_collab_tab(self, parent):
        self._collab_id = ""
        self._collab_rows = {}
        self._collab_busy = False
        self._collab_token = None
        outer, body, _, _ = create_scrollable_frame(parent)
        outer.pack(fill="both", expand=True)
        bar = ttk.Frame(body, padding=6)
        bar.pack(fill="x")
        self._collab_var = tk.StringVar()
        self._collab_combo = ttk.Combobox(bar, textvariable=self._collab_var, state="readonly")
        self._collab_combo.pack(side="left", fill="x", expand=True)
        self._collab_combo.bind("<<ComboboxSelected>>", self._collab_select)
        for key, action in (("new", self._collab_new), ("rename", self._collab_rename), ("delete", self._collab_delete)):
            ttk.Button(bar, text=t("collab."+key), command=action).pack(side="left", padx=2)
        row = ttk.Frame(body, padding=6)
        row.pack(fill="x")
        self._collab_path = tk.StringVar()
        ttk.Label(row, textvariable=self._collab_path, wraplength=360).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text=t("collab.folder"), command=self._collab_open).pack(side="left")
        ttk.Label(row, text=t("collab.padding")).pack(side="left", padx=4)
        self._collab_padding = tk.StringVar(value="15")
        spin = ttk.Spinbox(row, from_=0, to=120, width=4, textvariable=self._collab_padding,
                           command=self._collab_save_padding)
        spin.pack(side="left")
        spin.bind("<FocusOut>", lambda e: self._collab_save_padding())
        self._collab_warn = ttk.Frame(body)
        ttk.Label(self._collab_warn, text=t("collab.limit"), foreground="#b45309", wraplength=480).pack(side="left", expand=True)
        ttk.Button(self._collab_warn, text=t("planner.btn_adjust_limit"), command=self._open_settings).pack(side="right")
        box = ttk.LabelFrame(body, text=t("collab.members"), padding=6)
        box.pack(fill="both", expand=True, padx=4, pady=4)
        tools = ttk.Frame(box)
        tools.pack(fill="x")
        actions = (("bulk", self._collab_bulk), ("anchor", self._collab_anchor),
                   ("strategy", self._collab_strategy), ("quality", self._collab_quality),
                   ("remove", self._collab_remove), ("auto", self._collab_auto),
                   ("manual", self._collab_manual), ("record", self._collab_record),
                   ("media", self._collab_media))
        for i, (key, action) in enumerate(actions):
            ttk.Button(tools, text=t("collab."+key), command=action).grid(row=i//3, column=i%3, sticky="ew", padx=2, pady=2)
            tools.columnconfigure(i%3, weight=1)
        cols = ("role", "title", "strategy", "quality", "sync", "offset", "status")
        self._collab_tree = ttk.Treeview(box, columns=cols, show="headings", height=6, selectmode="extended")
        for col in cols:
            self._collab_tree.heading(col, text=t("collab.col_"+col))
            self._collab_tree.column(col, width=140 if col == "title" else 90, minwidth=60, stretch=True)
        self._collab_tree.pack(fill="both", expand=True)
        enable_drag_multi_select(self._collab_tree)
        bind_tree_standard_shortcuts(self._collab_tree, on_delete=self._collab_remove)
        self._collab_tree.bind("<Button-3>", lambda e: self._collab_menu(e, actions))
        ranges = ttk.LabelFrame(body, text=t("collab.ranges"), padding=6)
        ranges.pack(fill="both", expand=True, padx=4, pady=4)
        self._range_tree = ttk.Treeview(
            ranges,
            columns=("idx", "start", "end", "title"),
            show="headings",
            height=3,
            selectmode="extended",
        )
        for col in ("idx","start","end","title"):
            self._range_tree.heading(col, text="#" if col == "idx" else t("collab.col_"+col))
            self._range_tree.column(col, width=120)
        self._range_tree.pack(fill="x")
        enable_drag_multi_select(self._range_tree)
        bind_tree_standard_shortcuts(self._range_tree, on_delete=self._collab_remove_range)
        self._range_tree.bind("<Button-3>", self._collab_range_menu)
        row = ttk.Frame(ranges)
        row.pack(fill="x")
        for key, action in (("import",self._collab_import),("add",self._collab_add_range),("remove",self._collab_remove_range)):
            ttk.Button(row, text=t("collab."+key), command=action).pack(side="left", padx=2)
        row = ttk.Frame(ranges)
        row.pack(fill="x", pady=4)
        for key, action in (("download",self._collab_download),("cancel",self._collab_cancel),("export",self._collab_export)):
            ttk.Button(row, text=t("collab."+key), command=action).pack(side="left", padx=2)
        status_row = ttk.Frame(ranges)
        status_row.pack(fill="x", pady=(2, 0))
        self._collab_status = tk.StringVar()
        ttk.Label(status_row, textvariable=self._collab_status, wraplength=540).pack(side="left", anchor="w", fill="x", expand=True)
        self._collab_prog_var = tk.DoubleVar(value=0.0)
        self._collab_prog_indet = False
        self._collab_prog = ttk.Progressbar(status_row, variable=self._collab_prog_var, maximum=100.0, length=110, mode="determinate")

    def _collab_menu(self, event, actions):
        row = self._collab_tree.identify_row(event.y)
        if row and row not in self._collab_tree.selection():
            self._collab_tree.selection_set(row)
        menu = tk.Menu(self, tearoff=False)
        for key, action in actions:
            menu.add_command(label=t("collab."+key), command=action)
        menu.tk_popup(event.x_root, event.y_root)

    def _collab_range_menu(self, event):
        row = self._range_tree.identify_row(event.y)
        if row and row not in self._range_tree.selection():
            self._range_tree.selection_set(row)
        menu = tk.Menu(self, tearoff=False)
        for key, action in (
            ("import", self._collab_import),
            ("add", self._collab_add_range),
            ("remove", self._collab_remove_range),
        ):
            menu.add_command(label=t("collab." + key), command=action)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _collab_project(self):
        return self.app.live_scheduler.get_project(self._collab_id) if self._collab_id else None

    def _collab_selected(self):
        ids = [self._collab_rows[r] for r in self._collab_tree.selection() if r in self._collab_rows]
        return [self.app.live_scheduler.get_item(i) for i in ids]

    def _collab_base(self):
        return Path(__file__).resolve().parent / "downloads"

    def _collab_refresh(self):
        if not hasattr(self, "_collab_tree"):
            return
        mgr = self.app.live_scheduler
        projects = mgr.list_projects(PROJECT_TYPE_COLLAB)
        self._collab_labels = {p.name+" ["+p.id[:6]+"]":p.id for p in projects}
        self._collab_combo["values"] = list(self._collab_labels)
        if self._collab_id not in self._collab_labels.values():
            self._collab_id = projects[0].id if projects else ""
        self._collab_var.set(next((k for k,v in self._collab_labels.items() if v == self._collab_id), ""))
        p = self._collab_project()
        self._collab_path.set(str(resolve_collab_output_dir(p, self._collab_base())) if p else "")
        if p:
            self._collab_padding.set(str(p.highlight_padding_sec))
        selected = set(self._collab_selected_ids()) if self._collab_rows else set()
        self._collab_tree.delete(*self._collab_tree.get_children())
        self._collab_rows = {}
        members = mgr.list_project_items(p.id) if p else []
        for m in members:
            row = self._collab_tree.insert("", "end", values=(
                t("collab.anchor_role" if m.id == p.anchor_item_id else "collab.companion"),
                m.streamer or m.title or m.url,
                t("collab.live" if m.capture_strategy == "live_record" else "collab.vod"),
                m.quality, format_collab_time(m.manual_sync_sec),
                format_collab_time(m.offset_sec)+" ("+m.offset_source+")",
                "%s / %d" % (t("planner.status_"+m.status) if m.status != "paused" else t("planner.status_paused"),len(m.downloaded_clips))))
            self._collab_rows[row] = m.id
            if m.id in selected:
                self._collab_tree.selection_add(row)
        self._range_tree.delete(*self._range_tree.get_children())
        for i, r in enumerate(p.highlight_ranges if p else [], 1):
            self._range_tree.insert("", "end", iid=str(i), values=(i,format_collab_time(r["start"]),format_collab_time(r["end"]),r.get("title","")))
        if sum(m.capture_strategy == "live_record" for m in members) > self.app.MAX_CONCURRENT_LIVE_RECORDS:
            self._collab_warn.pack(fill="x", padx=6)
        else:
            self._collab_warn.pack_forget()

    def _collab_selected_ids(self):
        return [self._collab_rows[r] for r in self._collab_tree.selection() if r in self._collab_rows]

    def _collab_select(self, event=None):
        self._collab_id = self._collab_labels.get(self._collab_var.get(), "")
        self._collab_refresh()

    def _collab_prompt(self, title, labels, initial=None, multiline=False):
        dlg = tk.Toplevel(self)
        dlg.withdraw()
        dlg.title(t(title))
        dlg.transient(self)
        result = []
        fields = []

        def accept():
            result.extend(w.get("1.0","end").strip() if multiline else w.get().strip() for w in fields)
            dlg.destroy()

        foot = ttk.Frame(dlg)
        foot.pack(side="bottom", fill="x", padx=12, pady=(0, 10))
        ttk.Button(foot, text=t("collab.ok"), command=accept).pack(side="right")
        ttk.Button(foot, text=t("collab.cancel"), command=dlg.destroy).pack(side="right", padx=(0, 6))

        body = ttk.Frame(dlg, padding=(12, 12, 12, 6))
        body.pack(side="top", fill="both", expand=True)
        for i, label in enumerate(labels):
            ttk.Label(body, text=t(label)).pack(anchor="w")
            if multiline:
                w = tk.Text(body, width=56, height=8)
                w.insert("1.0", (initial or [""])[i])
            else:
                w = ttk.Entry(body, width=36)
                w.insert(0, initial[i] if initial else "")
            w.pack(fill="x", pady=(0,8))
            fields.append(w)
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        self.app._fit_dialog_to_content(dlg, min_w=320, max_w=700, min_h=140, max_h=500)
        try:
            dlg.grab_set()
        except tk.TclError:
            pass
        self.wait_window(dlg)
        return result

    def _collab_new(self):
        v = self._collab_prompt("collab.new", ["collab.name"])
        if v and v[0]:
            self._collab_id = self.app.live_scheduler.create_project(v[0], project_type=PROJECT_TYPE_COLLAB).id
            self._collab_refresh()

    def _collab_rename(self):
        p = self._collab_project()
        if p:
            v = self._collab_prompt("collab.rename", ["collab.name"], [p.name])
            if v and v[0]:
                self.app.live_scheduler.rename_project(p.id,v[0])
                self._collab_refresh()

    def _collab_delete(self):
        p = self._collab_project()
        if p and messagebox.askyesno(t("collab.delete"),t("collab.confirm"),parent=self):
            self.app.live_scheduler.delete_project(p.id)
            self._collab_refresh()

    def _collab_save_padding(self):
        p = self._collab_project()
        if p:
            try:
                value = max(0,min(120,float(self._collab_padding.get())))
            except ValueError:
                value = p.highlight_padding_sec
            if value != p.highlight_padding_sec:
                self.app.live_scheduler.update_collab_project(p.id, highlight_padding_sec=value)
            self._collab_padding.set(str(value))

    def _collab_open(self):
        p = self._collab_project()
        if p:
            directory = ensure_collab_dir(p,self._collab_base())
            if os.name == "nt":
                subprocess.Popen(["explorer",str(directory)], creationflags=subprocess.CREATE_NO_WINDOW)

    def _collab_local_only(self):
        return bool(self.app.local_only_privacy_var.get()) or os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY","").strip()=="1"

    def _collab_bulk(self):
        p = self._collab_project()
        if not p:
            return
        v = self._collab_prompt("collab.bulk", ["collab.urls"], multiline=True)
        urls = extract_urls_from_bulk_text(v[0]) if v else []
        if not urls:
            return
        mgr = self.app.live_scheduler
        if self._collab_local_only():
            mgr.add_collab_members(p.id,[dict(url=u) for u in urls])
            self._collab_refresh()
            return
        self._collab_status.set(t("collab.working"))
        self._collab_start_prog(-1.0)
        def worker():
            rows = probe_relay_urls_batch(urls, local_only=False)
            for r in rows:
                if r.get("is_live"):
                    r["actual_start_utc"] = r.get("release_timestamp") or 0
            def done():
                mgr.add_collab_members(p.id,rows)
                self._collab_stop_prog()
                self._collab_status.set("")
                self._collab_refresh()
            try:
                self.after(0,done)
            except (tk.TclError, RuntimeError):
                pass
        threading.Thread(target=worker,daemon=True).start()

    def _collab_anchor(self):
        p = self._collab_project()
        selected = self._collab_selected()
        if p and len(selected)==1:
            mgr = self.app.live_scheduler
            mgr.update_collab_project(p.id,anchor_item_id=selected[0].id)
            for m in mgr.list_project_items(p.id):
                mgr.update_collab_item(m.id, role="anchor" if m.id==selected[0].id else "companion")
            self._collab_auto(manual=True)

    def _collab_strategy(self):
        mgr = self.app.live_scheduler
        for m in self._collab_selected():
            mgr.update_collab_item(m.id,capture_strategy="vod_highlights" if m.capture_strategy=="live_record" else "live_record")
        self._collab_refresh()

    def _collab_quality(self):
        selected = self._collab_selected()
        if not selected:
            return
        v = self._collab_prompt("collab.quality",["collab.quality_hint"],["720p"])
        if v and v[0] in ("best","1080p","720p","480p","audio_only"):
            for m in selected:
                self.app.live_scheduler.update_collab_item(m.id,quality=v[0])
            self._collab_refresh()

    def _collab_remove(self):
        self.app.live_scheduler.remove_items(self._collab_selected_ids())
        self._collab_refresh()

    def _collab_auto(self, manual=False):
        p = self._collab_project()
        if not p:
            return
        mgr = self.app.live_scheduler
        members = mgr.list_project_items(p.id)
        anchor = next((m for m in members if m.id==p.anchor_item_id),None)
        if anchor:
            if not manual:
                for m in members:
                    if m.manual_sync_sec is not None:
                        mgr.update_collab_item(m.id, manual_sync_sec=None)
                members = mgr.list_project_items(p.id)
                anchor = next((m for m in members if m.id==p.anchor_item_id), None)
            if anchor:
                for m in members:
                    offset, source = compute_collab_member_offset(anchor, m)
                    mgr.update_collab_item(m.id, offset_sec=offset, offset_source=source)
        self._collab_refresh()

    def _collab_manual(self):
        selected = self._collab_selected()
        if not selected:
            return
        m = selected[0]
        v = self._collab_prompt("collab.manual",["collab.time_hint"],[format_collab_time(m.manual_sync_sec) if m.manual_sync_sec is not None else ""])
        if v:
            try:
                value = parse_collab_time(v[0]) if v[0] else None
            except ValueError:
                return
            self.app.live_scheduler.update_collab_item(m.id,manual_sync_sec=value)
            self._collab_auto(manual=True)

    def _collab_record(self):
        if self._collab_project():
            if self._collab_local_only():
                messagebox.showinfo(t("collab.tab"),t("planner.err_local_only"),parent=self)
            else:
                self.app.start_collab_live_records(self._collab_id)

    def _collab_media(self):
        selected = self._collab_selected()
        if len(selected)!=1:
            return
        path = filedialog.askopenfilename(parent=self)
        if not path:
            return
        v = self._collab_prompt("collab.media",["collab.duration"],[""])
        if not v:
            return
        try:
            duration = parse_collab_time(v[0])
            if duration <= 0:
                return
        except ValueError:
            return
        self.app.live_scheduler.update_collab_item(selected[0].id,downloaded_clips=[
            dict(path=path,highlight_index=0,anchor_start=0,anchor_end=duration,dl_start=0,dl_end=duration,title=Path(path).stem)])
        self._collab_refresh()

    def _collab_import(self):
        p = self._collab_project()
        if not p:
            return
        rows = [dict(start=float(c.start_time),end=float(c.end_time),title=c.title) for c in self.app.clips if c.selected]
        if rows:
            self.app.live_scheduler.update_collab_project(p.id,highlight_ranges=rows)
            self._collab_refresh()
        else:
            messagebox.showinfo(t("collab.ranges"),t("collab.no_ranges"),parent=self)

    def _collab_add_range(self):
        p = self._collab_project()
        if not p:
            return
        v = self._collab_prompt("collab.add",["collab.col_start","collab.col_end","collab.col_title"])
        if v:
            try:
                start,end = map(parse_collab_time,v[:2])
                if end <= start:
                    return
            except ValueError:
                return
            self.app.live_scheduler.update_collab_project(p.id,highlight_ranges=p.highlight_ranges+[dict(start=start,end=end,title=v[2])])
            self._collab_refresh()

    def _collab_remove_range(self):
        p = self._collab_project()
        if p:
            ids = {int(i)-1 for i in self._range_tree.selection()}
            self.app.live_scheduler.update_collab_project(p.id,highlight_ranges=[r for i,r in enumerate(p.highlight_ranges) if i not in ids])
            self._collab_refresh()

    def _collab_start_prog(self, pct: float = -1.0) -> None:
        if not self.winfo_exists() or not hasattr(self, "_collab_prog"):
            return
        bar = self._collab_prog
        if not bar.winfo_manager():
            bar.pack(side="right", padx=(6, 0))
        if pct < 0.0:
            if not getattr(self, "_collab_prog_indet", False):
                bar.configure(mode="indeterminate")
                bar.start(12)
                self._collab_prog_indet = True
        else:
            if getattr(self, "_collab_prog_indet", False):
                bar.stop()
                bar.configure(mode="determinate")
                self._collab_prog_indet = False
            self._collab_prog_var.set(max(0.0, min(100.0, float(pct))))

    def _collab_stop_prog(self) -> None:
        if not self.winfo_exists() or not hasattr(self, "_collab_prog"):
            return
        bar = self._collab_prog
        if getattr(self, "_collab_prog_indet", False):
            bar.stop()
            self._collab_prog_indet = False
        bar.configure(mode="determinate")
        self._collab_prog_var.set(0.0)
        if bar.winfo_manager():
            bar.pack_forget()

    def _collab_download(self):
        from bot import DownloadCancelToken
        from collab_workflow import download_collab_ranges
        p = self._collab_project()
        if not p or self._collab_busy:
            return
        if self._collab_local_only():
            messagebox.showinfo(t("collab.tab"),t("planner.err_local_only"),parent=self)
            return
        self._collab_busy = True
        self._collab_token = DownloadCancelToken()
        token = self._collab_token
        browser = self.app._get_selected_browser()
        local_only = self._collab_local_only()
        total_members = max(1, len(self.app.live_scheduler.list_project_items(p.id)))
        self._collab_status.set(t("collab.working"))
        self._collab_start_prog(-1.0)
        def worker():
            try:
                results = download_collab_ranges(
                    self.app.live_scheduler,
                    p,
                    self._collab_base(),
                    cancel_token=token,
                    browser=browser,
                    local_only=local_only,
                    progress=lambda mid,n: self.after(0,lambda c=n: (self._collab_status.set(t("collab.working")+" "+str(c)), self._collab_start_prog(min(99.0, (float(c) / float(total_members)) * 100.0)))),
                )
                message = t("collab.done")+" "+str(len(results))
                if any(status=="still_live" for _,status in results):
                    message += " "+t("collab.still_live")
                errors = [status for _,status in results if status not in ("downloaded","still_live")]
                if errors:
                    message += " "+" / ".join(errors)
            except Exception as exc:
                message = str(exc)
            def done():
                self._collab_busy=False
                self._collab_token=None
                self._collab_stop_prog()
                self._collab_status.set(message)
                self._collab_refresh()
            try:
                self.after(0,done)
            except (tk.TclError, RuntimeError):
                pass
        threading.Thread(target=worker,daemon=True).start()

    def _collab_cancel(self):
        if self._collab_token:
            threading.Thread(target=self._collab_token.cancel,daemon=True).start()

    def _collab_export(self):
        from collab_workflow import collab_tracks
        from nle_export import export_collab_multitrack_fcpxml
        p = self._collab_project()
        if not p:
            return
        members = self.app.live_scheduler.list_project_items(p.id)
        tracks = collab_tracks(p,members)
        if not any(tk_["lane"]==0 for tk_ in tracks):
            messagebox.showinfo(t("collab.export"),t("collab.need_anchor"),parent=self)
            return
        directory = ensure_collab_dir(p,self._collab_base())
        try:
            output = export_collab_multitrack_fcpxml(directory/(directory.name+"_multicam.fcpxml"),p.name,tracks)
            write_collab_manifest(directory,p,members)
            self._collab_status.set(output)
        except Exception as exc:
            self._collab_status.set(str(exc))

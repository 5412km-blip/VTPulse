"""Display ordering and reusable widgets for the event planner."""
import tkinter as tk
from tkinter import ttk
from ui_theme import get_theme_palette, get_screen_work_area

_FINISHED = {"completed", "skipped", "expired", "cancelled"}


def sort_schedule_display_items(items, sort_by="time", descending=False):
    """Keep finished items last and missing times last within each group."""
    items = list(items)
    def value(item):
        if sort_by == "time":
            return float(item.scheduled_start_ts or 0)
        if sort_by == "title":
            return (item.streamer or "", item.title or "")
        if sort_by == "note":
            return item.last_error or ""
        if sort_by == "status":
            return item.status or ""
        if sort_by == "mode":
            return item.mode or ""
        if sort_by == "quality":
            return item.quality or ""
        raise ValueError("Unknown sort column")

    result = []
    for finished in (False, True):
        group = [i for i in items if (i.status in _FINISHED) == finished]
        # Stable tie breakers remain ascending in either direction.
        group.sort(key=lambda i: (i.order_index, i.created_ts))
        if sort_by == "time":
            known = [i for i in group if value(i) > 0]
            missing = [i for i in group if value(i) <= 0]
            known.sort(key=value, reverse=descending)
            result.extend(known + missing)
        else:
            group.sort(key=lambda i: str(value(i)).casefold(), reverse=descending)
            result.extend(group)
    return result


def format_schedule_display_name(item):
    name = item.streamer.strip()
    title = item.title.strip()
    label = "｜".join(dict.fromkeys(x for x in (name, title) if x)) or item.url
    if item.project_type == "relay" and item.order_index > 0:
        return "[#%02d] %s" % (item.order_index, label)
    return label


def reorder_display_ids(ids, source_id, target_index):
    """Move one ID to its final zero-based position."""
    result = list(ids)
    if source_id not in result or not 0 <= target_index < len(result):
        return result
    result.remove(source_id)
    result.insert(target_index, source_id)
    return result


class PlannerTreeTooltip:
    def __init__(self, tree, get_text):
        self.tree = tree
        self.get_text = get_text
        self.timer = None
        self.tip = None
        self.row = ""
        tree.bind("<Motion>", self.motion, add="+")
        for event in ("<Leave>", "<ButtonPress>", "<MouseWheel>", "<Button-4>", "<Button-5>", "<Destroy>"):
            tree.bind(event, self.hide, add="+")

    def hide(self, event=None):
        if self.timer is not None:
            try:
                self.tree.after_cancel(self.timer)
            except tk.TclError:
                pass
            self.timer = None
        if self.tip is not None:
            try:
                self.tip.destroy()
            except tk.TclError:
                pass
            self.tip = None
        self.row = ""

    def motion(self, event):
        row = self.tree.identify_row(event.y)
        if row == self.row:
            return
        self.hide()
        if not row:
            return
        self.row = row
        x, y = event.x_root, event.y_root
        self.timer = self.tree.after(300, lambda: self.show(row, x, y))

    def show(self, row, x, y):
        self.timer = None
        if row != self.row or not self.tree.exists(row):
            return
        text = self.get_text(row)
        if not text:
            return
        p = get_theme_palette()
        tip = self.tip = tk.Toplevel(self.tree)
        tip.withdraw()
        tip.overrideredirect(True)
        width = min(480, max(180, self.tree.winfo_screenwidth() - 24))
        tk.Label(tip, text=text, justify="left", wraplength=width, padx=9, pady=7,
                 background=p["card"], foreground=p["fg"], relief="solid", borderwidth=1).pack()
        tip.update_idletasks()
        left, top, right, bottom = get_screen_work_area(self.tree)
        x = max(left, min(x + 12, right - tip.winfo_reqwidth()))
        y = max(top, min(y + 18, bottom - tip.winfo_reqheight()))
        tip.geometry("+%d+%d" % (x, y))
        tip.deiconify()


class PlannerRelayDrag:
    def __init__(self, tree, get_ids, commit):
        self.tree = tree
        self.get_ids = get_ids
        self.commit = commit
        self.state = None
        tree.tag_configure("relay_drop", background=get_theme_palette()["sel_bg"],
                           foreground=get_theme_palette()["sel_fg"])
        tree.bind("<ButtonPress-1>", self.press, add="+")
        tree.bind("<B1-Motion>", self.motion, add="+")
        tree.bind("<ButtonRelease-1>", self.release, add="+")
        tree.bind("<Escape>", self.escape, add="+")
        tree.bind("<Destroy>", self.cancel, add="+")

    def press(self, event):
        self.cancel()
        if int(getattr(event, "state", 0)) & (0x1 | 0x4):
            return
        if self.tree.identify_column(event.x) != "#1":
            return
        row = self.tree.identify_row(event.y)
        if row and self.tree.identify_region(event.x, event.y) in ("cell", "tree"):
            self.state = dict(row=row, x=event.x_root, y=event.y_root, active=False, target=row)

    def motion(self, event):
        if not self.state:
            return
        if not self.state["active"]:
            if abs(event.x_root-self.state["x"]) + abs(event.y_root-self.state["y"]) <= 5:
                return
            self.state["active"] = True
            self.tree.configure(cursor="sb_v_double_arrow")
        if not (0 <= event.x < self.tree.winfo_width() and 0 <= event.y < self.tree.winfo_height()):
            self.state["target"] = ""
            self.clear_mark()
            return "break"
        if event.y < 28:
            self.tree.yview_scroll(-1, "units")
        elif event.y > self.tree.winfo_height()-18:
            self.tree.yview_scroll(1, "units")
        target = self.tree.identify_row(event.y)
        self.clear_mark()
        self.state["target"] = target
        if target:
            self.tree.item(target, tags=("relay_drop",))
        return "break"

    def clear_mark(self):
        for row in self.tree.get_children():
            if "relay_drop" in self.tree.item(row, "tags"):
                self.tree.item(row, tags=())

    def cancel(self, event=None):
        if self.state:
            self.state = None
            try:
                self.clear_mark()
                self.tree.configure(cursor="")
            except tk.TclError:
                pass

    def escape(self, event):
        if self.state:
            self.cancel()
            return "break"

    def release(self, event):
        state = self.state
        if not state:
            return
        inside = 0 <= event.x < self.tree.winfo_width() and 0 <= event.y < self.tree.winfo_height()
        rows = list(self.tree.get_children())
        ids = self.get_ids()
        self.cancel()
        if state["active"]:
            if inside and state["row"] in rows and state["target"] in rows:
                new = reorder_display_ids(ids, ids[rows.index(state["row"])], rows.index(state["target"]))
                if new != ids:
                    self.commit(new)
            return "break"


def add_readonly_details(parent):
    text = tk.Text(parent, height=2, wrap="none", borderwidth=1, relief="solid",
                   takefocus=True, cursor="xterm")
    text.pack(fill="x", pady=(4, 0))
    text.configure(state="disabled")
    return text


def set_readonly_details(widget, text):
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", text)
    widget.configure(state="disabled")

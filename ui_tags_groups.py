"""ui_tags_groups.py - 標籤／分類管理視窗與樹狀拖曳輔助元件"""

from __future__ import annotations

import tkinter as tk
from ui_theme import bind_tree_standard_shortcuts, create_scrollable_readonly_text, enable_drag_multi_select
from i18n import (
    canonicalize_builtin_name,
    canonicalize_builtin_path,
    localize_builtin_name,
    localize_builtin_path,
    t,
    tr_log,
    tr_text,
)

from models import (
    VOD_GROUP_PALETTE,
    VOD_GROUP_SEP,
    _pick_contrast_fg,
    find_similar_tag,
    format_vod_group_key,
    resolve_vod_group_color,
    split_vod_group_key,
)
from pathlib import Path
from tkinter import (
    colorchooser,
    filedialog,
    messagebox,
    scrolledtext,
    simpledialog,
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

def is_group_descendant_or_self(candidate_path: str, ancestor_path: str) -> bool:
    """判斷 candidate_path 是否等於 ancestor_path 或為其任意層級子孫"""
    if not candidate_path or not ancestor_path:
        return False
    return candidate_path == ancestor_path or candidate_path.startswith(ancestor_path + VOD_GROUP_SEP)

def remap_group_subtree_paths(
    groups: List[dict[str, Any]],
    old_root_key: str,
    new_root_key: str,
    group_map: Optional[dict[str, str]] = None,
) -> None:
    """資料夾搬移或改名後，同步更新所有子孫的 parent 與選擇性的 vod_group_map 路徑"""
    if old_root_key == new_root_key:
        return
    old_prefix = old_root_key + VOD_GROUP_SEP
    new_prefix = new_root_key + VOD_GROUP_SEP
    for g in groups:
        gp = str(g.get("parent", "")).strip()
        if gp == old_root_key:
            g["parent"] = new_root_key
        elif gp.startswith(old_prefix):
            g["parent"] = new_prefix + gp[len(old_prefix):]
    if group_map is not None:
        for k, v in list(group_map.items()):
            if v == old_root_key:
                group_map[k] = new_root_key
            elif v.startswith(old_prefix):
                group_map[k] = new_prefix + v[len(old_prefix):]


def group_tree_indices_from_selection(
    selected_iids: Sequence[str],
    iid_to_index: Callable[[str], Optional[int]],
    group_count: int,
) -> List[int]:
    """將樹狀選取轉為有效自建資料夾索引，忽略全部／未分類等內建節點。"""
    result = set()
    for iid in selected_iids:
        try:
            idx = iid_to_index(str(iid))
        except Exception:
            idx = None
        if idx is not None and 0 <= idx < group_count:
            result.add(idx)
    return sorted(result)

def move_group_subtree(
    groups: List[dict[str, Any]],
    src_idx: int,
    tgt_idx: Optional[int],
    action: str,
    group_map: Optional[dict[str, str]] = None,
) -> tuple[bool, Optional[int], str]:
    """
    將 groups[src_idx]（連同所有子孫）移至目標位置（into / before / after / to_root）。
    回傳 (ok, new_src_idx, error_msg)。
    """
    if not (0 <= src_idx < len(groups)):
        return False, None, ""
    src_g = groups[src_idx]
    src_key = format_vod_group_key(src_g)
    src_name = str(src_g.get("name", "")).strip()

    if action == "to_root":
        new_parent = ""
        tgt_key = ""
    else:
        if tgt_idx is None or not (0 <= tgt_idx < len(groups)):
            return False, None, ""
        tgt_g = groups[tgt_idx]
        tgt_key = format_vod_group_key(tgt_g)
        if is_group_descendant_or_self(tgt_key, src_key):
            return False, None, "無法移入自己或自己的子資料夾。"
        new_parent = tgt_key if action == "into" else str(tgt_g.get("parent", "")).strip()

    new_key = f"{new_parent}{VOD_GROUP_SEP}{src_name}" if new_parent else src_name
    if new_key != src_key and any(format_vod_group_key(g) == new_key for g in groups):
        return False, None, f"目標位置已存在同名資料夾「{new_key}」，無法移入。"

    subtree: List[dict[str, Any]] = []
    others: List[dict[str, Any]] = []
    for g in groups:
        gk = format_vod_group_key(g)
        if is_group_descendant_or_self(gk, src_key):
            subtree.append(g)
        else:
            others.append(g)

    src_g["parent"] = new_parent
    remap_group_subtree_paths(subtree, src_key, new_key, group_map=group_map)

    if action == "to_root":
        insert_pos = len(others)
    elif action == "before":
        insert_pos = next((i for i, g in enumerate(others) if format_vod_group_key(g) == tgt_key), len(others))
    else:  # "after" or "into"
        last_tgt = -1
        for i, g in enumerate(others):
            if is_group_descendant_or_self(format_vod_group_key(g), tgt_key):
                last_tgt = i
        insert_pos = last_tgt + 1 if last_tgt >= 0 else len(others)

    groups[:] = others[:insert_pos] + subtree + others[insert_pos:]
    return True, insert_pos, ""


def move_group_subtrees(
    groups: List[dict[str, Any]],
    src_indices: Sequence[int],
    tgt_idx: Optional[int],
    action: str,
    group_map: Optional[dict[str, str]] = None,
) -> tuple[bool, Optional[int], str]:
    """將多個已選資料夾根節點及其子孫一起移動，保留原始排序並防止循環。"""
    valid = sorted(set(i for i in src_indices if 0 <= i < len(groups)))
    if not valid:
        return False, None, ""
    roots = [
        i for i in valid
        if not any(
            i != other and is_group_descendant_or_self(
                format_vod_group_key(groups[i]), format_vod_group_key(groups[other])
            )
            for other in valid
        )
    ]
    if not roots:
        return False, None, ""
    root_keys = [format_vod_group_key(groups[i]) for i in roots]
    target_group = None

    target_key = ""
    if action != "to_root":
        if tgt_idx is None or not 0 <= tgt_idx < len(groups):
            return False, None, ""
        target_group = groups[tgt_idx]
        target_key = format_vod_group_key(target_group)
        if target_group in (groups[i] for i in valid):
            return False, None, ""
        if any(is_group_descendant_or_self(target_key, root_key) for root_key in root_keys):
            return False, None, "無法將資料夾移入自身或所選資料夾的子孫。"
        target_parent = str(groups[tgt_idx].get("parent", "")).strip()
        new_parent = target_key if action == "into" else target_parent
    else:
        new_parent = ""

    moving_groups = [
        g for g in groups
        if any(is_group_descendant_or_self(format_vod_group_key(g), root_key) for root_key in root_keys)
    ]
    moving_ids = {id(g) for g in moving_groups}
    remaining = [g for g in groups if id(g) not in moving_ids]
    proposed_keys: set[str] = set()
    remaps: List[tuple[str, str]] = []
    for idx in roots:
        root = groups[idx]
        old_key = format_vod_group_key(root)
        name = str(root.get("name", "")).strip()
        new_key = f"{new_parent}{VOD_GROUP_SEP}{name}" if new_parent else name
        if any(format_vod_group_key(g) == new_key for g in remaining) or new_key in proposed_keys:
            return False, None, f"目標位置已存在同名資料夾「{new_key}」，無法移入。"
        proposed_keys.add(new_key)
        remaps.append((old_key, new_key))

    # 對 each moved root 更新 parent 與完整子樹路徑；每個分支互不重疊。
    for idx, (old_key, new_key) in zip(roots, remaps):
        groups[idx]["parent"] = new_parent
        branch = [g for g in moving_groups if is_group_descendant_or_self(format_vod_group_key(g), old_key)]
        remap_group_subtree_paths(branch, old_key, new_key, group_map=group_map)

    if action == "to_root":
        insert_pos = len(remaining)
    elif action == "before":
        insert_pos = next((i for i, g in enumerate(remaining) if g is target_group), len(remaining))
    else:
        target = target_group
        if target is None:
            return False, None, ""
        target_new_key = format_vod_group_key(target)
        last = max(
            (i for i, g in enumerate(remaining)
             if is_group_descendant_or_self(format_vod_group_key(g), target_new_key)),
            default=-1,
        )
        insert_pos = last + 1
    groups[:] = remaining[:insert_pos] + moving_groups + remaining[insert_pos:]
    return True, insert_pos, ""


def delete_group_indices(
    groups: List[dict[str, Any]],
    selected_indices: Sequence[int],
    group_map: Optional[dict[str, str]] = None,
) -> int:
    """刪除選取分類，將仍保留的子分類提升到最近的存續父層並更新映射。"""
    selected = sorted(set(i for i in selected_indices if 0 <= i < len(groups)))
    deleted_keys = {format_vod_group_key(groups[i]) for i in selected}
    if not deleted_keys:
        return 0
    key_by_id = {id(g): format_vod_group_key(g) for g in groups}
    group_by_key = {key_by_id[id(g)]: g for g in groups}
    parent_by_key = {key_by_id[id(g)]: str(g.get("parent", "")).strip() for g in groups}
    kept = [g for i, g in enumerate(groups) if i not in selected]
    new_key_by_old: dict[str, str] = {}

    def remap_key(old_key: str, visiting: Optional[set[str]] = None) -> str:
        if old_key in new_key_by_old:
            return new_key_by_old[old_key]
        g = group_by_key.get(old_key)
        if g is None:
            return old_key
        visiting = set(visiting or ())
        if old_key in visiting:
            return old_key
        visiting.add(old_key)
        parent = parent_by_key.get(old_key, "")
        while parent in deleted_keys:
            parent = parent_by_key.get(parent, "")
        new_parent = remap_key(parent, visiting) if parent else ""
        name = str(g.get("name", "")).strip()
        new_key = f"{new_parent}{VOD_GROUP_SEP}{name}" if new_parent else name
        new_key_by_old[old_key] = new_key
        g["parent"] = new_parent
        return new_key

    for g in kept:
        remap_key(key_by_id[id(g)])
    if group_map is not None:
        for folder, group_key in list(group_map.items()):
            if group_key in deleted_keys:
                group_map.pop(folder, None)
            elif group_key in new_key_by_old:
                group_map[folder] = new_key_by_old[group_key]
    groups[:] = kept
    return len(deleted_keys)

class _FolderTreeDragHelper:
    """
    共用樹狀資料夾拖曳控制器：
    - 拖曳時於游標旁顯示半透明浮動卡片（Toplevel alpha=0.72）
    - 於 Treeview 內即時插入半透明感預覽佔位列，預先看見放開後的正式層級位置
    - 從已選列起拖時搬移全部已選資料夾；未選列／Ctrl／Shift 起拖留給共用連選
    """

    PREVIEW_IID = "__drag_preview__"

    def __init__(
        self,
        owner: tk.Toplevel,
        tree: ttk.Treeview,
        get_groups: Callable[[], List[dict[str, Any]]],
        on_drop: Callable[[List[int], Optional[int], str], None],
        hint_var: Optional[tk.StringVar] = None,
        default_hint: str = "",
        iid_to_index: Optional[Callable[[str], Optional[int]]] = None,
    ) -> None:
        self.owner = owner
        self.tree = tree
        self.get_groups = get_groups
        self.on_drop = on_drop
        self.hint_var = hint_var
        self.default_hint = default_hint
        self.iid_to_index = iid_to_index or (lambda iid: int(iid) if iid.isdigit() else None)

        self._drag_iid: Optional[str] = None
        self._drag_indices: List[int] = []
        self._drag_start_xy: tuple[int, int] = (0, 0)
        self._dragging: bool = False
        self._drag_target_iid: Optional[str] = None
        self._drag_action: str = ""
        self._last_preview_sig: Optional[tuple[str, str, int]] = None
        self._ghost_win: Optional[tk.Toplevel] = None
        self._ghost_lbl: Optional[tk.Label] = None

        self.tree.tag_configure("drag_preview", background="#e0f2fe", foreground="#475569")
        self.tree.bind("<ButtonPress-1>", self._on_press)
        self.tree.bind("<B1-Motion>", self._on_motion)
        self.tree.bind("<ButtonRelease-1>", self._on_release)

    def _show_ghost(self, text: str, x_root: int, y_root: int) -> None:
        if self._ghost_win is None or not self._ghost_win.winfo_exists():
            win = tk.Toplevel(self.owner)
            win.overrideredirect(True)
            try:
                win.attributes("-alpha", 0.74)
                win.attributes("-topmost", True)
            except Exception:
                pass
            lbl = tk.Label(
                win,
                text=text,
                bg="#dbeafe",
                fg="#1e3a8a",
                relief="solid",
                bd=1,
                padx=8,
                pady=3,
                font=("Microsoft JhengHei UI", 9, "bold"),
            )
            lbl.pack()
            self._ghost_win = win
            self._ghost_lbl = lbl
        elif self._ghost_lbl is not None:
            self._ghost_lbl.configure(text=text)
        try:
            self._ghost_win.geometry(f"+{x_root + 16}+{y_root + 14}")
        except Exception:
            pass

    def _hide_ghost(self) -> None:
        if self._ghost_win is not None:
            try:
                if self._ghost_win.winfo_exists():
                    self._ghost_win.destroy()
            except Exception:
                pass
            self._ghost_win = None
            self._ghost_lbl = None

    def _clear_preview_row(self) -> None:
        self._last_preview_sig = None
        try:
            if self.tree.exists(self.PREVIEW_IID):
                self.tree.delete(self.PREVIEW_IID)
        except Exception:
            pass

    def _place_preview_row(self, src_name: str, tgt_iid: Optional[str], action: str) -> None:
        if not action:
            self._clear_preview_row()
            return
        parent_iid = ""
        insert_idx: Any = "end"
        if action == "to_root":
            parent_iid = ""
            insert_idx = "end"
            preview_txt = t("groups.drag_preview_root", name=src_name)
        elif tgt_iid and self.tree.exists(tgt_iid):
            if action == "into":
                try:
                    self.tree.item(tgt_iid, open=True)
                except Exception:
                    pass
                parent_iid = tgt_iid
                insert_idx = "end"
                preview_txt = t("groups.drag_preview_into", name=src_name)
            else:
                parent_iid = self.tree.parent(tgt_iid)
                siblings = [c for c in self.tree.get_children(parent_iid) if c != self.PREVIEW_IID]
                pos = siblings.index(tgt_iid) if tgt_iid in siblings else len(siblings)
                insert_idx = pos if action == "before" else pos + 1
                preview_txt = t("groups.drag_preview_before" if action == "before" else "groups.drag_preview_after", name=src_name)
        else:
            self._clear_preview_row()
            return

        sig = (parent_iid, str(insert_idx), hash(preview_txt))
        if sig == self._last_preview_sig and self.tree.exists(self.PREVIEW_IID):
            return
        self._clear_preview_row()
        col_count = len(self.tree["columns"])
        empty_vals = ("（預覽位置）",) + ("",) * max(0, col_count - 1) if col_count > 0 else ()
        try:
            self.tree.insert(
                parent_iid,
                insert_idx,
                iid=self.PREVIEW_IID,
                text=preview_txt,
                values=empty_vals,
                tags=("drag_preview",),
            )
            self._last_preview_sig = sig
        except Exception:
            self._last_preview_sig = None

    def _on_press(self, event: tk.Event) -> None:
        self._drag_iid = None
        self._drag_indices = []
        region = self.tree.identify_region(event.x, event.y)
        if region not in ("tree", "cell"):
            self._drag_iid = None
            return
        elem = str(self.tree.identify_element(event.x, event.y) or "")
        if "indicator" in elem:
            self._drag_iid = None
            return
        iid = self.tree.identify_row(event.y)
        selected = set(self.tree.selection())
        modifiers = int(getattr(event, "state", 0) or 0)
        # 已選列起拖＝搬移；未選列、Ctrl 或 Shift 起拖＝交由共用選取器處理。
        if iid and self.iid_to_index(iid) is not None and iid in selected and not (modifiers & 0x0005):
            self._drag_iid = iid
            self._drag_indices = sorted({
                idx for selected_iid in selected
                for idx in [self.iid_to_index(selected_iid)] if idx is not None
            })
            self._drag_start_xy = (event.x, event.y)
            self._dragging = False
            self._drag_target_iid = None
            self._drag_action = ""
        else:
            self._drag_iid = None

    def _on_motion(self, event: tk.Event) -> Optional[str]:
        if not self._drag_iid or not self._drag_indices:
            return
        dx = abs(event.x - self._drag_start_xy[0])
        dy = abs(event.y - self._drag_start_xy[1])
        if not self._dragging and (dx + dy) < 6:
            return
        self._dragging = True
        self.tree.configure(cursor="hand2")
        groups = self.get_groups()
        src_idx = self.iid_to_index(self._drag_iid)
        if src_idx is None:
            return "break"
        if not (0 <= src_idx < len(groups)):
            return "break"
        src_names = [str(groups[i].get("name", "")).strip() for i in self._drag_indices if i < len(groups)]
        src_label = src_names[0] if len(src_names) == 1 else t("groups.drag_selected_count", count=len(src_names))
        source_keys = [format_vod_group_key(groups[i]) for i in self._drag_indices if i < len(groups)]

        target_iid = self.tree.identify_row(event.y)
        # 游標剛好停在預覽佔位列上時，保留當前預覽不閃爍
        if target_iid == self.PREVIEW_IID:
            self._show_ghost(t("groups.drag_preview_into", name=src_label), event.x_root, event.y_root)
            return "break"

        if not target_iid:
            self._drag_target_iid = None
            self._drag_action = "to_root"
            msg = t("groups.drag_status_root", name=src_label)
            if self.hint_var is not None:
                self.hint_var.set(msg)
            self._place_preview_row(src_label, None, "to_root")
            self._show_ghost(msg, event.x_root, event.y_root)
            return "break"

        tgt_idx = self.iid_to_index(target_iid)
        if tgt_idx is None:
            self._drag_target_iid = None
            self._drag_action = ""
            self._clear_preview_row()
            return "break"
        if not (0 <= tgt_idx < len(groups)):
            return "break"
        tgt_g = groups[tgt_idx]
        tgt_key = format_vod_group_key(tgt_g)
        if any(is_group_descendant_or_self(tgt_key, src_key) for src_key in source_keys):
            self._drag_target_iid = None
            self._drag_action = ""
            self._clear_preview_row()
            msg = t("groups.drag_status_invalid", name=src_label, target=tgt_key)
            if self.hint_var is not None:
                self.hint_var.set(msg)
            self._show_ghost("⛔ " + msg, event.x_root, event.y_root)
            return "break"

        bbox = self.tree.bbox(target_iid)
        action = "into"
        if bbox and bbox[3] > 0:
            rel = (event.y - bbox[1]) / float(bbox[3])
            if rel < 0.25:
                action = "before"
            elif rel > 0.75:
                action = "after"
        self._drag_target_iid = target_iid
        self._drag_action = action
        if action == "into":
            msg = t("groups.drag_status_into", name=src_label, target=tgt_key)
            ghost_txt = msg
        elif action == "before":
            msg = t("groups.drag_status_before", name=src_label, target=tgt_key)
            ghost_txt = msg
        else:
            msg = t("groups.drag_status_after", name=src_label, target=tgt_key)
            ghost_txt = msg
        if self.hint_var is not None:
            self.hint_var.set(msg)
        self._place_preview_row(src_label, target_iid, action)
        self._show_ghost(ghost_txt, event.x_root, event.y_root)
        return "break"

    def _on_release(self, _event: tk.Event) -> Optional[str]:
        self.tree.configure(cursor="")
        self._hide_ghost()
        self._clear_preview_row()
        was_dragging = self._dragging
        src_indices = list(self._drag_indices)
        tgt_iid = self._drag_target_iid
        action = self._drag_action
        self._drag_iid = None
        self._drag_indices = []
        self._dragging = False
        self._drag_target_iid = None
        self._drag_action = ""
        if self.hint_var is not None and self.default_hint:
            self.hint_var.set(self.default_hint)
        if not was_dragging:
            return None
        if src_indices and action:
            tgt_idx = self.iid_to_index(tgt_iid) if tgt_iid else None
            self.on_drop(src_indices, tgt_idx, action)
        # 防止 Tk 原生 release 覆寫拖曳搬移前的多選狀態。
        return "break"

def _confirm_similar_tag_dialog(
    parent: tk.Misc,
    app: Any,
    kind_label: str,
    new_name: str,
    existing_name: str,
    score: float,
) -> str:
    """手動新增前偵測到相似既有標籤時的確認彈窗（回傳 'use_existing' / 'create_new' / 'cancel'）"""
    result = {"choice": "cancel"}
    dlg = tk.Toplevel(parent)
    dlg.title(tr_text(f"偵測到相似{kind_label}"))
    dlg.transient(parent)
    dlg.grab_set()
    dlg.resizable(False, False)

    box = ttk.Frame(dlg, padding=14)
    box.pack(fill="both", expand=True)

    def _pick(val: str) -> None:
        result["choice"] = val
        dlg.destroy()

    btn_row = ttk.Frame(box)
    btn_row.pack(side="bottom", fill="x", pady=(12, 0))
    ttk.Button(btn_row, text=f"✅ 直接套用「{existing_name}」", command=lambda: _pick("use_existing")).pack(side="left", padx=(0, 6))
    ttk.Button(btn_row, text=f"＋ 仍要建立「{new_name}」", command=lambda: _pick("create_new")).pack(side="left", padx=(0, 6))
    ttk.Button(btn_row, text="取消", command=lambda: _pick("cancel")).pack(side="right")

    pct = int(round(min(1.0, max(0.0, score)) * 100))
    ttk.Label(
        box,
        text=(
            f"偵測到與「{new_name}」高度相似的既有{kind_label}：\n\n"
            f"　　「{existing_name}」（相似度約 {pct}%）\n\n"
            f"要直接套用既有{kind_label}，還是仍要建立新{kind_label}？"
        ),
        justify="left",
        wraplength=420,
    ).pack(side="top", anchor="w")

    dlg.bind("<Escape>", lambda _e: _pick("cancel"))
    if hasattr(app, "_fit_dialog_to_content"):
        app._fit_dialog_to_content(dlg, min_w=440, max_w=640, min_h=170, max_h=340)
    dlg.wait_window()
    return result["choice"]


def _ask_group_delete_confirmation(parent: tk.Misc, app: Any, title: str, message: str) -> bool:
    """使用專屬分類刪除確認 Key，固定底列優先並對長清單自動啟用捲動檢視。"""
    answer = {"value": False}
    dlg = tk.Toplevel(parent)
    dlg.title(title)
    dlg.transient(parent)
    dlg.grab_set()
    box = ttk.Frame(dlg, padding=14)
    box.pack(fill="both", expand=True)

    def _finish(value: bool) -> None:
        answer["value"] = value
        dlg.destroy()

    buttons = ttk.Frame(box)
    buttons.pack(side="bottom", fill="x", pady=(12, 0))
    confirm = ttk.Button(buttons, text=t("groups.confirm_delete"), command=lambda: _finish(True))
    confirm._vtp_i18n_key = "groups.confirm_delete"
    confirm.pack(side="right", padx=(6, 0))
    cancel = ttk.Button(buttons, text=t("common.cancel"), command=lambda: _finish(False))
    cancel._vtp_i18n_key = "common.cancel"
    cancel.pack(side="right")

    raw_msg = str(message or "").strip()
    if raw_msg.count("\n") >= 5 or len(raw_msg) >= 260:
        scroll_outer, _txt, _sb = create_scrollable_readonly_text(box, raw_msg, min_lines=5, max_lines=14, width=68)
        scroll_outer.pack(side="top", fill="both", expand=True)
    else:
        ttk.Label(box, text=raw_msg, justify="left", wraplength=620).pack(side="top", anchor="w", fill="x")

    dlg.bind("<Escape>", lambda _event: _finish(False))
    dlg.protocol("WM_DELETE_WINDOW", lambda: _finish(False))
    if hasattr(app, "_fit_dialog_to_content"):
        app._fit_dialog_to_content(dlg, min_w=440, max_w=720, min_h=150, max_h=480)
    dlg.wait_window()
    return bool(answer["value"])


class VodGroupManagerDialog(tk.Toplevel):
    """本機直播庫自訂群組與顏色管理視窗（支援多層資料夾樹狀結構、滑鼠拖曳放入／拉出／排序、透明顯色與主畫面層級顯示設定）"""

    _TOP_LEVEL_LABEL = "（無，設為頂層資料夾）"

    def __init__(self, parent: tk.Misc, app: "ClipperApp") -> None:
        super().__init__(parent)
        self.parent_lib: Optional["VodLibraryWindow"] = (
            parent if hasattr(parent, "_refresh_group_controls") else None
        )
        self.app = app
        self.app._vod_group_manager_window = self
        self.title(tr_text("🎨 管理分類資料夾（樹狀結構 / 拖曳排序 / 透明顯色）"))
        self.geometry("780x610")
        self.minsize(680, 530)
        self.transient(parent)
        self.grab_set()

        self._selected_idx: Optional[int] = None
        self._tree_iid_to_key: Dict[str, str] = {}
        self._drag_helper: Optional[_FolderTreeDragHelper] = None
        self._undo_stack: List[tuple[List[dict[str, Any]], Dict[str, str]]] = []
        self._loading_form: bool = False
        self._restoring_sel: bool = False
        self._form_snapshot: Optional[tuple[str, str, str, str]] = None

        self.name_var = tk.StringVar()
        self.parent_var = tk.StringVar(value=self._TOP_LEVEL_LABEL)
        self.keywords_var = tk.StringVar()
        self.color_var = tk.StringVar(value="")  # 預設空字串＝透明顯色
        self._default_drag_hint = t("groups.drag_hint")
        self.drag_hint_var = tk.StringVar(value=self._default_drag_hint)
        self._default_bg = self.cget("bg")
        self._build_ui()
        for _v in (self.name_var, self.parent_var, self.keywords_var, self.color_var):
            _v.trace_add("write", self._update_apply_btn_state)
        self._reset_form_snapshot()
        self._refresh_list()
        self.bind("<Control-z>", self._undo_groups)
        self.bind("<Control-Z>", self._undo_groups)
        self.bind("<Escape>", self._request_close)
        self.protocol("WM_DELETE_WINDOW", self._request_close)
        self.app._fit_dialog_to_content(self, min_w=600, max_w=920, min_h=420, max_h=760)

    def _build_ui(self) -> None:
        list_frame = ttk.LabelFrame(
            self,
            text="現有資料夾階層（可展開／收合｜拖曳放入母資料夾、拉出或調整同層順位）",
        )
        list_frame.pack(fill="both", expand=True, padx=10, pady=(8, 4))

        tree_wrap = ttk.Frame(list_frame)
        tree_wrap.pack(fill="both", expand=True, padx=6, pady=(6, 4))

        self.tree = ttk.Treeview(
            tree_wrap,
            columns=("keywords", "color"),
            show="tree headings",
            height=9,
            selectmode="extended",
        )
        self.tree.heading("#0", text="資料夾名稱（樹狀階層）")
        self.tree.heading("keywords", text="自動分類關鍵字（主播名 / 別稱 / 子主題）")
        self.tree.heading("color", text="顏色")
        self.tree.column("#0", width=260, anchor="w")
        self.tree.column("keywords", width=340, anchor="w")
        self.tree.column("color", width=84, anchor="center", stretch=False)
        sb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Button-3>", self._on_right_click)
        self.tree.bind("<F2>", lambda _e: (self._quick_rename_selected(), "break")[1])
        self.tree.bind("<Alt-Up>", lambda _e: (self._move_selected(-1), "break")[1])
        self.tree.bind("<Alt-Down>", lambda _e: (self._move_selected(1), "break")[1])
        bind_tree_standard_shortcuts(
            self.tree,
            on_delete=self._delete_selected,
            get_all_iids=self._all_folder_iids,
        )
        self._drag_helper = _FolderTreeDragHelper(
            owner=self,
            tree=self.tree,
            get_groups=lambda: self.app.vod_groups,
            on_drop=self._apply_drag_drop,
            hint_var=self.drag_hint_var,
            default_hint=self._default_drag_hint,
        )
        enable_drag_multi_select(
            self.tree,
            exclude_drag=lambda _event: bool(self._drag_helper and self._drag_helper._dragging),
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

        edit_frame = ttk.LabelFrame(self, text="新增或編輯資料夾")
        edit_frame.pack(fill="x", padx=10, pady=4)

        row1 = ttk.Frame(edit_frame)
        row1.pack(fill="x", padx=8, pady=(6, 4))
        ttk.Label(row1, text="名稱：").pack(side="left")
        ttk.Entry(row1, textvariable=self.name_var, width=18).pack(side="left", padx=(4, 10))
        ttk.Label(row1, text="母資料夾：").pack(side="left")
        self.parent_cb = ttk.Combobox(
            row1,
            textvariable=self.parent_var,
            state="readonly",
            width=22,
        )
        self.parent_cb.pack(side="left", padx=(4, 10))
        self.color_preview = tk.Label(row1, text="透明", width=6, relief="groove", bd=1)
        setattr(self.color_preview, "_vtp_keep_colors", True)
        setattr(self.color_preview, "_vtp_i18n_skip", True)
        self.color_preview.pack(side="left", padx=(0, 4))
        ttk.Button(row1, text="🎨 調色盤", command=self._pick_custom_color).pack(side="left", padx=(0, 4))
        ttk.Button(row1, text="✕ 透明", command=lambda: self._set_color("")).pack(side="left")

        row_kw = ttk.Frame(edit_frame)
        row_kw.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Label(row_kw, text="自動匹配關鍵字(選填)：").pack(side="left")
        ttk.Entry(row_kw, textvariable=self.keywords_var).pack(side="left", fill="x", expand=True, padx=(4, 0))

        # 內建 8 個柔和馬卡龍快速色票（未選則維持透明）
        pal_row = ttk.Frame(edit_frame)
        pal_row.pack(fill="x", padx=8, pady=(0, 6))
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

        btn_row = ttk.Frame(edit_frame)
        btn_row.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Button(btn_row, text="＋ 新增資料夾", command=self._add_group).pack(side="left", padx=(0, 6))
        self.apply_btn = ttk.Button(btn_row, text="✓ 套用修改至選中資料夾", command=self._update_selected, state="disabled")
        self.apply_btn.pack(side="left", padx=(0, 6))
        ttk.Button(btn_row, text="刪除選中資料夾", command=self._delete_selected).pack(side="right")

        close_bar = ttk.Frame(self)
        close_bar.pack(fill="x", padx=10, pady=(4, 8))
        ttk.Button(
            close_bar,
            text="🔄 依目前階層重算全部分類",
            command=self._reclassify_all,
        ).pack(side="left")
        self.reclassify_status_var = tk.StringVar(value="")
        ttk.Label(
            close_bar,
            textvariable=self.reclassify_status_var,
            foreground="#15803d",
            font=("Microsoft JhengHei UI", 8),
        ).pack(side="left", padx=(8, 0))
        ttk.Button(close_bar, text="完成並關閉", command=self._request_close).pack(side="right")
        self._set_color("")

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
            self._set_color(self.color_var.get())
            self._refresh_list(select_idx=self._selected_idx)
            if self._selected_idx is not None and 0 <= self._selected_idx < len(self.app.vod_groups):
                g = self.app.vod_groups[self._selected_idx]
                g_name = str(g.get("name", "")).strip()
                g_parent = str(g.get("parent", "")).strip()
                self._loading_form = True
                try:
                    self.name_var.set(localize_builtin_name("vod_group", g_name))
                    self.parent_var.set(
                        localize_builtin_path("vod_group", g_parent) if g_parent else t("glossary.top_level")
                    )
                finally:
                    self._loading_form = False
                self._reset_form_snapshot()

    def _pick_custom_color(self) -> None:
        init_c = self.color_var.get().strip() or "#dbeafe"
        chosen = colorchooser.askcolor(color=init_c, title="選擇資料夾顏色", parent=self)
        if chosen and chosen[1]:
            self._set_color(str(chosen[1]))

    def _is_descendant_or_self(self, candidate_path: str, ancestor_path: str) -> bool:
        if not candidate_path or not ancestor_path:
            return False
        return candidate_path == ancestor_path or candidate_path.startswith(ancestor_path + VOD_GROUP_SEP)

    def _refresh_parent_choices(self, exclude_path: str = "") -> None:
        top_lbl = t("glossary.top_level")
        prev_canon = self._get_selected_parent_value()
        opts = [top_lbl]
        canon_keys: List[str] = []
        for g in self.app.vod_groups:
            k = format_vod_group_key(g)
            if not k:
                continue
            if exclude_path and self._is_descendant_or_self(k, exclude_path):
                continue
            if k not in canon_keys:
                canon_keys.append(k)
                opts.append(localize_builtin_path("vod_group", k))
        self.parent_cb._vtp_i18n_skip = True
        self.parent_cb.configure(values=opts)
        if prev_canon and prev_canon in canon_keys:
            self.parent_var.set(localize_builtin_path("vod_group", prev_canon))
        elif self.parent_var.get() not in opts:
            self.parent_var.set(top_lbl)

    def _get_selected_parent_value(self) -> str:
        raw = self.parent_var.get().strip()
        if not raw or raw in (self._TOP_LEVEL_LABEL, t("glossary.top_level")):
            return ""
        return canonicalize_builtin_path("vod_group", raw)

    def _all_folder_iids(self) -> List[str]:
        result: List[str] = []
        def collect(parent: str) -> None:
            for child in self.tree.get_children(parent):
                if child.isdigit():
                    result.append(child)
                collect(child)
        collect("")
        return result

    def _refresh_list(
        self,
        select_idx: Optional[int] = None,
        select_indices: Optional[Sequence[int]] = None,
    ) -> None:
        # 記住目前展開狀態
        open_state: dict[str, bool] = {}
        def _collect_open(node: str) -> None:
            for ch in self.tree.get_children(node):
                key = self._tree_iid_to_key.get(ch, "")
                if key:
                    open_state[key] = bool(self.tree.item(ch, "open"))
                _collect_open(ch)
        _collect_open("")

        for item in self.tree.get_children():
            self.tree.delete(item)
        self._tree_iid_to_key.clear()

        # 依層級深度由淺入深插入，確保父節點先存在（同層保持原始順序）
        key_to_iid: dict[str, str] = {}
        indexed = list(enumerate(self.app.vod_groups))
        remaining = list(indexed)
        max_rounds = len(remaining) + 2
        for _ in range(max_rounds):
            if not remaining:
                break
            next_rem: List[tuple[int, dict[str, Any]]] = []
            progressed = False
            for idx, g in remaining:
                gname = str(g.get("name", "")).strip()
                if not gname:
                    continue
                parent = str(g.get("parent", "")).strip()
                if parent and parent not in key_to_iid:
                    next_rem.append((idx, g))
                    continue
                parent_iid = key_to_iid.get(parent, "")
                iid = str(idx)
                gkey = format_vod_group_key(g)
                own_bg = str(g.get("color", "")).strip()
                bg = own_bg or resolve_vod_group_color(gkey, self.app.vod_groups)
                text_lbl = f"📁 {localize_builtin_name('vod_group', gname)}"
                tags: tuple[str, ...] = ()
                if bg:
                    tag = f"g_{idx}"
                    self.tree.tag_configure(tag, background=bg, foreground=_pick_contrast_fg(bg))
                    tags = (tag,)
                col_lbl = own_bg if own_bg else (tr_text("跟隨母色") if bg else t("dyn.transparent"))
                self.tree.insert(
                    parent_iid,
                    "end",
                    iid=iid,
                    text=text_lbl,
                    values=(g.get("keywords", ""), col_lbl),
                    tags=tags,
                    open=open_state.get(gkey, True),
                )
                key_to_iid[gkey] = iid
                self._tree_iid_to_key[iid] = gkey
                progressed = True
            if not progressed:
                # 孤立節點退回頂層，避免漏顯示
                for idx, g in next_rem:
                    gname = str(g.get("name", "")).strip()
                    iid = str(idx)
                    bg = str(g.get("color", "")).strip()
                    tags = ()
                    if bg:
                        tag = f"g_{idx}"
                        self.tree.tag_configure(tag, background=bg, foreground=_pick_contrast_fg(bg))
                        tags = (tag,)
                    self.tree.insert(
                        "",
                        "end",
                        iid=iid,
                        text=f"📁 {localize_builtin_name('vod_group', gname)}",
                        values=(g.get("keywords", ""), bg if bg else t("dyn.transparent")),
                        tags=tags,
                        open=True,
                    )
                    self._tree_iid_to_key[iid] = format_vod_group_key(g)
                break
            remaining = next_rem

        self._refresh_parent_choices()
        selected = list(select_indices or ())
        if select_idx is not None:
            selected = [select_idx]
        selected_iids = [str(i) for i in selected if 0 <= i < len(self.app.vod_groups) and self.tree.exists(str(i))]
        if selected_iids:
            self.tree.selection_set(selected_iids)
            self.tree.focus(selected_iids[0])
            self.tree.see(selected_iids[0])
            self._selected_idx = int(selected_iids[0])

    def _capture_form_snapshot(self) -> tuple[str, str, str, str]:
        return (
            self.name_var.get().strip(),
            self._get_selected_parent_value(),
            self.keywords_var.get().strip(),
            self.color_var.get().strip(),
        )

    def _reset_form_snapshot(self) -> None:
        self._form_snapshot = self._capture_form_snapshot()
        self._update_apply_btn_state()

    def _is_form_dirty(self) -> bool:
        if self._loading_form or self._form_snapshot is None:
            return False
        if self._selected_idx is None:
            # 尚未選取現有節點時，僅當使用者已輸入名稱或關鍵字才算有未套用草稿
            nm, _p, kw, col = self._capture_form_snapshot()
            return bool(nm or kw or col)
        return self._capture_form_snapshot() != self._form_snapshot

    def _update_apply_btn_state(self, *_args: object) -> None:
        if self._loading_form:
            return
        if hasattr(self, "apply_btn") and self.apply_btn.winfo_exists():
            can_apply = (self._selected_idx is not None) and (self._form_snapshot is not None) and (self._capture_form_snapshot() != self._form_snapshot)
            self.apply_btn.configure(state="normal" if can_apply else "disabled")

    def _push_undo(self) -> None:
        import copy as _copy

        self._undo_stack.append((_copy.deepcopy(self.app.vod_groups), _copy.deepcopy(self.app.vod_group_map)))
        if len(self._undo_stack) > 20:
            self._undo_stack = self._undo_stack[-20:]

    def _undo_groups(self, _event: Optional[tk.Event] = None) -> Optional[str]:
        focused = self.focus_get()
        if focused is not None and focused.winfo_class() in ("Entry", "TEntry", "Text", "TCombobox"):
            return None
        if not self._undo_stack:
            return None
        prev_groups, prev_map = self._undo_stack.pop()
        self.app.vod_groups = prev_groups
        self.app.vod_group_map = prev_map
        self._selected_idx = None
        self._loading_form = True
        try:
            self.name_var.set("")
            self.parent_var.set(self._TOP_LEVEL_LABEL)
            self.keywords_var.set("")
            self._set_color("")
        finally:
            self._loading_form = False
        self._reset_form_snapshot()
        self._sync_parent()
        if hasattr(self, "reclassify_status_var"):
            self.reclassify_status_var.set(tr_log(f"↩ 已復原上一步資料夾操作（剩餘 {len(self._undo_stack)} 步）"))
        return "break"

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
        self.destroy()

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
        if 0 <= target_idx < len(self.app.vod_groups):
            self._selected_idx = target_idx
            g = self.app.vod_groups[target_idx]
            g_name = str(g.get("name", "")).strip()
            g_parent = str(g.get("parent", "")).strip()
            g_key = format_vod_group_key(g)
            self._loading_form = True
            try:
                self._refresh_parent_choices(exclude_path=g_key)
                self.name_var.set(localize_builtin_name("vod_group", g_name))
                self.parent_var.set(
                    localize_builtin_path("vod_group", g_parent) if g_parent else t("glossary.top_level")
                )
                self.keywords_var.set(g.get("keywords", ""))
                self._set_color(str(g.get("color", "")).strip())
            finally:
                self._loading_form = False
            self._reset_form_snapshot()

    def _sync_parent(
        self,
        select_idx: Optional[int] = None,
        select_indices: Optional[Sequence[int]] = None,
    ) -> None:
        self.app._save_config()
        self._refresh_list(select_idx=select_idx, select_indices=select_indices)
        cur_grp = self.app.vod_group_map.get(self.app._current_vod_folder, "") if self.app._current_vod_folder else ""
        self.app._update_auto_group_badge(cur_grp)
        lib = self.parent_lib
        if lib is None or not lib.winfo_exists():
            lib = getattr(self.app, "_library_window", None)
        if lib is not None and lib.winfo_exists():
            lib._refresh_group_controls()
            lib._auto_classify_unassigned()
            lib._apply_filter()

    # ---------- 右鍵快速改色／透明與拖曳搬移 ----------
    def _quick_apply_color(self, idx: int, hex_c: str) -> None:
        if not (0 <= idx < len(self.app.vod_groups)):
            return
        self.app.vod_groups[idx]["color"] = (hex_c or "").strip()
        if self._selected_idx == idx:
            self._set_color(hex_c)
        self._sync_parent(select_idx=idx)

    def _quick_pick_color(self, idx: int) -> None:
        if not (0 <= idx < len(self.app.vod_groups)):
            return
        init_c = str(self.app.vod_groups[idx].get("color", "")).strip() or "#dbeafe"
        chosen = colorchooser.askcolor(color=init_c, title="變更資料夾顏色", parent=self)
        if chosen and chosen[1]:
            self._quick_apply_color(idx, str(chosen[1]))

    def _quick_rename_selected(self) -> None:
        if self._selected_idx is not None and 0 <= self._selected_idx < len(self.app.vod_groups):
            self._quick_rename_dialog(self._selected_idx)

    def _quick_rename_dialog(self, idx: int) -> None:
        """右鍵或 F2 快速重新命名資料夾（自動連動所有子孫與已歸類直播路徑）"""
        if not (0 <= idx < len(self.app.vod_groups)):
            return
        old_g = self.app.vod_groups[idx]
        old_name = str(old_g.get("name", "")).strip()
        old_parent = str(old_g.get("parent", "")).strip()
        old_key = format_vod_group_key(old_g)

        dlg = tk.Toplevel(self)
        dlg.title(tr_text("重新命名資料夾"))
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
            if any(i != idx and format_vod_group_key(g) == new_key for i, g in enumerate(self.app.vod_groups)):
                messagebox.showwarning(tr_log("提示"), tr_log(f"同層已存在同名資料夾「{new_key}」。"), parent=dlg)
                return
            self.app.vod_groups[idx]["name"] = new_name
            self._remap_subtree_paths(old_key, new_key)
            self.app.rename_vod_label_everywhere(old_name, new_name)
            dlg.destroy()
            self._sync_parent(select_idx=idx)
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
        """右鍵快速於指定母資料夾底下新增子資料夾（parent_key 為空則新增頂層資料夾）"""
        dlg = tk.Toplevel(self)
        dlg.title(tr_text("新增子資料夾" if parent_key else "新增頂層資料夾"))
        dlg.resizable(False, False)
        dlg.transient(self)
        dlg.grab_set()

        box = ttk.Frame(dlg, padding=12)
        box.pack(fill="both", expand=True)
        btn_f = ttk.Frame(box)
        btn_f.pack(side="bottom", fill="x", pady=(10, 0))
        loc_txt = f"母資料夾：{parent_key}" if parent_key else "位置：最頂層"
        ttk.Label(box, text=loc_txt, foreground="#1d4ed8", font=("Microsoft JhengHei UI", 9, "bold")).pack(anchor="w", pady=(0, 6))

        name_v = tk.StringVar()
        kw_v = tk.StringVar()
        ttk.Label(box, text="資料夾名稱：").pack(anchor="w")
        ent_name = ttk.Entry(box, textvariable=name_v, width=36)
        ent_name.pack(fill="x", pady=(2, 6))
        ttk.Label(box, text="自動匹配關鍵字（選填，逗號分隔）：").pack(anchor="w")
        ent_kw = ttk.Entry(box, textvariable=kw_v, width=36)
        ent_kw.pack(fill="x", pady=(2, 0))

        def _submit(_e: object = None) -> None:
            nm = name_v.get().strip()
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
                "keywords": kw_v.get().strip(),
            }
            new_key = format_vod_group_key(new_entry)
            if any(format_vod_group_key(g) == new_key for g in self.app.vod_groups):
                messagebox.showwarning(tr_log("提示"), tr_log(f"已存在同名資料夾「{new_key}」。"), parent=dlg)
                return
            # 新增前先掃描既有分類資料夾名稱相似度，防止產生重複碎片分類
            existing_names = [str(g.get("name", "")).strip() for g in self.app.vod_groups if g.get("name")]
            sim = find_similar_tag(nm, existing_names, threshold=0.8)
            if sim is not None:
                ex_name, score = sim
                choice = _confirm_similar_tag_dialog(dlg, self.app, "分類資料夾", nm, ex_name, score)
                if choice == "cancel":
                    return
                if choice == "use_existing":
                    match_idx = next(
                        (i for i, g in enumerate(self.app.vod_groups) if str(g.get("name", "")).strip() == ex_name),
                        None,
                    )
                    dlg.destroy()
                    self._sync_parent(select_idx=match_idx)
                    return
            ins_idx = len(self.app.vod_groups)
            if parent_key:
                last_fam = -1
                for i, g in enumerate(self.app.vod_groups):
                    if is_group_descendant_or_self(format_vod_group_key(g), parent_key):
                        last_fam = i
                if last_fam >= 0:
                    ins_idx = last_fam + 1
            self.app.vod_groups.insert(ins_idx, new_entry)
            dlg.destroy()
            self._sync_parent(select_idx=ins_idx)

        ttk.Button(btn_f, text="＋ 新增", command=_submit).pack(side="left")
        ttk.Button(btn_f, text="取消", command=dlg.destroy).pack(side="right")
        ent_name.bind("<Return>", _submit)
        ent_kw.bind("<Return>", _submit)
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        if hasattr(self.app, "_fit_dialog_to_content"):
            self.app._fit_dialog_to_content(dlg, min_w=400, max_w=560, min_h=190, max_h=300)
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
        if not (0 <= idx < len(self.app.vod_groups)):
            return
        if row not in self.tree.selection():
            self.tree.selection_set(row)
            self._on_select()
        g = self.app.vod_groups[idx]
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

    def _remap_subtree_paths(self, old_root_key: str, new_root_key: str) -> None:
        remap_group_subtree_paths(self.app.vod_groups, old_root_key, new_root_key, group_map=self.app.vod_group_map)

    def _apply_drag_drop(self, src_indices: Any, tgt_idx: Optional[int], action: str) -> None:
        if isinstance(src_indices, int):
            src_indices = [src_indices]
        groups = self.app.vod_groups
        roots = sorted(set(i for i in src_indices if 0 <= i < len(groups)))
        roots = [
            i for i in roots
            if not any(i != j and is_group_descendant_or_self(format_vod_group_key(groups[i]), format_vod_group_key(groups[j])) for j in roots)
        ]
        if action == "into":
            dest_parent = format_vod_group_key(groups[tgt_idx]) if tgt_idx is not None else ""
        elif action in ("before", "after") and tgt_idx is not None:
            dest_parent = str(groups[tgt_idx].get("parent", "")).strip()
        else:
            dest_parent = ""
        moved_keys = [
            (f"{dest_parent}{VOD_GROUP_SEP}{groups[i].get('name', '')}" if dest_parent else str(groups[i].get("name", "")).strip())
            for i in roots
        ]
        self._push_undo()
        ok, new_pos, err = move_group_subtrees(
            self.app.vod_groups,
            src_indices,
            tgt_idx,
            action,
            group_map=self.app.vod_group_map,
        )
        if not ok:
            if err:
                messagebox.showwarning(tr_log("提示"), err, parent=self)
            return
        new_selection = [i for i, g in enumerate(self.app.vod_groups) if format_vod_group_key(g) in moved_keys]
        self._sync_parent(select_indices=new_selection or ([new_pos] if new_pos is not None else None))

    def _move_selected(self, delta: int) -> None:
        if self._selected_idx is None or not (0 <= self._selected_idx < len(self.app.vod_groups)):
            messagebox.showinfo(tr_log("提示"), tr_log("請先在樹狀清單點選一個要調整順序的資料夾。"), parent=self)
            return
        src_idx = self._selected_idx
        src_parent = str(self.app.vod_groups[src_idx].get("parent", "")).strip()
        # 找出所有同層兄弟的索引
        siblings = [
            i for i, g in enumerate(self.app.vod_groups)
            if str(g.get("parent", "")).strip() == src_parent
        ]
        if src_idx not in siblings:
            return
        pos = siblings.index(src_idx)
        target_pos = pos + delta
        if not (0 <= target_pos < len(siblings)):
            return
        tgt_idx = siblings[target_pos]
        self._apply_drag_drop(src_idx, tgt_idx, "before" if delta < 0 else "after")

    def _outdent_selected(self) -> None:
        """將選中資料夾往外拉出一層（移至祖父資料夾底下或頂層）"""
        if self._selected_idx is None or not (0 <= self._selected_idx < len(self.app.vod_groups)):
            messagebox.showinfo(tr_log("提示"), tr_log("請先點選一個要拉出的子資料夾。"), parent=self)
            return
        src_idx = self._selected_idx
        cur_parent = str(self.app.vod_groups[src_idx].get("parent", "")).strip()
        if not cur_parent:
            return
        grand_parent, _ = split_vod_group_key(cur_parent)
        if not grand_parent:
            # 拉出到頂層，排在原父資料夾之後
            parent_idx = next(
                (i for i, g in enumerate(self.app.vod_groups) if format_vod_group_key(g) == cur_parent),
                None,
            )
            if parent_idx is not None:
                self._apply_drag_drop(src_idx, parent_idx, "after")
            else:
                self._apply_drag_drop(src_idx, None, "to_root")
        else:
            gp_idx = next(
                (i for i, g in enumerate(self.app.vod_groups) if format_vod_group_key(g) == grand_parent),
                None,
            )
            if gp_idx is not None:
                self._apply_drag_drop(src_idx, gp_idx, "into")
            else:
                self._apply_drag_drop(src_idx, None, "to_root")

    def _move_selected_top(self) -> None:
        if self._selected_idx is None or not (0 <= self._selected_idx < len(self.app.vod_groups)):
            messagebox.showinfo(tr_log("提示"), tr_log("請先點選一個要移至頂層的資料夾。"), parent=self)
            return
        src_idx = self._selected_idx
        if len(self.app.vod_groups) > 1 and src_idx != 0:
            self._apply_drag_drop(src_idx, 0, "before")
        else:
            self._apply_drag_drop(src_idx, None, "to_root")

    def _reclassify_all(self) -> None:
        if not self.app.auto_group_enabled_var.get():
            messagebox.showinfo(tr_log("提示"), tr_log("目前自動分類為關閉狀態，請先開啟後再重算。"), parent=self)
            return
        total, matched = self.app.reclassify_all_vod_groups()
        self._refresh_list()
        msg = tr_log(f"✓ 已重新分類完成：共掃描 {total} 場，成功歸類 {matched} 場")
        if hasattr(self, "reclassify_status_var"):
            self.reclassify_status_var.set(msg)
        self.app.log(tr_log(f"[自動分類] {msg}"))

    def _add_group(self) -> bool:
        name = canonicalize_builtin_name("vod_group", self.name_var.get().strip())
        parent = self._get_selected_parent_value()
        if not name:
            messagebox.showwarning(tr_log("提示"), tr_log("請輸入資料夾名稱（例如：主播、冰霧、快打旋風6、日語歌回）。"), parent=self)
            return False
        if VOD_GROUP_SEP.strip() in name:
            messagebox.showwarning(tr_log("提示"), tr_log("名稱請勿包含「/」符號，多層結構請使用「母資料夾」下拉選單或直接滑鼠拖曳。"), parent=self)
            return False
        new_entry: dict[str, Any] = {
            "name": name,
            "parent": parent,
            "color": self.color_var.get().strip(),
            "keywords": self.keywords_var.get().strip(),
        }
        new_key = format_vod_group_key(new_entry)
        if any(format_vod_group_key(g) == new_key for g in self.app.vod_groups):
            messagebox.showwarning(tr_log("提示"), tr_log(f"已存在同名資料夾「{new_key}」，請改用其他名稱或點選修改。"), parent=self)
            return False
        self._push_undo()
        insert_idx = len(self.app.vod_groups)
        if parent:
            last_family = -1
            for i, g in enumerate(self.app.vod_groups):
                if self._is_descendant_or_self(format_vod_group_key(g), parent):
                    last_family = i
            if last_family >= 0:
                insert_idx = last_family + 1
        self.app.vod_groups.insert(insert_idx, new_entry)
        self._loading_form = True
        try:
            self.name_var.set("")
            self.keywords_var.set("")
            self._set_color("")  # 新建下一個時恢復預設透明
        finally:
            self._loading_form = False
        self._reset_form_snapshot()
        self._sync_parent(select_idx=insert_idx)
        return True

    def _update_selected(self) -> bool:
        if self._selected_idx is None or not (0 <= self._selected_idx < len(self.app.vod_groups)):
            messagebox.showinfo(tr_log("提示"), tr_log("請先在上方樹狀清單點選一個要修改的資料夾。"), parent=self)
            return False
        new_name = canonicalize_builtin_name("vod_group", self.name_var.get().strip())
        new_parent = self._get_selected_parent_value()
        if not new_name:
            messagebox.showwarning(tr_log("提示"), tr_log("資料夾名稱不可空白。"), parent=self)
            return False
        if VOD_GROUP_SEP.strip() in new_name:
            messagebox.showwarning(tr_log("提示"), tr_log("名稱請勿包含「/」符號。"), parent=self)
            return False
        old_g = self.app.vod_groups[self._selected_idx]
        old_name = str(old_g.get("name", "")).strip()
        old_key = format_vod_group_key(old_g)
        if new_parent and self._is_descendant_or_self(new_parent, old_key):
            messagebox.showwarning(tr_log("提示"), tr_log("不能將資料夾放入自己或自己的子資料夾底下。"), parent=self)
            return False

        updated: dict[str, Any] = {
            "name": new_name,
            "parent": new_parent,
            "color": self.color_var.get().strip(),
            "keywords": self.keywords_var.get().strip(),
        }
        new_key = format_vod_group_key(updated)
        if new_key != old_key and any(
            i != self._selected_idx and format_vod_group_key(g) == new_key
            for i, g in enumerate(self.app.vod_groups)
        ):
            messagebox.showwarning(tr_log("提示"), tr_log(f"已有其他資料夾使用「{new_key}」。"), parent=self)
            return False

        self._push_undo()
        self.app.vod_groups[self._selected_idx] = updated
        if new_key != old_key:
            self._remap_subtree_paths(old_key, new_key)
        if new_name != old_name:
            self.app.rename_vod_label_everywhere(old_name, new_name)
        self._reset_form_snapshot()
        self._sync_parent(select_idx=self._selected_idx)
        return True

    def _delete_selected(self) -> None:
        indices = group_tree_indices_from_selection(
            self.tree.selection(), lambda iid: int(iid) if iid.isdigit() else None, len(self.app.vod_groups)
        )
        if not indices and self._selected_idx is not None and 0 <= self._selected_idx < len(self.app.vod_groups):
            indices = [self._selected_idx]
        if not indices:
            return
        names = [format_vod_group_key(self.app.vod_groups[i]) for i in indices]
        selected_ids = {id(self.app.vod_groups[i]) for i in indices}
        preview = "\n".join(f"• {name}" for name in names[:10])
        if len(names) > 10:
            preview += f"\n…以及其他 {len(names) - 10} 個資料夾"
        if not _ask_group_delete_confirmation(
            self, self.app, t("groups.confirm_delete"),
            t("groups.confirm_delete_message", count=len(names), folders=preview),
        ):
            return
        self._push_undo()
        current_indices = [i for i, group in enumerate(self.app.vod_groups) if id(group) in selected_ids]
        delete_group_indices(self.app.vod_groups, current_indices, self.app.vod_group_map)
        self._selected_idx = None
        self._loading_form = True
        try:
            self.name_var.set("")
            self.parent_var.set(self._TOP_LEVEL_LABEL)
            self.keywords_var.set("")
            self._set_color("")
        finally:
            self._loading_form = False
        self._reset_form_snapshot()
        self._sync_parent()

class VodTagsEditDialog(tk.Toplevel):
    """主播與遊戲／類型標籤編輯視窗（支援單／多選 Clip 精準貼主播標籤，或一次套用至整場全部 Clip）"""

    def __init__(
        self,
        parent: tk.Misc,
        app: "ClipperApp",
        *,
        folder_name: str,
        title: str = "",
        init_streamers: Sequence[str] = (),
        init_tags: Sequence[str] = (),
        selected_clip_count: int = 0,
        total_clip_count: int = 0,
        on_saved: Optional[Callable[[List[str], List[str], str], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.app = app
        self.folder_name = folder_name
        self.on_saved = on_saved
        self.selected_clip_count = int(selected_clip_count)
        self.total_clip_count = int(total_clip_count)
        self.title(tr_text("管理標籤（出演主播 ＋ 遊戲／類型）"))
        self.transient(parent)
        self.grab_set()

        hdr = ttk.Frame(self)
        hdr.pack(fill="x", padx=12, pady=(10, 4))
        disp_t = (title or folder_name)[:64]
        ttk.Label(hdr, text=tr_text(f"直播：{disp_t}"), font=("Microsoft JhengHei UI", 9, "bold")).pack(anchor="w")

        # 若從主畫面開啟且候選清單有選取 Clip，提供明確的「只貼已選 Clip」vs「全部 Clip 一起改」切換
        default_scope = "selected_clips" if (selected_clip_count > 0 and selected_clip_count < max(1, total_clip_count)) else "all_clips"
        self.apply_scope_var = tk.StringVar(value=default_scope)
        if selected_clip_count > 0:
            scope_row = ttk.Frame(hdr)
            scope_row.pack(fill="x", pady=(4, 0))
            ttk.Label(scope_row, text=tr_text("套用範圍："), font=("Microsoft JhengHei UI", 8, "bold")).pack(side="left")
            ttk.Radiobutton(
                scope_row,
                text=tr_text(f"僅貼給已選取的 {selected_clip_count} 支 Clip"),
                value="selected_clips",
                variable=self.apply_scope_var,
            ).pack(side="left", padx=(4, 12))
            ttk.Radiobutton(
                scope_row,
                text=tr_text(f"整場直播與全部 {total_clip_count} 支 Clip 一起修改"),
                value="all_clips",
                variable=self.apply_scope_var,
            ).pack(side="left")
        else:
            ttk.Label(
                hdr,
                text=tr_text("未選取特定 Clip 時，直接修改將套用至整場直播與所有 Clip（想針對特定片段請先 Ctrl/Shift 選取 Clip）。"),
                foreground="#555",
                font=("Microsoft JhengHei UI", 8),
                wraplength=680,
                justify="left",
            ).pack(anchor="w", pady=(2, 0))

        # 先固定底部操作列與提示列，確保視窗在任何尺寸或語言下底部按鈕皆完整可見
        btn_bar = ttk.Frame(self)
        btn_bar.pack(side="bottom", fill="x", padx=12, pady=(6, 10))
        self.cancel_btn = ttk.Button(btn_bar, text=tr_text("取消"), command=self._request_close)
        self.cancel_btn.pack(side="right")
        self.save_btn = ttk.Button(
            btn_bar,
            text=tr_text("✓ 儲存變更"),
            command=self._save,
            style="Primary.TButton",
            state="disabled",
        )
        self.save_btn.pack(side="right", padx=(0, 6))

        ttk.Label(
            self,
            text=tr_text("提示：點擊左側 ☐/☑ 或雙擊勾選套用（按「✓ 儲存變更」生效）；「改名」與「刪除已選」（Delete）會立即更新全域標籤庫。"),
            foreground="#666",
            font=("Microsoft JhengHei UI", 8),
            wraplength=680,
            justify="left",
        ).pack(side="bottom", anchor="w", padx=12, pady=(2, 0))

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=12, pady=6)
        body.columnconfigure(0, weight=1, uniform="tag_col")
        body.columnconfigure(1, weight=1, uniform="tag_col")
        body.rowconfigure(0, weight=1)

        self.streamer_vars: Dict[str, tk.BooleanVar] = {}
        self.tag_vars: Dict[str, tk.BooleanVar] = {}

        def _build_tag_column(
            col_idx: int,
            frame_title: str,
            items: List[str],
            checked_set: set[str],
            vars_map: Dict[str, tk.BooleanVar],
            add_label: str,
            kind_label: str,
            on_delete_fn: Callable[[str], None],
        ) -> tuple[ttk.Treeview, tk.StringVar]:
            lf = ttk.LabelFrame(body, text=frame_title)
            lf.grid(row=0, column=col_idx, sticky="nsew", padx=(0, 6) if col_idx == 0 else (6, 0))

            # 上方乾淨的雙欄清單（支援點擊勾選框切換 ☑/☐、滑鼠拖曳／Ctrl／Shift 多選、Delete 批次刪除）
            tv_wrap = ttk.Frame(lf)
            tv_wrap.pack(fill="both", expand=True, padx=6, pady=(6, 4))
            tv = ttk.Treeview(
                tv_wrap,
                columns=("chk", "name"),
                show="headings",
                selectmode="extended",
                height=9,
            )
            enable_drag_multi_select(tv, exclude_drag=lambda ev: tv.identify_column(ev.x) == "#1")
            tv.heading("chk", text=tr_text("套用"))
            tv.heading("name", text=tr_text(f"{kind_label}（可拖曳／Ctrl 多選管理）"))
            tv.column("chk", width=48, minwidth=44, stretch=False, anchor="center")
            tv.column("name", width=240, anchor="w")
            sb = ttk.Scrollbar(tv_wrap, orient="vertical", command=tv.yview)
            tv.configure(yscrollcommand=sb.set)
            tv.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")

            for name in items:
                v = tk.BooleanVar(value=(name in checked_set))
                vars_map[name] = v
                disp_name = localize_builtin_name("tag", name) if col_idx == 1 else name
                tv.insert("", "end", iid=name, values=("☑" if v.get() else "☐", disp_name))

            drag_anchor: List[Optional[str]] = [None]

            def _toggle_item(iid: str) -> None:
                v = vars_map.get(iid)
                if v is None:
                    return
                nv = not bool(v.get())
                v.set(nv)
                tv.set(iid, "chk", "☑" if nv else "☐")
                self._update_dirty_state()

            def _on_press(ev: tk.Event) -> Optional[str]:
                row = tv.identify_row(ev.y)
                col = tv.identify_column(ev.x)
                if not row:
                    drag_anchor[0] = None
                    return None
                if col == "#1":
                    _toggle_item(row)
                    drag_anchor[0] = None
                    return "break"
                drag_anchor[0] = row
                return None

            def _on_drag(ev: tk.Event) -> None:
                if not drag_anchor[0]:
                    return
                cur = tv.identify_row(ev.y)
                if not cur:
                    return
                all_ids = list(tv.get_children())
                if drag_anchor[0] in all_ids and cur in all_ids:
                    i1 = all_ids.index(drag_anchor[0])
                    i2 = all_ids.index(cur)
                    lo, hi = (i1, i2) if i1 <= i2 else (i2, i1)
                    tv.selection_set(all_ids[lo : hi + 1])

            def _on_double(ev: tk.Event) -> str:
                row = tv.identify_row(ev.y)
                if row:
                    _toggle_item(row)
                return "break"

            def _on_space(_ev: tk.Event) -> str:
                for iid in tv.selection():
                    _toggle_item(iid)
                return "break"

            tv.bind("<ButtonPress-1>", _on_press)
            tv.bind("<Double-1>", _on_double)
            tv.bind("<space>", _on_space)

            # 集中操作列（改名／批次刪除，不放在每個項目旁破壞畫面）
            act_row = ttk.Frame(lf)
            act_row.pack(fill="x", padx=6, pady=(0, 4))

            def _rename_selected() -> None:
                sel = list(tv.selection())
                if len(sel) != 1:
                    messagebox.showinfo(tr_log("提示"), tr_log(f"請先點選 1 個要修改的{kind_label}。"), parent=self)
                    return
                old_n = sel[0]
                new_n = simpledialog.askstring(
                    f"修改{kind_label}",
                    f"將{kind_label}「{old_n}」修改為：",
                    initialvalue=old_n,
                    parent=self,
                )
                if new_n is None:
                    return
                new_n = new_n.strip()
                if col_idx == 1:
                    new_n = canonicalize_builtin_name("tag", new_n)
                if not new_n or new_n == old_n:
                    return
                if new_n in vars_map:
                    messagebox.showwarning(tr_log("名稱重複"), tr_log(f"{kind_label}「{new_n}」已存在。"), parent=self)
                    return
                self.app.rename_vod_label_everywhere(old_n, new_n)
                self.app._save_config()
                if self.app._library_window and self.app._library_window.winfo_exists():
                    try:
                        self.app._library_window._refresh_group_controls()
                        self.app._library_window._apply_filter()
                    except Exception:
                        pass
                idx_pos = tv.index(old_n)
                var = vars_map.pop(old_n)
                vars_map[new_n] = var
                tv.delete(old_n)
                disp_new = localize_builtin_name("tag", new_n) if col_idx == 1 else new_n
                tv.insert("", idx_pos, iid=new_n, values=("☑" if var.get() else "☐", disp_new))
                tv.selection_set(new_n)
                self._remap_initial_snapshot_label(col_idx, old_n, new_n)
                self._update_dirty_state()

            def _delete_selected(_ev: object = None) -> None:
                sel = list(tv.selection())
                if not sel:
                    messagebox.showinfo(tr_log("提示"), tr_log(f"請先選取（可拖曳／Ctrl 多選）要刪除的{kind_label}。"), parent=self)
                    return
                preview = "、".join(sel[:6]) + (f"…等共 {len(sel)} 項" if len(sel) > 6 else "")
                if not messagebox.askyesno(
                    tr_log(f"刪除{kind_label}"),
                    tr_log(f"確定要永久移除以下 {len(sel)} 個{kind_label}嗎？\n\n{preview}\n\n（會一併自所有已標記直播清單中移除）"),
                    parent=self,
                ):
                    return
                for name in sel:
                    on_delete_fn(name)
                    vars_map.pop(name, None)
                    if tv.exists(name):
                        tv.delete(name)
                    self._remap_initial_snapshot_label(col_idx, name, None)
                self._update_dirty_state()

            tv.bind("<Delete>", _delete_selected)

            ttk.Button(act_row, text=tr_text("改名"), command=_rename_selected).pack(side="left", padx=(0, 4))
            ttk.Button(act_row, text=tr_text("刪除已選"), command=_delete_selected).pack(side="left")

            # 底部快速新增列（輸入後按 Enter 或點儲存變更皆會加入並自動勾選）
            add_row = ttk.Frame(lf)
            add_row.pack(fill="x", padx=6, pady=(0, 6))
            ttk.Label(add_row, text=add_label).pack(side="left")
            extra_var = tk.StringVar()
            ent = ttk.Entry(add_row, textvariable=extra_var)
            ent.pack(side="left", fill="x", expand=True, padx=(4, 0))

            def _quick_add(_ev: object = None) -> str:
                added = False
                for ex in self._split_extras(extra_var.get()):
                    target_name = canonicalize_builtin_name("tag", ex) if col_idx == 1 else ex
                    if target_name not in vars_map:
                        sim = find_similar_tag(target_name, list(vars_map.keys()), threshold=0.8)
                        if sim is not None:
                            ex_name, score = sim
                            choice = _confirm_similar_tag_dialog(self, self.app, kind_label, target_name, ex_name, score)
                            if choice == "cancel":
                                continue
                            if choice == "use_existing":
                                target_name = ex_name
                    if target_name not in vars_map:
                        v = tk.BooleanVar(value=True)
                        vars_map[target_name] = v
                        disp_target = localize_builtin_name("tag", target_name) if col_idx == 1 else target_name
                        tv.insert("", "end", iid=target_name, values=("☑", disp_target))
                        tv.see(target_name)
                        added = True
                    else:
                        vars_map[target_name].set(True)
                        if tv.exists(target_name):
                            tv.set(target_name, "chk", "☑")
                        added = True
                if added:
                    extra_var.set("")
                    self._update_dirty_state()
                return "break"

            ent.bind("<Return>", _quick_add)
            return tv, extra_var

        # 左欄：出演主播
        all_streamers: List[str] = []
        for s in list(init_streamers) + self.app.list_all_known_streamers():
            ss = str(s or "").strip()
            if ss and ss not in all_streamers:
                all_streamers.append(ss)
        self._streamer_tree, self.extra_streamers_var = _build_tag_column(
            0,
            "出演主播（點擊 ☑ 勾選）",
            all_streamers,
            set(init_streamers),
            self.streamer_vars,
            "新增主播：",
            "主播標籤",
            self.app.delete_streamer_tag_everywhere,
        )

        # 右欄：遊戲／類型標籤
        all_tags: List[str] = []
        for t in list(init_tags) + self.app.list_all_game_tags():
            tt = str(t or "").strip()
            if tt and tt not in all_tags:
                all_tags.append(tt)
        self._tag_tree, self.extra_tags_var = _build_tag_column(
            1,
            "遊戲／直播類型標籤（點擊 ☑ 勾選）",
            all_tags,
            set(init_tags),
            self.tag_vars,
            "新增標籤：",
            "遊戲／類型標籤",
            self.app.delete_game_tag_everywhere,
        )

        self._initial_snapshot = self._capture_snapshot()
        self.apply_scope_var.trace_add("write", self._update_dirty_state)
        self.extra_streamers_var.trace_add("write", self._update_dirty_state)
        self.extra_tags_var.trace_add("write", self._update_dirty_state)
        self._update_dirty_state()
        self.protocol("WM_DELETE_WINDOW", self._request_close)
        self.bind("<Escape>", self._request_close)
        if hasattr(self.app, "_fit_dialog_to_content"):
            self.app._fit_dialog_to_content(self, min_w=740, max_w=920, min_h=520, max_h=680)

    def refresh_i18n(self) -> None:
        """語系切換時即時更新內建類型標籤的顯示名稱（不變動底層 Canonical Key）。"""
        if not self.winfo_exists():
            return
        tv = getattr(self, "_tag_tree", None)
        if tv is not None:
            for iid in tv.get_children():
                chk = "☑" if bool(self.tag_vars.get(iid).get()) else "☐" if iid in self.tag_vars else "☐"
                tv.item(iid, values=(chk, localize_builtin_name("tag", iid)))

    def _remap_initial_snapshot_label(self, col_idx: int, old_name: str, new_name: Optional[str]) -> None:
        if not hasattr(self, "_initial_snapshot"):
            return
        init_s, init_t, ex_s, ex_t, scope = self._initial_snapshot
        if col_idx == 0:
            items = [x for x in init_s if x != old_name]
            if new_name and old_name in init_s and new_name not in items:
                items.append(new_name)
            init_s = tuple(sorted(items))
        else:
            items = [x for x in init_t if x != old_name]
            if new_name and old_name in init_t and new_name not in items:
                items.append(new_name)
            init_t = tuple(sorted(items))
        self._initial_snapshot = (init_s, init_t, ex_s, ex_t, scope)

    def _capture_snapshot(self) -> tuple[Any, ...]:
        streamers = tuple(sorted(k for k, v in self.streamer_vars.items() if bool(v.get())))
        tags = tuple(sorted(k for k, v in self.tag_vars.items() if bool(v.get())))
        return (
            streamers,
            tags,
            self.extra_streamers_var.get().strip(),
            self.extra_tags_var.get().strip(),
            self.apply_scope_var.get(),
        )

    def _is_dirty(self) -> bool:
        return self._capture_snapshot() != self._initial_snapshot

    def _update_dirty_state(self, *_args: object) -> None:
        if hasattr(self, "save_btn") and self.save_btn.winfo_exists():
            self.save_btn.configure(state="normal" if self._is_dirty() else "disabled")

    def _request_close(self, _event: object = None) -> None:
        if self._is_dirty():
            from ui_theme import ask_unsaved_changes_three_way

            ans = ask_unsaved_changes_three_way(self)
            if ans is None:
                return
            if ans is True:
                self._save()
                return
        self.destroy()

    def _split_extras(self, raw: str) -> List[str]:
        s = (raw or "").replace("，", ",").replace("、", ",")
        return [x.strip() for x in s.split(",") if x.strip()]

    def _resolve_extra_tag(self, raw_tag: str, existing_pool: Sequence[str], kind_label: str) -> Optional[str]:
        if raw_tag in existing_pool:
            return raw_tag
        sim = find_similar_tag(raw_tag, existing_pool, threshold=0.8)
        if sim is not None:
            ex_name, score = sim
            choice = _confirm_similar_tag_dialog(self, self.app, kind_label, raw_tag, ex_name, score)
            if choice == "cancel":
                return None
            if choice == "use_existing":
                return ex_name
        return raw_tag

    def _save(self) -> None:
        streamers = [k for k, v in self.streamer_vars.items() if bool(v.get())]
        for ex in self._split_extras(self.extra_streamers_var.get()):
            resolved = self._resolve_extra_tag(ex, list(self.streamer_vars.keys()), "主播標籤")
            if resolved and resolved not in streamers:
                streamers.append(resolved)
        tags = [k for k, v in self.tag_vars.items() if bool(v.get())]
        for ex in self._split_extras(self.extra_tags_var.get()):
            resolved = self._resolve_extra_tag(ex, list(self.tag_vars.keys()), "遊戲／類型標籤")
            if resolved and resolved not in tags:
                tags.append(resolved)
        scope = self.apply_scope_var.get() if self.selected_clip_count > 0 else "all_clips"
        if scope == "all_clips":
            self.app.set_vod_meta_tags(self.folder_name, streamers, tags)
        else:
            # 僅貼給選取的 Clip 時，仍保留整場既有預設人員，但把新遊戲標籤與新認識人員同步起來
            cur_s, _cur_t = self.app.get_vod_meta_tags(self.folder_name)
            self.app.set_vod_meta_tags(self.folder_name, cur_s or streamers, tags)
        if self.on_saved is not None:
            self.on_saved(streamers, tags, scope)
        self.destroy()

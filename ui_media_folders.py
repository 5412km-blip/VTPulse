"""ui_media_folders.py - 分頁 4（影片）與分頁 5（圖片／GIF）共用的實體子資料夾分類與安全檔案操作模組。

設計重點：
1. 嚴格路徑正規化與驗證（上限 5 層，拒絕路徑穿越、非法字元、尾端句點／空白與 Windows 保留裝置名）。
2. 全流程複用 auth_cdp.is_symlink_or_reparse_point 防禦符號連結與 Windows NTFS 接合點。
3. 提供可重用左側資料夾樹元件 MediaFolderTreePanel（獨立實例供分頁 4 與分頁 5 使用），
   支援單選／Ctrl／Shift 多選聯集篩選、資料夾樹內拖曳調整階層、右側清單拖曳實體搬移歸類與安全刪夾防呆。
"""

from __future__ import annotations

import errno
import os
import re
import shutil
import stat
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from tkinter import colorchooser, messagebox, ttk
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from auth_cdp import is_symlink_or_reparse_point
from i18n import t
from ui_theme import (
    bind_tree_standard_shortcuts,
    create_scrollable_readonly_text,
    enable_drag_multi_select,
    get_theme_palette,
    style_toplevel_window,
)

MEDIA_FOLDER_SEP = " / "
MAX_MEDIA_FOLDER_DEPTH = 5
BUILTIN_ALL_KEY = "__all__"
BUILTIN_ROOT_KEY = "__root__"

FOLDER_COLOR_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
DEFAULT_NEUTRAL_FOLDER_ICON_COLOR = "#94A3B8"
FOLDER_COLOR_PRESETS: Tuple[Tuple[str, str], ...] = (
    ("media_folder.color_red", "#EF4444"),
    ("media_folder.color_coral", "#F97316"),
    ("media_folder.color_amber", "#F59E0B"),
    ("media_folder.color_emerald", "#10B981"),
    ("media_folder.color_teal", "#14B8A6"),
    ("media_folder.color_sky", "#0EA5E9"),
    ("media_folder.color_indigo", "#6366F1"),
    ("media_folder.color_violet", "#8B5CF6"),
    ("media_folder.color_pink", "#EC4899"),
    ("media_folder.color_cocoa", "#8B5A2B"),
    ("media_folder.color_slate", "#64748B"),
    ("media_folder.color_lime", "#84CC16"),
)

_WINDOWS_RESERVED_DEVICE_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "COM2",
        "COM3",
        "COM4",
        "COM5",
        "COM6",
        "COM7",
        "COM8",
        "COM9",
        "LPT1",
        "LPT2",
        "LPT3",
        "LPT4",
        "LPT5",
        "LPT6",
        "LPT7",
        "LPT8",
        "LPT9",
    }
)
_INVALID_SEGMENT_CHARS = frozenset('/\\:$*?"<>|')
_WIN_FILE_ATTRIBUTE_HIDDEN = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0x0002)
_WIN_FILE_ATTRIBUTE_SYSTEM = getattr(stat, "FILE_ATTRIBUTE_SYSTEM", 0x0004)
_FOLDER_SPLIT_RE = re.compile(r" / |/")
_MAX_SEGMENT_LENGTH = 120


def _path_key_lower(path: Path) -> str:
    try:
        return str(path.resolve(strict=False)).lower()
    except OSError:
        return str(path).lower()


def _is_hidden_or_temp_entry(path: Path, name: Optional[str] = None) -> bool:
    """判斷目錄或檔案是否為隱藏、系統或點號開頭暫存項目。"""
    nm = name if name is not None else path.name
    if not nm or nm.startswith("."):
        return True
    if os.name == "nt":
        try:
            st = os.lstat(str(path))
            attrs = getattr(st, "st_file_attributes", 0)
            if attrs and (attrs & (_WIN_FILE_ATTRIBUTE_HIDDEN | _WIN_FILE_ATTRIBUTE_SYSTEM)):
                return True
        except OSError:
            return True
    return False


def validate_folder_segment(segment: str) -> str:
    """嚴格驗證單一子資料夾名稱分段，違規即拋出 ValueError。"""
    if not isinstance(segment, str):
        raise ValueError(t("media_folder.err_empty_segment"))
    if segment == "":
        raise ValueError(t("media_folder.err_empty_segment"))
    if segment in (".", ".."):
        raise ValueError(t("media_folder.err_dot_segment"))
    if segment.endswith(".") or segment.endswith(" ") or segment.endswith("\t") or segment != segment.strip():
        raise ValueError(t("media_folder.err_trailing_dot_or_space", name=segment))
    for ch in segment:
        code = ord(ch)
        if code < 32 or (0x7F <= code <= 0x9F) or ch in _INVALID_SEGMENT_CHARS:
            raise ValueError(t("media_folder.err_invalid_chars", name=segment))
    base_upper = segment.split(".", 1)[0].rstrip(" ").upper()
    if base_upper in _WINDOWS_RESERVED_DEVICE_NAMES:
        raise ValueError(t("media_folder.err_reserved_name", name=segment))
    if len(segment) > _MAX_SEGMENT_LENGTH:
        raise ValueError(t("media_folder.err_too_long", name=segment[:32]))
    return segment


def split_media_folder_key(
    rel_folder: Union[str, Sequence[str], None],
    *,
    allow_empty: bool = True,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Tuple[str, ...]:
    """將邏輯鍵（如 'Hololive / 熙歌'）或相對路徑分段序列驗證並拆解為安全分段 Tuple。"""
    if rel_folder is None:
        if allow_empty:
            return ()
        raise ValueError(t("media_folder.err_empty_folder"))

    if isinstance(rel_folder, str):
        if rel_folder == "":
            if allow_empty:
                return ()
            raise ValueError(t("media_folder.err_empty_folder"))
        if rel_folder.strip() == "":
            raise ValueError(t("media_folder.err_empty_segment"))
        raw_parts = _FOLDER_SPLIT_RE.split(rel_folder)
    else:
        raw_parts = list(rel_folder)
        if not raw_parts:
            if allow_empty:
                return ()
            raise ValueError(t("media_folder.err_empty_folder"))

    validated: List[str] = []
    for part in raw_parts:
        validated.append(validate_folder_segment(part))

    if len(validated) > max(1, int(max_depth)):
        raise ValueError(t("media_folder.err_max_depth", max_depth=int(max_depth)))
    return tuple(validated)


def normalize_media_folder_key(
    rel_folder: Union[str, Sequence[str], None],
    *,
    allow_empty: bool = True,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> str:
    """正規化子資料夾邏輯鍵為統一的 ' / ' 分隔字串（根目錄為空字串 ''）。"""
    parts = split_media_folder_key(rel_folder, allow_empty=allow_empty, max_depth=max_depth)
    return MEDIA_FOLDER_SEP.join(parts)


def is_folder_descendant_or_self(candidate_key: str, ancestor_key: str) -> bool:
    """判斷 candidate_key 是否等於 ancestor_key 或為其子孫資料夾（Windows 大小寫不敏感比對）。"""
    cand = str(candidate_key or "").strip()
    anc = str(ancestor_key or "").strip()
    if not cand or not anc:
        return False
    cand_cf = cand.casefold()
    anc_cf = anc.casefold()
    return cand_cf == anc_cf or cand_cf.startswith(anc_cf + MEDIA_FOLDER_SEP.casefold())


def media_folder_selection_matches(selected_keys: Sequence[str], file_folder_key: str) -> bool:
    """判斷左側資料夾樹多選狀態（聯集）是否命中指定檔案所在的資料夾邏輯鍵。"""
    keys = [str(k) for k in (selected_keys or ()) if str(k)]
    if not keys or BUILTIN_ALL_KEY in keys:
        return True
    fk = str(file_folder_key or "").strip()
    if BUILTIN_ROOT_KEY in keys and not fk:
        return True
    custom_keys = [k for k in keys if k not in (BUILTIN_ALL_KEY, BUILTIN_ROOT_KEY)]
    if not fk or not custom_keys:
        return False
    return any(is_folder_descendant_or_self(fk, ck) for ck in custom_keys)


def ensure_safe_managed_root(root_dir: Path, *, create: bool = False) -> Path:
    """驗證受管根目錄絕非符號連結／NTFS 接合點；必要時安全建立並回傳 .resolve() 路徑。"""
    raw = Path(root_dir)
    if os.path.lexists(str(raw)) and is_symlink_or_reparse_point(raw):
        raise OSError(t("media_folder.err_reparse_root", path=str(raw)))
    if create and not raw.exists():
        raw.mkdir(parents=True, exist_ok=True)
        if is_symlink_or_reparse_point(raw):
            raise OSError(t("media_folder.err_reparse_root", path=str(raw)))
    resolved = raw.resolve(strict=False)
    if os.path.lexists(str(resolved)) and is_symlink_or_reparse_point(resolved):
        raise OSError(t("media_folder.err_reparse_root", path=str(resolved)))
    return resolved


def has_reparse_in_chain(target: Path, stop_root: Path) -> bool:
    """由 target 逐層向上檢查至 stop_root（含兩端），任一層為符號連結／重解析點或越界即回傳 True。"""
    root_p = Path(stop_root)
    if os.path.lexists(str(root_p)) and is_symlink_or_reparse_point(root_p):
        return True
    try:
        root_res = root_p.resolve(strict=False)
    except OSError:
        return True
    if os.path.lexists(str(root_res)) and is_symlink_or_reparse_point(root_res):
        return True

    stops = {
        os.path.normcase(os.path.abspath(str(root_p))),
        os.path.normcase(os.path.abspath(str(root_res))),
    }
    cur = Path(os.path.abspath(str(target)))
    for _ in range(128):
        if os.path.lexists(str(cur)) and is_symlink_or_reparse_point(cur):
            return True
        if os.path.normcase(str(cur)) in stops:
            return False
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return True


def resolve_safe_subfolder_path(
    root_dir: Path,
    rel_folder: Union[str, Sequence[str], None],
    *,
    allow_empty: bool = True,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Tuple[Path, str]:
    """將受管根目錄與子資料夾邏輯鍵安全解析為實體路徑，逐層攔截重解析點並驗證落於根目錄內。"""
    root_res = ensure_safe_managed_root(root_dir, create=False)
    parts = split_media_folder_key(rel_folder, allow_empty=allow_empty, max_depth=max_depth)
    canon_key = MEDIA_FOLDER_SEP.join(parts)
    cur = root_res
    for part in parts:
        cur = cur / part
        if os.path.lexists(str(cur)) and is_symlink_or_reparse_point(cur):
            raise OSError(t("media_folder.err_reparse_detected", path=str(cur)))
    try:
        cur_res = cur.resolve(strict=False)
        cur_res.relative_to(root_res)
    except (OSError, ValueError):
        raise OSError(t("media_folder.err_escape_root", path=str(cur)))
    if parts and cur_res == root_res:
        raise OSError(t("media_folder.err_escape_root", path=str(cur)))
    return cur, canon_key


def validate_managed_file_path(file_path: Path, root_dir: Path) -> Path:
    """驗證檔案路徑不含任何重解析點且嚴格位於受管根目錄之內。"""
    root_res = ensure_safe_managed_root(root_dir, create=False)
    fp = Path(file_path)
    if is_symlink_or_reparse_point(fp) or has_reparse_in_chain(fp, root_res):
        raise OSError(t("media_folder.err_reparse_detected", path=str(fp)))
    try:
        f_res = fp.resolve(strict=False)
        f_res.relative_to(root_res)
    except (OSError, ValueError):
        raise OSError(t("media_folder.err_escape_root", path=str(fp)))
    if f_res == root_res:
        raise OSError(t("media_folder.err_escape_root", path=str(fp)))
    return f_res


def get_relative_folder_key_for_path(
    file_path: Path,
    root_dir: Path,
    *,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Optional[str]:
    """依檔案路徑反推其位於受管根目錄下的邏輯資料夾鍵（根目錄回傳 ''，越界或重解析點回傳 None）。"""
    try:
        root_res = ensure_safe_managed_root(root_dir, create=False)
        f_res = validate_managed_file_path(file_path, root_res)
        rel_parent = f_res.parent.relative_to(root_res)
    except (OSError, ValueError):
        return None
    if not rel_parent.parts:
        return ""
    try:
        return normalize_media_folder_key(rel_parent.parts, allow_empty=True, max_depth=max_depth)
    except ValueError:
        return None


def scan_media_folders(
    root_dir: Path,
    *,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> List[str]:
    """掃描受管根目錄下的實體多層子資料夾樹（上限 5 層，跳過隱藏夾、暫存夾與重解析點）。"""
    folders, _files, _counts, _root_cnt = scan_media_tree_files(root_dir, max_depth=max_depth)
    return folders


def scan_media_tree_files(
    root_dir: Path,
    *,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Tuple[List[str], List[Tuple[float, Path, str]], Dict[str, int], int]:
    """單次走訪受管根目錄，回傳 (folder_keys, file_rows, folder_file_counts, root_file_count)。

    - folder_keys：所有有效實體子資料夾邏輯鍵（DFS 排序，含空資料夾）。
    - file_rows：[(mtime, file_path, folder_key), ...]（不含 .part / .ytdl / 隱藏檔 / 重解析點）。
    - folder_file_counts：{folder_key: 該資料夾及其子孫內檔案總數}。
    - root_file_count：直屬根目錄的檔案數。
    """
    raw_root = Path(root_dir)
    if not os.path.lexists(str(raw_root)) or is_symlink_or_reparse_point(raw_root) or not raw_root.is_dir():
        return [], [], {}, 0
    try:
        root_res = raw_root.resolve()
    except OSError:
        return [], [], {}, 0
    if is_symlink_or_reparse_point(root_res) or not root_res.is_dir():
        return [], [], {}, 0

    folders: List[str] = []
    file_rows: List[Tuple[float, Path, str]] = []
    folder_counts: Dict[str, int] = {}
    root_file_count = 0
    depth_limit = max(1, int(max_depth))

    def _walk(cur_dir: Path, parts: Tuple[str, ...], depth: int) -> int:
        nonlocal root_file_count
        direct_files = 0
        subdirs: List[Tuple[str, Path]] = []
        cur_key = MEDIA_FOLDER_SEP.join(parts)

        try:
            with os.scandir(str(cur_dir)) as it:
                entries = list(it)
        except OSError:
            return 0

        entries.sort(key=lambda e: e.name.casefold())
        for de in entries:
            name = de.name
            ep = Path(de.path)
            if _is_hidden_or_temp_entry(ep, name):
                continue
            if is_symlink_or_reparse_point(ep):
                continue
            try:
                ep_res = ep.resolve()
                ep_res.relative_to(root_res)
            except (OSError, ValueError):
                continue

            try:
                is_dir = de.is_dir(follow_symlinks=False)
                is_file = de.is_file(follow_symlinks=False)
            except OSError:
                continue

            if is_dir:
                if depth >= depth_limit:
                    continue
                try:
                    validate_folder_segment(name)
                except ValueError:
                    continue
                subdirs.append((name, ep))
            elif is_file:
                low = name.lower()
                if low.endswith(".part") or low.endswith(".ytdl"):
                    continue
                try:
                    st = de.stat(follow_symlinks=False)
                    mtime = float(st.st_mtime)
                except OSError:
                    mtime = 0.0
                file_rows.append((mtime, ep, cur_key))
                direct_files += 1

        if depth == 0:
            root_file_count = direct_files

        total_here = direct_files
        for sub_name, sub_path in subdirs:
            sub_parts = parts + (sub_name,)
            sub_key = MEDIA_FOLDER_SEP.join(sub_parts)
            folders.append(sub_key)
            sub_total = _walk(sub_path, sub_parts, depth + 1)
            folder_counts[sub_key] = sub_total
            total_here += sub_total
        return total_here

    _walk(root_res, (), 0)
    return folders, file_rows, folder_counts, root_file_count


def _subtree_max_relative_depth(folder_path: Path, root_res: Path, *, max_scan: int = 16) -> int:
    """計算指定資料夾本身下方現有子資料夾的最大相對深度（不含自身，空夾或僅含檔案時回傳 0）。"""
    max_rel = 0

    def _walk(cur: Path, rel_d: int) -> None:
        nonlocal max_rel
        if rel_d > max_scan:
            return
        try:
            with os.scandir(str(cur)) as it:
                for de in it:
                    ep = Path(de.path)
                    if _is_hidden_or_temp_entry(ep, de.name) or is_symlink_or_reparse_point(ep):
                        continue
                    try:
                        if de.is_dir(follow_symlinks=False):
                            ep.resolve().relative_to(root_res)
                            if rel_d + 1 > max_rel:
                                max_rel = rel_d + 1
                            _walk(ep, rel_d + 1)
                    except (OSError, ValueError):
                        continue
        except OSError:
            pass

    _walk(folder_path, 0)
    return max_rel


def create_media_folder(
    root_dir: Path,
    rel_folder: Union[str, Sequence[str]],
    *,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Tuple[Path, str]:
    """在受管根目錄下安全建立實體子資料夾（支援多層，上限 5 層，逐層防重解析點）。"""
    root_res = ensure_safe_managed_root(root_dir, create=True)
    parts = split_media_folder_key(rel_folder, allow_empty=False, max_depth=max_depth)
    canon_key = MEDIA_FOLDER_SEP.join(parts)

    cur = root_res
    for part in parts:
        cur = cur / part
        if os.path.lexists(str(cur)):
            if is_symlink_or_reparse_point(cur):
                raise OSError(t("media_folder.err_reparse_detected", path=str(cur)))
            if not cur.is_dir():
                raise FileExistsError(t("media_folder.err_path_is_file", name=part))
        else:
            cur.mkdir(exist_ok=False)
            if is_symlink_or_reparse_point(cur):
                raise OSError(t("media_folder.err_reparse_detected", path=str(cur)))

    try:
        cur_res = cur.resolve()
        cur_res.relative_to(root_res)
    except (OSError, ValueError):
        raise OSError(t("media_folder.err_escape_root", path=str(cur)))
    if cur_res == root_res:
        raise OSError(t("media_folder.err_escape_root", path=str(cur)))
    return cur_res, canon_key


def rename_media_folder(
    root_dir: Path,
    old_rel_folder: str,
    new_name: str,
    *,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Tuple[Path, Path, str, str]:
    """安全重新命名實體子資料夾（防重解析點、防撞名、支援 Windows 僅改大小寫）。"""
    root_res = ensure_safe_managed_root(root_dir, create=False)
    old_parts = split_media_folder_key(old_rel_folder, allow_empty=False, max_depth=max_depth)
    clean_new_name = validate_folder_segment(new_name)
    old_path, old_key = resolve_safe_subfolder_path(root_res, old_parts, allow_empty=False, max_depth=max_depth)
    if not old_path.is_dir():
        raise FileNotFoundError(t("media_folder.err_not_found", folder=old_key))

    new_parts = old_parts[:-1] + (clean_new_name,)
    new_path, new_key = resolve_safe_subfolder_path(root_res, new_parts, allow_empty=False, max_depth=max_depth)
    if old_key == new_key:
        return old_path.resolve(), old_path.resolve(), old_key, new_key

    case_only = old_key.casefold() == new_key.casefold()
    if os.path.lexists(str(new_path)) and not case_only:
        raise FileExistsError(t("media_folder.err_already_exists", folder=new_key))
    if os.path.lexists(str(new_path)) and is_symlink_or_reparse_point(new_path):
        raise OSError(t("media_folder.err_reparse_detected", path=str(new_path)))

    old_res = old_path.resolve()
    if case_only:
        os.rename(str(old_res), str(new_path))
    else:
        old_res.rename(new_path)
    return old_res, new_path.resolve(), old_key, new_key


def move_media_folder(
    root_dir: Path,
    src_rel_folder: str,
    dest_parent_rel_folder: str = "",
    *,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Tuple[Path, Path, str, str]:
    """安全搬移實體資料夾至另一母資料夾或頂層（嚴禁循環搬移、嚴禁超層、嚴禁撞名、防重解析點）。"""
    root_res = ensure_safe_managed_root(root_dir, create=False)
    src_parts = split_media_folder_key(src_rel_folder, allow_empty=False, max_depth=max_depth)
    src_path, src_key = resolve_safe_subfolder_path(root_res, src_parts, allow_empty=False, max_depth=max_depth)
    if not src_path.is_dir():
        raise FileNotFoundError(t("media_folder.err_not_found", folder=src_key))

    dest_parent_parts = split_media_folder_key(dest_parent_rel_folder, allow_empty=True, max_depth=max_depth)
    dest_parent_path, dest_parent_key = resolve_safe_subfolder_path(
        root_res, dest_parent_parts, allow_empty=True, max_depth=max_depth
    )
    if not dest_parent_path.is_dir():
        raise FileNotFoundError(t("media_folder.err_not_found", folder=dest_parent_key or str(root_res)))

    if dest_parent_key and is_folder_descendant_or_self(dest_parent_key, src_key):
        raise ValueError(t("media_folder.err_circular_move"))

    folder_leaf = src_parts[-1]
    new_parts = dest_parent_parts + (folder_leaf,)
    subtree_rel_h = _subtree_max_relative_depth(src_path, root_res)
    if len(new_parts) + subtree_rel_h > max_depth:
        raise ValueError(t("media_folder.err_max_depth", max_depth=max_depth))

    new_path, new_key = resolve_safe_subfolder_path(root_res, new_parts, allow_empty=False, max_depth=max_depth)
    if src_key.casefold() == new_key.casefold():
        return src_path.resolve(), src_path.resolve(), src_key, src_key
    if os.path.lexists(str(new_path)):
        raise FileExistsError(t("media_folder.err_already_exists", folder=new_key))

    src_res = src_path.resolve()
    shutil.move(str(src_res), str(new_path))
    return src_res, new_path.resolve(), src_key, new_key


def _unique_dest_file_path(dest_dir: Path, filename: str) -> Path:
    """於目標目錄中產生不覆蓋既有檔案的唯一檔案路徑（撞名時自動補 _2、_3...）。"""
    cand = dest_dir / filename
    if not os.path.lexists(str(cand)):
        return cand
    p = Path(filename)
    stem = p.stem or "file"
    suffix = p.suffix
    idx = 2
    while True:
        alt = dest_dir / f"{stem}_{idx}{suffix}"
        if not os.path.lexists(str(alt)):
            return alt
        idx += 1


def _move_file_cross_device_safe(src: Path, dest: Path) -> None:
    """單檔搬移（不覆蓋目標）：優先 os.rename，跨磁碟 EXDEV 採暫存複製＋大小校驗＋rename＋刪除原檔。"""
    if os.path.lexists(str(dest)):
        raise FileExistsError(str(dest))
    try:
        os.rename(str(src), str(dest))
        return
    except OSError as exc:
        if getattr(exc, "errno", None) != errno.EXDEV:
            raise

    # 跨磁碟安全搬移：複製至目標同目錄暫存檔 -> 比對大小 -> 原子更名 -> 刪除來源
    tmp_path = dest.with_name(f".{dest.name}.{os.getpid()}.{os.urandom(4).hex()}.mvtmp")
    try:
        src_size = src.stat().st_size
        shutil.copy2(str(src), str(tmp_path))
        if tmp_path.stat().st_size != src_size:
            raise OSError(t("media_folder.err_size_mismatch", filename=src.name))
        if os.path.lexists(str(dest)):
            raise FileExistsError(str(dest))
        os.rename(str(tmp_path), str(dest))
    except Exception:
        try:
            if os.path.lexists(str(tmp_path)):
                tmp_path.unlink()
        except OSError:
            pass
        raise
    try:
        src.unlink()
    except OSError:
        # 來源檔刪除失敗（例如鎖定）：回滾目標副本避免產生雙份檔案
        try:
            if os.path.lexists(str(dest)):
                dest.unlink()
        except OSError:
            pass
        raise


def move_media_file(
    root_dir: Path,
    src_file: Path,
    dest_rel_folder: str = "",
    *,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Tuple[Path, bool]:
    """安全搬移單一受管媒體檔至目標子資料夾（或根目錄），自動防撞名與防重解析點。

    回傳 (final_path, actually_moved)。若已在目標資料夾內則回傳 (src_resolved, False)。
    """
    root_res = ensure_safe_managed_root(root_dir, create=False)
    src_p = Path(src_file)
    if not os.path.lexists(str(src_p)):
        raise FileNotFoundError(t("media_folder.err_file_missing", path=str(src_p)))
    src_res = validate_managed_file_path(src_p, root_res)
    if not src_res.is_file():
        raise OSError(t("media_folder.err_not_file", path=str(src_p)))

    dest_dir, dest_key = resolve_safe_subfolder_path(root_res, dest_rel_folder, allow_empty=True, max_depth=max_depth)
    if not dest_dir.is_dir():
        raise FileNotFoundError(t("media_folder.err_not_found", folder=dest_key or str(root_res)))
    dest_dir_res = dest_dir.resolve()
    if src_res.parent == dest_dir_res:
        return src_res, False

    dest_file = _unique_dest_file_path(dest_dir_res, src_res.name)
    _move_file_cross_device_safe(src_res, dest_file)
    return dest_file.resolve(), True


def move_media_files_batch(
    root_dir: Path,
    src_files: Sequence[Path],
    dest_rel_folder: str = "",
    *,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Tuple[List[Tuple[Path, Path]], List[Tuple[Path, str]]]:
    """批次搬移檔案至目標子資料夾（或根目錄），回傳 (moved_pairs, failures)，絕不靜默吞錯。"""
    moved_pairs: List[Tuple[Path, Path]] = []
    failures: List[Tuple[Path, str]] = []
    seen_keys: set = set()
    for raw_p in src_files:
        fp = Path(raw_p)
        pk = _path_key_lower(fp)
        if pk in seen_keys:
            continue
        seen_keys.add(pk)
        try:
            old_res = fp.resolve(strict=False)
            new_res, moved = move_media_file(root_dir, fp, dest_rel_folder, max_depth=max_depth)
            if moved:
                moved_pairs.append((old_res, new_res))
        except Exception as exc:
            failures.append((fp, str(exc)))
    return moved_pairs, failures


def inspect_media_folder_contents(
    root_dir: Path,
    rel_folder: str,
    *,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Dict[str, Any]:
    """安全盤點實體子資料夾內容（是否為空、檔案數、子夾數、預覽檔清單與是否偵測到重解析點）。"""
    root_res = ensure_safe_managed_root(root_dir, create=False)
    target_path, canon_key = resolve_safe_subfolder_path(root_res, rel_folder, allow_empty=False, max_depth=max_depth)
    if not target_path.is_dir():
        return {
            "exists": False,
            "path": target_path,
            "key": canon_key,
            "is_empty": True,
            "file_count": 0,
            "subdir_count": 0,
            "files": [],
            "has_reparse": False,
        }

    files: List[Path] = []
    subdir_count = 0
    has_reparse = False
    has_any_entry = False

    def _walk(cur: Path) -> None:
        nonlocal subdir_count, has_reparse, has_any_entry
        try:
            with os.scandir(str(cur)) as it:
                entries = list(it)
        except OSError:
            has_any_entry = True
            return
        for de in sorted(entries, key=lambda e: e.name.casefold()):
            has_any_entry = True
            ep = Path(de.path)
            if is_symlink_or_reparse_point(ep):
                has_reparse = True
                continue
            try:
                if de.is_dir(follow_symlinks=False):
                    subdir_count += 1
                    _walk(ep)
                else:
                    files.append(ep)
            except OSError:
                files.append(ep)

    _walk(target_path)
    return {
        "exists": True,
        "path": target_path.resolve(),
        "key": canon_key,
        "is_empty": not has_any_entry,
        "file_count": len(files),
        "subdir_count": subdir_count,
        "files": files,
        "has_reparse": has_reparse,
    }


def safe_rmtree_no_reparse(
    target_dir: Path,
    root_dir: Path,
) -> Tuple[List[Path], List[Tuple[Path, str]]]:
    """防符號連結與 NTFS 接合點的受管遞迴刪除：絕不刪根目錄本身、遇重解析點一律拒絕並回報失敗清單。"""
    root_res = ensure_safe_managed_root(root_dir, create=False)
    t_path = Path(target_dir)
    if is_symlink_or_reparse_point(t_path) or has_reparse_in_chain(t_path, root_res):
        return [], [(t_path, t("media_folder.err_reparse_detected", path=str(t_path)))]
    try:
        t_res = t_path.resolve()
        t_res.relative_to(root_res)
    except (OSError, ValueError):
        return [], [(t_path, t("media_folder.err_escape_root", path=str(t_path)))]
    if t_res == root_res:
        return [], [(t_path, t("media_folder.err_cannot_delete_root"))]
    if not t_res.exists():
        return [], []
    if not t_res.is_dir():
        return [], [(t_res, t("media_folder.err_not_dir", path=str(t_res)))]

    deleted_files: List[Path] = []
    failures: List[Tuple[Path, str]] = []

    def _delete_dir(cur: Path) -> bool:
        if is_symlink_or_reparse_point(cur):
            failures.append((cur, t("media_folder.err_reparse_detected", path=str(cur))))
            return False
        try:
            with os.scandir(str(cur)) as it:
                entries = list(it)
        except OSError as exc:
            failures.append((cur, str(exc)))
            return False

        dir_ok = True
        for de in entries:
            ep = Path(de.path)
            if is_symlink_or_reparse_point(ep):
                failures.append((ep, t("media_folder.err_reparse_detected", path=str(ep))))
                dir_ok = False
                continue
            try:
                is_sub = de.is_dir(follow_symlinks=False)
            except OSError as exc:
                failures.append((ep, str(exc)))
                dir_ok = False
                continue
            if is_sub:
                if not _delete_dir(ep):
                    dir_ok = False
            else:
                try:
                    ep.unlink()
                    deleted_files.append(ep)
                except OSError as exc:
                    failures.append((ep, str(exc)))
                    dir_ok = False

        if dir_ok:
            try:
                cur.rmdir()
                return True
            except OSError as exc:
                failures.append((cur, str(exc)))
                return False
        return False

    _delete_dir(t_res)
    return deleted_files, failures


def delete_empty_media_folder(
    root_dir: Path,
    rel_folder: str,
    *,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Dict[str, Any]:
    """安全刪除空子資料夾（絕不刪除根目錄或非空資料夾）。"""
    root_res = ensure_safe_managed_root(root_dir, create=False)
    target_path, canon_key = resolve_safe_subfolder_path(root_res, rel_folder, allow_empty=False, max_depth=max_depth)
    if not target_path.exists():
        return {"ok": True, "folder_removed": True, "key": canon_key, "path": target_path, "failures": []}
    if not target_path.is_dir():
        return {
            "ok": False,
            "folder_removed": False,
            "key": canon_key,
            "path": target_path,
            "failures": [(target_path, t("media_folder.err_not_dir", path=str(target_path)))],
        }
    info = inspect_media_folder_contents(root_res, canon_key, max_depth=max_depth)
    if not info["is_empty"]:
        return {
            "ok": False,
            "folder_removed": False,
            "key": canon_key,
            "path": target_path,
            "failures": [(target_path, t("media_folder.err_not_empty"))],
        }
    try:
        target_path.rmdir()
        return {"ok": True, "folder_removed": True, "key": canon_key, "path": target_path, "failures": []}
    except OSError as exc:
        return {
            "ok": False,
            "folder_removed": False,
            "key": canon_key,
            "path": target_path,
            "failures": [(target_path, str(exc))],
        }


def delete_media_folder_move_to_root(
    root_dir: Path,
    rel_folder: str,
    *,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Dict[str, Any]:
    """安全刪夾模式 1：先將內部全部檔案逐一移回根目錄（防撞名不覆蓋），全數成功後才移除空資料夾。"""
    root_res = ensure_safe_managed_root(root_dir, create=False)
    target_path, canon_key = resolve_safe_subfolder_path(root_res, rel_folder, allow_empty=False, max_depth=max_depth)
    if not target_path.is_dir():
        return {
            "ok": False,
            "folder_removed": False,
            "key": canon_key,
            "path": target_path,
            "moved": [],
            "failures": [(target_path, t("media_folder.err_not_found", folder=canon_key))],
            "remaining": [],
        }

    moved_pairs: List[Tuple[Path, Path]] = []
    failures: List[Tuple[Path, str]] = []
    remaining: List[Path] = []

    def _evacuate(cur: Path) -> bool:
        if is_symlink_or_reparse_point(cur):
            failures.append((cur, t("media_folder.err_reparse_detected", path=str(cur))))
            remaining.append(cur)
            return False
        try:
            with os.scandir(str(cur)) as it:
                entries = list(it)
        except OSError as exc:
            failures.append((cur, str(exc)))
            remaining.append(cur)
            return False

        all_clean = True
        for de in sorted(entries, key=lambda e: e.name.casefold()):
            ep = Path(de.path)
            if is_symlink_or_reparse_point(ep):
                failures.append((ep, t("media_folder.err_reparse_detected", path=str(ep))))
                remaining.append(ep)
                all_clean = False
                continue
            try:
                is_sub = de.is_dir(follow_symlinks=False)
            except OSError as exc:
                failures.append((ep, str(exc)))
                remaining.append(ep)
                all_clean = False
                continue
            if is_sub:
                if not _evacuate(ep):
                    all_clean = False
            else:
                try:
                    old_res = ep.resolve(strict=False)
                    new_res, did_move = move_media_file(root_res, ep, "", max_depth=max_depth)
                    if did_move:
                        moved_pairs.append((old_res, new_res))
                except Exception as exc:
                    failures.append((ep, str(exc)))
                    remaining.append(ep)
                    all_clean = False

        if all_clean:
            try:
                cur.rmdir()
                return True
            except OSError as exc:
                failures.append((cur, str(exc)))
                remaining.append(cur)
                return False
        return False

    folder_removed = _evacuate(target_path.resolve())
    return {
        "ok": folder_removed and not failures,
        "folder_removed": folder_removed,
        "key": canon_key,
        "path": target_path,
        "moved": moved_pairs,
        "failures": failures,
        "remaining": remaining,
    }


def delete_media_folder_permanent(
    root_dir: Path,
    rel_folder: str,
    *,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Dict[str, Any]:
    """高風險刪夾模式 2：防重解析點安全遞迴永久刪除資料夾與內部全部檔案，絕不刪根目錄本身。"""
    root_res = ensure_safe_managed_root(root_dir, create=False)
    target_path, canon_key = resolve_safe_subfolder_path(root_res, rel_folder, allow_empty=False, max_depth=max_depth)
    if not target_path.exists():
        return {
            "ok": True,
            "folder_removed": True,
            "key": canon_key,
            "path": target_path,
            "deleted_files": [],
            "failures": [],
        }
    deleted_files, failures = safe_rmtree_no_reparse(target_path, root_res)
    folder_removed = not os.path.lexists(str(target_path))
    return {
        "ok": folder_removed and not failures,
        "folder_removed": folder_removed,
        "key": canon_key,
        "path": target_path,
        "deleted_files": deleted_files,
        "failures": failures,
    }


def remap_history_records_for_moved_files(
    moved_pairs: Sequence[Tuple[Path, Path]],
    history_list: List[Tuple[str, str, Path]],
    url_map_by_path: Dict[str, str],
) -> int:
    """檔案搬移後同步更新歷史紀錄清單與 url_map_by_path 內的實體路徑。"""
    if not moved_pairs:
        return 0
    mapping: Dict[str, Path] = {}
    for old_p, new_p in moved_pairs:
        old_k = _path_key_lower(old_p)
        mapping[old_k] = Path(new_p)
        new_k = _path_key_lower(new_p)
        saved_u = url_map_by_path.pop(old_k, "")
        if saved_u:
            url_map_by_path[new_k] = saved_u

    updated = 0
    for idx, (status, url, fpath) in enumerate(history_list):
        if status == "_deleted" or not fpath or str(fpath) in ("", "."):
            continue
        cur_k = _path_key_lower(fpath)
        if cur_k in mapping:
            new_p = mapping[cur_k]
            history_list[idx] = (status, url, new_p)
            if url:
                url_map_by_path[_path_key_lower(new_p)] = url
            updated += 1
    return updated


def remap_history_records_for_moved_folder(
    old_dir: Path,
    new_dir: Path,
    history_list: List[Tuple[str, str, Path]],
    url_map_by_path: Dict[str, str],
) -> int:
    """資料夾重新命名或搬移後，同步更新該資料夾（含子孫）內全部歷史紀錄與 url_map_by_path。"""
    old_res = Path(old_dir).resolve(strict=False)
    new_res = Path(new_dir).resolve(strict=False)
    old_prefix = os.path.normcase(str(old_res))
    old_prefix_sep = old_prefix + os.sep

    def _remap_path(p: Path) -> Optional[Path]:
        p_res = Path(p).resolve(strict=False)
        p_norm = os.path.normcase(str(p_res))
        if p_norm == old_prefix:
            return new_res
        if p_norm.startswith(old_prefix_sep):
            try:
                rel = p_res.relative_to(old_res)
                return new_res / rel
            except ValueError:
                rel_str = str(p_res)[len(str(old_res)) :].lstrip("\\/")
                return new_res / rel_str
        return None

    # 先更新 url_map_by_path
    to_add: Dict[str, str] = {}
    to_del: List[str] = []
    for raw_k, raw_u in list(url_map_by_path.items()):
        remapped = _remap_path(Path(raw_k))
        if remapped is not None:
            to_del.append(raw_k)
            to_add[_path_key_lower(remapped)] = raw_u
    for k in to_del:
        url_map_by_path.pop(k, None)
    url_map_by_path.update(to_add)

    updated = 0
    for idx, (status, url, fpath) in enumerate(history_list):
        if status == "_deleted" or not fpath or str(fpath) in ("", "."):
            continue
        remapped = _remap_path(fpath)
        if remapped is not None:
            history_list[idx] = (status, url, remapped)
            if url:
                url_map_by_path[_path_key_lower(remapped)] = url
            updated += 1
    return updated


def purge_history_records_for_deleted_paths(
    deleted_paths: Sequence[Path],
    history_list: List[Tuple[str, str, Path]],
    url_map_by_path: Dict[str, str],
) -> int:
    """永久刪除檔案或資料夾後，自歷史清單與 url_map_by_path 標記清除對應項目。"""
    if not deleted_paths:
        return 0
    del_keys = {_path_key_lower(Path(p)) for p in deleted_paths}
    for k in del_keys:
        url_map_by_path.pop(k, None)
    removed = 0
    for idx, (status, _url, fpath) in enumerate(history_list):
        if status == "_deleted" or not fpath or str(fpath) in ("", "."):
            continue
        if _path_key_lower(fpath) in del_keys:
            history_list[idx] = ("_deleted", "", Path())
            removed += 1
    return removed


def format_folder_combo_label(folder_key: str, *, max_chars: int = 28) -> str:
    """將資料夾邏輯鍵縮短為適合下拉選單顯示且避免 800x600 裁切的標籤。"""
    if not folder_key:
        return t("media_folder.root_label")
    if len(folder_key) <= max_chars:
        return folder_key
    keep_head = max(8, (max_chars - 3) // 2)
    keep_tail = max(8, max_chars - 3 - keep_head)
    return f"{folder_key[:keep_head]}...{folder_key[-keep_tail:]}"


# ---------------------------------------------------------------------------
# 資料夾自訂顏色驗證、生命週期同步與純標準庫 16x16 圖示渲染
# ---------------------------------------------------------------------------


def validate_folder_color(raw_color: Any) -> Optional[str]:
    """嚴格驗證資料夾自訂色碼為 #RRGGBB（6 碼十六進位），非法值回傳 None。"""
    if not isinstance(raw_color, str):
        return None
    cleaned = raw_color.strip()
    if not FOLDER_COLOR_HEX_RE.match(cleaned):
        return None
    return cleaned.upper()


def sanitize_folder_colors_map(
    raw_map: Any,
    *,
    valid_folders: Optional[Sequence[str]] = None,
    max_depth: int = MAX_MEDIA_FOLDER_DEPTH,
) -> Dict[str, str]:
    """清理並正規化資料夾顏色對照表；若提供 valid_folders 則僅保留現存實體資料夾的合法色碼。"""
    if not isinstance(raw_map, Mapping):
        return {}
    valid_lookup: Optional[Dict[str, str]] = None
    if valid_folders is not None:
        valid_lookup = {}
        for vf in valid_folders:
            if not isinstance(vf, str):
                continue
            try:
                canon_vf = normalize_media_folder_key(vf, allow_empty=False, max_depth=max_depth)
            except ValueError:
                continue
            valid_lookup[canon_vf.casefold()] = canon_vf

    out: Dict[str, str] = {}
    for raw_k, raw_v in raw_map.items():
        if not isinstance(raw_k, str):
            continue
        hex_color = validate_folder_color(raw_v)
        if not hex_color:
            continue
        try:
            canon_k = normalize_media_folder_key(raw_k, allow_empty=False, max_depth=max_depth)
        except ValueError:
            continue
        if valid_lookup is not None:
            matched = valid_lookup.get(canon_k.casefold())
            if not matched:
                continue
            out[matched] = hex_color
        else:
            out[canon_k] = hex_color
        if len(out) >= 500:
            break
    return out


def remap_folder_colors_for_rename_or_move(
    color_map: Dict[str, str],
    old_key: str,
    new_key: str,
) -> bool:
    """資料夾改名或搬移階層時，同步遷移該資料夾與全部子資料夾的顏色鍵（大小寫不敏感）。"""
    if not isinstance(color_map, dict) or not old_key or not new_key:
        return False
    old_cf = old_key.casefold()
    old_prefix_cf = old_cf + MEDIA_FOLDER_SEP.casefold()
    updated: Dict[str, str] = {}
    changed = False
    for raw_k, raw_v in list(color_map.items()):
        k_str = str(raw_k or "").strip()
        k_cf = k_str.casefold()
        if k_cf == old_cf:
            updated[new_key] = raw_v
            if k_str != new_key:
                changed = True
        elif k_cf.startswith(old_prefix_cf):
            suffix = k_str[len(old_key) :]
            remapped = new_key + suffix
            updated[remapped] = raw_v
            if k_str != remapped:
                changed = True
        else:
            updated[k_str] = raw_v
    if changed:
        color_map.clear()
        color_map.update(updated)
    return changed


def purge_folder_colors_for_deleted(
    color_map: Dict[str, str],
    deleted_key: str,
) -> bool:
    """資料夾刪除後清除該資料夾與全部子資料夾的顏色設定，避免殘留孤兒鍵。"""
    if not isinstance(color_map, dict) or not deleted_key:
        return False
    to_remove = [k for k in list(color_map.keys()) if is_folder_descendant_or_self(str(k), deleted_key)]
    if not to_remove:
        return False
    for k in to_remove:
        color_map.pop(k, None)
    return True


def _shade_hex_color(hex_color: str, factor: float) -> str:
    """以純整數運算明暗調整 #RRGGBB 色碼（零外部套件相依）。"""
    valid = validate_folder_color(hex_color) or DEFAULT_NEUTRAL_FOLDER_ICON_COLOR
    r = int(valid[1:3], 16)
    g = int(valid[3:5], 16)
    b = int(valid[5:7], 16)
    if factor >= 1.0:
        t_mix = min(1.0, factor - 1.0)
        nr = int(round(r + (255 - r) * t_mix))
        ng = int(round(g + (255 - g) * t_mix))
        nb = int(round(b + (255 - b) * t_mix))
    else:
        nr = int(round(r * max(0.0, factor)))
        ng = int(round(g * max(0.0, factor)))
        nb = int(round(b * max(0.0, factor)))
    nr = max(0, min(255, nr))
    ng = max(0, min(255, ng))
    nb = max(0, min(255, nb))
    return f"#{nr:02X}{ng:02X}{nb:02X}"


def create_folder_icon_photo(master: tk.Misc, color_hex: Optional[str] = None) -> tk.PhotoImage:
    """以純標準庫 tk.PhotoImage 在記憶體內繪製 16x16 清晰小資料夾圖示（不依賴 Pillow）。"""
    fill = validate_folder_color(color_hex) or DEFAULT_NEUTRAL_FOLDER_ICON_COLOR
    border = _shade_hex_color(fill, 0.64)
    tab_fill = _shade_hex_color(fill, 0.86)
    highlight = _shade_hex_color(fill, 1.32)

    # 16x16 像素模板：. 透明、B 外框、T 頁籤、H 上緣亮線、F 主體填色
    template = (
        "................",
        "................",
        "..BBBB..........",
        ".BTTTTB.........",
        ".BTTTTBBBBBBBB..",
        ".BHHHHHHHHHHHHB.",
        ".BFFFFFFFFFFFFB.",
        ".BFFFFFFFFFFFFB.",
        ".BFFFFFFFFFFFFB.",
        ".BFFFFFFFFFFFFB.",
        ".BFFFFFFFFFFFFB.",
        ".BFFFFFFFFFFFFB.",
        ".BFFFFFFFFFFFFB.",
        "..BBBBBBBBBBBB..",
        "................",
        "................",
    )
    palette = {"B": border, "T": tab_fill, "H": highlight, "F": fill}
    img = tk.PhotoImage(master=master, width=16, height=16)
    for y, row in enumerate(template):
        run_start = -1
        run_color = ""
        for x, ch in enumerate(row):
            col = palette.get(ch, "")
            if col != run_color:
                if run_color and run_start >= 0:
                    img.put(run_color, to=(run_start, y, x, y + 1))
                run_start = x if col else -1
                run_color = col
        if run_color and run_start >= 0:
            img.put(run_color, to=(run_start, y, len(row), y + 1))
    return img


def ask_media_folder_color_dialog(
    parent: tk.Misc,
    app: Any,
    *,
    folder_key: str,
    current_color: Optional[str] = None,
    wait: bool = True,
) -> Any:
    """獨立精簡資料夾配色視窗（12 預設色塊 + 自訂顏色 + 恢復預設，800x600 與四語零裁切）。

    wait=True（預設）時回傳：
    - None：使用者取消
    - ""：恢復預設（移除自訂顏色）
    - "#RRGGBB"：選定的合法自訂顏色
    wait=False 時回傳 (dlg, state_dict)，供 GUI smoke 測試即時量測像素與驗證。
    """
    init_hex = validate_folder_color(current_color) or ""
    state: Dict[str, Any] = {"selected": init_hex, "result": None}

    dlg = tk.Toplevel(parent)
    dlg.title(t("media_folder.dlg_color_title"))
    dlg.resizable(False, False)
    dlg.transient(parent)
    if wait:
        dlg.grab_set()

    pal = get_theme_palette()
    box = ttk.Frame(dlg, padding=14)
    box.pack(fill="both", expand=True)

    # 固定底列優先 pack，避免低解析度裁切
    btn_row = ttk.Frame(box)
    btn_row.pack(side="bottom", fill="x", pady=(12, 0))

    def _confirm(_e: object = None) -> None:
        sel = validate_folder_color(state["selected"])
        state["result"] = sel if sel else ""
        dlg.destroy()

    def _cancel(_e: object = None) -> None:
        state["result"] = None
        dlg.destroy()

    ok_btn = ttk.Button(btn_row, text=t("common.ok"), command=_confirm, style="Primary.TButton")
    ok_btn._vtp_i18n_key = "common.ok"
    ok_btn.pack(side="right", padx=(6, 0))

    cancel_btn = ttk.Button(btn_row, text=t("common.cancel"), command=_cancel)
    cancel_btn._vtp_i18n_key = "common.cancel"
    cancel_btn.pack(side="right")

    # 預覽列：顯示目前資料夾即時圖示與色碼
    preview_row = ttk.Frame(box)
    preview_row.pack(side="top", fill="x", pady=(0, 10))

    preview_icon_cache: Dict[str, tk.PhotoImage] = {}

    def _get_preview_icon(hex_code: str) -> tk.PhotoImage:
        key = hex_code or "__default__"
        if key not in preview_icon_cache:
            preview_icon_cache[key] = create_folder_icon_photo(dlg, hex_code or None)
        return preview_icon_cache[key]

    preview_icon_lbl = ttk.Label(preview_row, image=_get_preview_icon(init_hex))
    preview_icon_lbl.pack(side="left", padx=(0, 8))

    preview_text_box = ttk.Frame(preview_row)
    preview_text_box.pack(side="left", fill="x", expand=True)
    ttk.Label(
        preview_text_box,
        text=t("media_folder.dlg_color_target", folder=folder_key),
        justify="left",
        wraplength=340,
    ).pack(anchor="w")
    color_code_var = tk.StringVar()
    ttk.Label(preview_text_box, textvariable=color_code_var, justify="left").pack(anchor="w", pady=(2, 0))

    ttk.Label(box, text=t("media_folder.dlg_color_presets"), justify="left").pack(side="top", anchor="w", pady=(0, 6))

    # 12 個精選高辨識預設色塊（6 x 2 網格）
    grid_frame = ttk.Frame(box)
    grid_frame.pack(side="top", fill="x", pady=(0, 10))
    swatch_rings: Dict[str, tk.Frame] = {}

    def _refresh_selection_visuals() -> None:
        cur = validate_folder_color(state["selected"]) or ""
        preview_icon_lbl.configure(image=_get_preview_icon(cur))
        color_code_var.set(
            t("media_folder.dlg_color_current", color=cur)
            if cur
            else t("media_folder.dlg_color_default_state")
        )
        active_ring_bg = pal.get("accent", "#2563EB")
        idle_ring_bg = pal.get("border", "#CBD5E1")
        for hx, ring in swatch_rings.items():
            is_sel = bool(cur) and hx.upper() == cur.upper()
            try:
                ring.configure(bg=active_ring_bg if is_sel else idle_ring_bg)
            except tk.TclError:
                pass

    def _select_color(hex_code: str) -> None:
        state["selected"] = validate_folder_color(hex_code) or ""
        _refresh_selection_visuals()

    for idx, (label_key, hex_val) in enumerate(FOLDER_COLOR_PRESETS):
        r_idx = idx // 6
        c_idx = idx % 6
        grid_frame.columnconfigure(c_idx, weight=1)
        ring = tk.Frame(grid_frame, padx=2, pady=2, bd=0, bg=pal.get("border", "#CBD5E1"))
        ring._vtp_keep_colors = True
        ring.grid(row=r_idx, column=c_idx, padx=4, pady=4, sticky="nsew")
        swatch_btn = tk.Button(
            ring,
            text="",
            width=4,
            height=1,
            bg=hex_val,
            activebackground=hex_val,
            relief="flat",
            bd=0,
            highlightthickness=0,
            cursor="hand2",
            command=lambda hx=hex_val: _select_color(hx),
        )
        swatch_btn._vtp_keep_colors = True
        swatch_btn.pack(fill="both", expand=True)
        _HoverTooltip(swatch_btn, lambda lk=label_key, hx=hex_val: f"{t(lk)} ({hx})")
        swatch_rings[hex_val.upper()] = ring

    # 自訂顏色與恢復預設動作列
    action_row = ttk.Frame(box)
    action_row.pack(side="top", fill="x")

    def _pick_custom_color() -> None:
        initial = validate_folder_color(state["selected"]) or "#3B82F6"
        try:
            _rgb, chosen_hex = colorchooser.askcolor(
                color=initial,
                title=t("media_folder.dlg_color_custom_title"),
                parent=dlg,
            )
        except Exception:
            chosen_hex = None
        valid_hex = validate_folder_color(chosen_hex)
        if valid_hex:
            _select_color(valid_hex)

    def _reset_default_color() -> None:
        _select_color("")

    custom_btn = ttk.Button(action_row, text=t("media_folder.btn_custom_color"), command=_pick_custom_color)
    custom_btn._vtp_i18n_key = "media_folder.btn_custom_color"
    custom_btn.pack(side="left", padx=(0, 8))

    reset_btn = ttk.Button(action_row, text=t("media_folder.btn_reset_color"), command=_reset_default_color)
    reset_btn._vtp_i18n_key = "media_folder.btn_reset_color"
    reset_btn.pack(side="left")

    style_toplevel_window(dlg)
    _refresh_selection_visuals()

    dlg.bind("<Return>", _confirm)
    dlg.bind("<Escape>", _cancel)
    dlg.protocol("WM_DELETE_WINDOW", _cancel)
    if hasattr(app, "_fit_dialog_to_content"):
        app._fit_dialog_to_content(dlg, min_w=380, max_w=540, min_h=270, max_h=450)
    if not wait:
        try:
            dlg.deiconify()
            dlg.update_idletasks()
            dlg.update()
        except tk.TclError:
            pass
        return dlg, state
    dlg.wait_window()
    return state["result"]


# ---------------------------------------------------------------------------
# 對話框與提示工具（固定底列優先＋長清單捲動＋四語完整對齊）
# ---------------------------------------------------------------------------


def show_scrollable_error_list_dialog(
    parent: tk.Misc,
    app: Any,
    title: str,
    header: str,
    failures: Sequence[Tuple[Any, str]],
) -> None:
    """以固定底列＋可捲動清單彈窗明確回報所有搬移／刪除失敗路徑與原因（絕不靜默吞錯）。"""
    dlg = tk.Toplevel(parent)
    dlg.title(title)
    dlg.transient(parent)
    dlg.grab_set()

    box = ttk.Frame(dlg, padding=14)
    box.pack(fill="both", expand=True)

    btn_row = ttk.Frame(box)
    btn_row.pack(side="bottom", fill="x", pady=(12, 0))
    ok_btn = ttk.Button(btn_row, text=t("common.ok"), command=dlg.destroy, style="Primary.TButton")
    ok_btn._vtp_i18n_key = "common.ok"
    ok_btn.pack(side="right")

    ttk.Label(box, text=header, justify="left", wraplength=540).pack(side="top", anchor="w", pady=(0, 8))

    lines = [f"• {p}\n  {err}" for p, err in failures]
    body_text = "\n".join(lines) if lines else "-"
    scroll_outer, _txt, _sb = create_scrollable_readonly_text(box, body_text, min_lines=6, max_lines=14, width=68)
    scroll_outer.pack(side="top", fill="both", expand=True)

    dlg.bind("<Escape>", lambda _e: dlg.destroy())
    dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
    if hasattr(app, "_fit_dialog_to_content"):
        app._fit_dialog_to_content(dlg, min_w=460, max_w=720, min_h=240, max_h=520)
    dlg.wait_window()


def ask_media_folder_name_dialog(
    parent: tk.Misc,
    app: Any,
    *,
    title: str,
    prompt: str,
    initial_value: str = "",
    location_hint: str = "",
    confirm_label_key: str = "common.ok",
) -> Optional[str]:
    """新建／重新命名資料夾輸入視窗（內建即時合法性驗證，拒絕非法字元與保留名稱）。"""
    result: Dict[str, Optional[str]] = {"value": None}
    dlg = tk.Toplevel(parent)
    dlg.title(title)
    dlg.resizable(False, False)
    dlg.transient(parent)
    dlg.grab_set()

    box = ttk.Frame(dlg, padding=14)
    box.pack(fill="both", expand=True)

    btn_row = ttk.Frame(box)
    btn_row.pack(side="bottom", fill="x", pady=(12, 0))

    if location_hint:
        ttk.Label(box, text=location_hint, justify="left", wraplength=420).pack(anchor="w", pady=(0, 6))

    ttk.Label(box, text=prompt, justify="left").pack(anchor="w")
    name_var = tk.StringVar(value=initial_value)
    ent = ttk.Entry(box, textvariable=name_var, width=38)
    ent.pack(fill="x", pady=(4, 0))

    def _submit(_e: object = None) -> None:
        raw = name_var.get()
        try:
            clean = validate_folder_segment(raw)
        except ValueError as exc:
            messagebox.showwarning(t("common.hint"), str(exc), parent=dlg)
            ent.focus_set()
            return
        result["value"] = clean
        dlg.destroy()

    ok_btn = ttk.Button(btn_row, text=t(confirm_label_key), command=_submit, style="Primary.TButton")
    ok_btn._vtp_i18n_key = confirm_label_key
    ok_btn.pack(side="right", padx=(6, 0))
    cancel_btn = ttk.Button(btn_row, text=t("common.cancel"), command=dlg.destroy)
    cancel_btn._vtp_i18n_key = "common.cancel"
    cancel_btn.pack(side="right")

    ent.bind("<Return>", _submit)
    dlg.bind("<Escape>", lambda _e: dlg.destroy())
    dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
    if hasattr(app, "_fit_dialog_to_content"):
        app._fit_dialog_to_content(dlg, min_w=380, max_w=540, min_h=150, max_h=280)
    ent.focus_set()
    ent.selection_range(0, "end")
    dlg.wait_window()
    return result["value"]


def ask_non_empty_folder_delete_dialog(
    parent: tk.Misc,
    app: Any,
    *,
    folder_key: str,
    folder_path: Path,
    file_count: int,
    subdir_count: int,
    preview_files: Sequence[Path],
) -> str:
    """非空資料夾刪除防呆視窗：提供安全「移回根目錄並刪夾」與高風險「永久刪除（含二次確認）」兩種模式。"""
    choice = {"value": "cancel"}
    dlg = tk.Toplevel(parent)
    dlg.title(t("media_folder.del_nonempty_title"))
    dlg.transient(parent)
    dlg.grab_set()

    box = ttk.Frame(dlg, padding=14)
    box.pack(fill="both", expand=True)

    # 固定底列優先 pack
    btn_row = ttk.Frame(box)
    btn_row.pack(side="bottom", fill="x", pady=(12, 0))

    def _choose_move() -> None:
        choice["value"] = "move_to_root"
        dlg.destroy()

    def _choose_permanent() -> None:
        second_msg = t(
            "media_folder.del_perm_second_confirm",
            folder=folder_key,
            path=str(folder_path),
            file_count=file_count,
            subdir_count=subdir_count,
        )
        if messagebox.askyesno(
            t("media_folder.del_perm_second_title"),
            second_msg,
            parent=dlg,
        ):
            choice["value"] = "permanent"
            dlg.destroy()

    move_btn = ttk.Button(
        btn_row,
        text=t("media_folder.del_btn_move_to_root"),
        command=_choose_move,
        style="Primary.TButton",
    )
    move_btn._vtp_i18n_key = "media_folder.del_btn_move_to_root"
    move_btn.pack(side="left", padx=(0, 6))

    perm_btn = ttk.Button(
        btn_row,
        text=t("media_folder.del_btn_permanent"),
        command=_choose_permanent,
        style="Danger.TButton",
    )
    perm_btn._vtp_i18n_key = "media_folder.del_btn_permanent"
    perm_btn.pack(side="left", padx=(0, 6))

    cancel_btn = ttk.Button(btn_row, text=t("common.cancel"), command=dlg.destroy)
    cancel_btn._vtp_i18n_key = "common.cancel"
    cancel_btn.pack(side="right")

    header_msg = t(
        "media_folder.del_nonempty_msg",
        folder=folder_key,
        path=str(folder_path),
        file_count=file_count,
        subdir_count=subdir_count,
    )
    ttk.Label(box, text=header_msg, justify="left", wraplength=560).pack(side="top", anchor="w", pady=(0, 8))

    preview_lines: List[str] = []
    for p in preview_files[:200]:
        try:
            rel = str(p.relative_to(folder_path))
        except ValueError:
            rel = p.name
        preview_lines.append(f"• {rel}")
    if len(preview_files) > 200:
        preview_lines.append(t("media_folder.del_more_items", count=len(preview_files) - 200))
    if not preview_lines:
        preview_lines.append(t("media_folder.del_only_subdirs", count=subdir_count))

    scroll_outer, _txt, _sb = create_scrollable_readonly_text(
        box,
        "\n".join(preview_lines),
        min_lines=5,
        max_lines=12,
        width=68,
    )
    scroll_outer.pack(side="top", fill="both", expand=True)

    dlg.bind("<Escape>", lambda _e: dlg.destroy())
    dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
    if hasattr(app, "_fit_dialog_to_content"):
        app._fit_dialog_to_content(dlg, min_w=520, max_w=760, min_h=280, max_h=540)
    dlg.wait_window()
    return choice["value"]


# ---------------------------------------------------------------------------
# 可重用左側實體資料夾樹元件 MediaFolderTreePanel
# ---------------------------------------------------------------------------


class _HoverTooltip:
    """輕量滑鼠懸停提示，避免側欄窄寬度時按鈕文字裁切。"""

    def __init__(self, widget: tk.Misc, text_fn: Callable[[], str]) -> None:
        self._widget = widget
        self._text_fn = text_fn
        self._tip: Optional[tk.Toplevel] = None
        widget.bind("<Enter>", self._show, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<Destroy>", self._hide, add="+")

    def _show(self, _event: object = None) -> None:
        self._hide()
        try:
            txt = self._text_fn()
            if not txt or not self._widget.winfo_exists():
                return
            tip = tk.Toplevel(self._widget)
            tip.wm_overrideredirect(True)
            try:
                tip.attributes("-topmost", True)
            except Exception:
                pass
            x = self._widget.winfo_rootx() + 6
            y = self._widget.winfo_rooty() + self._widget.winfo_height() + 4
            tip.wm_geometry(f"+{max(4, x)}+{max(4, y)}")
            lbl = tk.Label(
                tip,
                text=txt,
                bg="#1e293b",
                fg="#f8fafc",
                relief="solid",
                bd=1,
                padx=6,
                pady=2,
                font=("Microsoft JhengHei UI", 8),
            )
            lbl.pack()
            self._tip = tip
        except Exception:
            self._tip = None

    def _hide(self, _event: object = None) -> None:
        if self._tip is not None:
            try:
                if self._tip.winfo_exists():
                    self._tip.destroy()
            except Exception:
                pass
            self._tip = None


class MediaFolderTreePanel(ttk.Frame):
    """分頁 4（影片）與分頁 5（圖片／GIF）共用的左側實體子資料夾樹元件。"""

    def __init__(
        self,
        parent: tk.Misc,
        app: Any,
        *,
        scope: str,
        get_root_dir: Callable[[], Path],
        on_filter_changed: Callable[[List[str]], None],
        on_folders_mutated: Callable[[Dict[str, Any]], None],
        on_files_dropped: Callable[[List[Path], str], None],
        log_fn: Callable[[str], None],
        on_toggle_collapse: Optional[Callable[[], None]] = None,
        get_folder_colors: Optional[Callable[[], Dict[str, str]]] = None,
        on_folder_color_changed: Optional[Callable[[str, Optional[str]], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.app = app
        self.scope = scope
        self.get_root_dir = get_root_dir
        self.on_filter_changed = on_filter_changed
        self.on_folders_mutated = on_folders_mutated
        self.on_files_dropped = on_files_dropped
        self.log_fn = log_fn
        self._on_toggle_collapse = on_toggle_collapse
        self._get_folder_colors = get_folder_colors
        self._on_folder_color_changed = on_folder_color_changed

        self._syncing_tree: bool = False
        self._folders: List[str] = []
        self._folder_counts: Dict[str, int] = {}
        self._folder_colors: Dict[str, str] = {}
        self._folder_icon_cache: Dict[str, tk.PhotoImage] = {}
        self._total_count: int = 0
        self._root_count: int = 0
        self._selected_keys: List[str] = [BUILTIN_ALL_KEY]
        self._iid_to_key: Dict[str, str] = {}
        self._key_to_iid: Dict[str, str] = {}

        # 資料夾樹內部拖曳狀態
        self._folder_drag_iid: Optional[str] = None
        self._folder_drag_key: str = ""
        self._folder_drag_start_xy: Tuple[int, int] = (0, 0)
        self._folder_dragging: bool = False
        self._folder_drag_target_iid: Optional[str] = None
        self._folder_drag_to_root: bool = False
        self._ghost_win: Optional[tk.Toplevel] = None
        self._ghost_lbl: Optional[tk.Label] = None

        # 右側清單拖曳歸類狀態
        self._file_drag_paths: List[Path] = []
        self._file_drag_start_xy: Tuple[int, int] = (0, 0)
        self._file_dragging: bool = False
        self._file_drop_hover_iid: Optional[str] = None

        self._build_ui()

    def _build_ui(self) -> None:
        # 精簡頂部工具列（小圖示按鈕避免窄側欄裁切，附四語滑鼠懸停提示）
        toolbar = ttk.Frame(self)
        toolbar.pack(fill="x", padx=2, pady=(0, 3))

        self.btn_add = ttk.Button(toolbar, text="＋", width=3, command=self._action_new_folder_from_toolbar)
        self.btn_add.pack(side="left", padx=(0, 2))
        _HoverTooltip(self.btn_add, lambda: t("media_folder.tip_add"))

        self.btn_rename = ttk.Button(toolbar, text="✏️", width=3, command=self._action_rename_selected)
        self.btn_rename.pack(side="left", padx=(0, 2))
        _HoverTooltip(self.btn_rename, lambda: t("media_folder.tip_rename"))

        self.btn_open = ttk.Button(toolbar, text="📂", width=3, command=self._action_open_selected_in_explorer)
        self.btn_open.pack(side="left", padx=(0, 2))
        _HoverTooltip(self.btn_open, lambda: t("media_folder.tip_open"))

        self.btn_delete = ttk.Button(toolbar, text="🗑", width=3, command=self._action_delete_selected)
        self.btn_delete.pack(side="left", padx=(0, 2))
        _HoverTooltip(self.btn_delete, lambda: t("media_folder.tip_delete"))

        if self._on_toggle_collapse is not None:
            self.btn_collapse = ttk.Button(toolbar, text="◀", width=2, command=self._on_toggle_collapse)
            self.btn_collapse.pack(side="right")
            _HoverTooltip(self.btn_collapse, lambda: t("media_folder.tip_collapse"))

        tree_box = ttk.Frame(self)
        tree_box.pack(fill="both", expand=True)

        self.tree = ttk.Treeview(tree_box, show="tree", selectmode="extended", height=3)
        self.tree.column("#0", width=155, minwidth=110, anchor="w")
        sb = ttk.Scrollbar(tree_box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self.tree.tag_configure("drop_hover", background="#bfdbfe", foreground="#1e3a8a")

        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<Button-3>", self._on_tree_right_click)
        self.tree.bind("<F2>", lambda _e: (self._action_rename_selected(), "break")[1])
        self.tree.bind("<ButtonPress-1>", self._on_folder_drag_press)
        self.tree.bind("<B1-Motion>", self._on_folder_drag_motion)
        self.tree.bind("<ButtonRelease-1>", self._on_folder_drag_release)

        bind_tree_standard_shortcuts(
            self.tree,
            on_delete=self._action_delete_selected,
            get_all_iids=self._all_tree_iids,
        )
        enable_drag_multi_select(
            self.tree,
            exclude_drag=lambda _ev: bool(self._folder_dragging),
        )

    def _all_tree_iids(self) -> List[str]:
        out: List[str] = []

        def _collect(parent: str) -> None:
            for ch in self.tree.get_children(parent):
                out.append(ch)
                _collect(ch)

        _collect("")
        return out

    def get_selected_keys(self) -> List[str]:
        return list(self._selected_keys) or [BUILTIN_ALL_KEY]

    def reset_filter_to_all(self) -> None:
        self._selected_keys = [BUILTIN_ALL_KEY]
        if self.tree.exists(BUILTIN_ALL_KEY):
            self._syncing_tree = True
            try:
                self.tree.selection_set((BUILTIN_ALL_KEY,))
            finally:
                self._syncing_tree = False

    def _get_folder_icon(self, color_hex: Optional[str]) -> tk.PhotoImage:
        valid_hex = validate_folder_color(color_hex)
        cache_key = valid_hex or "__default__"
        cached = self._folder_icon_cache.get(cache_key)
        if cached is None:
            cached = create_folder_icon_photo(self.tree, valid_hex)
            self._folder_icon_cache[cache_key] = cached
        return cached

    def _lookup_folder_color(self, folder_key: str) -> Optional[str]:
        if not folder_key:
            return None
        direct = validate_folder_color(self._folder_colors.get(folder_key))
        if direct:
            return direct
        fk_cf = folder_key.casefold()
        for k, v in self._folder_colors.items():
            if str(k).casefold() == fk_cf:
                return validate_folder_color(v)
        return None

    def refresh_tree(
        self,
        folders: Sequence[str],
        folder_counts: Dict[str, int],
        *,
        total_count: int,
        root_count: int,
        folder_colors: Optional[Mapping[str, str]] = None,
    ) -> None:
        """重建實體子資料夾樹，保留展開狀態與有效選取項目。"""
        self._folders = list(folders)
        self._folder_counts = dict(folder_counts)
        self._total_count = int(total_count)
        self._root_count = int(root_count)
        if folder_colors is not None:
            self._folder_colors = sanitize_folder_colors_map(folder_colors)
        elif callable(self._get_folder_colors):
            try:
                self._folder_colors = sanitize_folder_colors_map(self._get_folder_colors())
            except Exception:
                self._folder_colors = {}

        open_state: Dict[str, bool] = {}

        def _collect_open(node: str) -> None:
            for ch in self.tree.get_children(node):
                k = self._iid_to_key.get(ch, "")
                if k:
                    open_state[k] = bool(self.tree.item(ch, "open"))
                _collect_open(ch)

        _collect_open("")

        self._syncing_tree = True
        try:
            for item in self.tree.get_children():
                self.tree.delete(item)
            self._iid_to_key.clear()
            self._key_to_iid.clear()

            all_text = t("media_folder.node_all", count=self._total_count)
            root_text = t("media_folder.node_root", count=self._root_count)
            self.tree.insert("", "end", iid=BUILTIN_ALL_KEY, text=all_text)
            self._iid_to_key[BUILTIN_ALL_KEY] = BUILTIN_ALL_KEY
            self._key_to_iid[BUILTIN_ALL_KEY] = BUILTIN_ALL_KEY

            self.tree.insert("", "end", iid=BUILTIN_ROOT_KEY, text=root_text)
            self._iid_to_key[BUILTIN_ROOT_KEY] = BUILTIN_ROOT_KEY
            self._key_to_iid[BUILTIN_ROOT_KEY] = BUILTIN_ROOT_KEY

            for idx, fkey in enumerate(self._folders):
                parts = fkey.split(MEDIA_FOLDER_SEP)
                leaf = parts[-1]
                parent_key = MEDIA_FOLDER_SEP.join(parts[:-1]) if len(parts) > 1 else ""
                parent_iid = self._key_to_iid.get(parent_key, "") if parent_key else ""
                iid = f"mf_{idx}"
                cnt = int(self._folder_counts.get(fkey, 0))
                label = f" {leaf} ({cnt})" if cnt > 0 else f" {leaf}"
                icon = self._get_folder_icon(self._lookup_folder_color(fkey))
                self.tree.insert(
                    parent_iid,
                    "end",
                    iid=iid,
                    text=label,
                    image=icon,
                    open=open_state.get(fkey, True),
                )
                self._iid_to_key[iid] = fkey
                self._key_to_iid[fkey] = iid

            # 還原仍存在的選取節點；若原選取已消失則退回全部
            valid_sel = [self._key_to_iid[k] for k in self._selected_keys if k in self._key_to_iid]
            if not valid_sel:
                self._selected_keys = [BUILTIN_ALL_KEY]
                valid_sel = [BUILTIN_ALL_KEY]
            self.tree.selection_set(tuple(valid_sel))
        finally:
            self._syncing_tree = False

    def refresh_i18n(self) -> None:
        """語系即時切換時刷新內建節點顯示文字。"""
        if self.tree.exists(BUILTIN_ALL_KEY):
            self.tree.item(BUILTIN_ALL_KEY, text=t("media_folder.node_all", count=self._total_count))
        if self.tree.exists(BUILTIN_ROOT_KEY):
            self.tree.item(BUILTIN_ROOT_KEY, text=t("media_folder.node_root", count=self._root_count))

    def _on_tree_select(self, _event: object = None) -> None:
        if self._syncing_tree:
            return
        sel = self.tree.selection()
        keys = [self._iid_to_key.get(iid, "") for iid in sel]
        keys = [k for k in keys if k]
        self._selected_keys = keys if keys else [BUILTIN_ALL_KEY]
        self.on_filter_changed(list(self._selected_keys))

    def _selected_single_real_folder(self) -> Optional[str]:
        sel = self.tree.selection()
        real_keys = [
            self._iid_to_key.get(iid, "")
            for iid in sel
            if self._iid_to_key.get(iid, "") not in ("", BUILTIN_ALL_KEY, BUILTIN_ROOT_KEY)
        ]
        return real_keys[0] if real_keys else None

    # ---------- 頂部按鈕與右鍵選單動作 ----------

    def _action_new_folder_from_toolbar(self) -> None:
        parent_key = self._selected_single_real_folder() or ""
        self.prompt_create_folder(parent_key=parent_key)

    def prompt_create_folder(self, parent_key: str = "") -> Optional[str]:
        """彈出新建資料夾輸入窗並於磁碟建立實體資料夾，成功回傳正規化邏輯鍵。"""
        if parent_key:
            depth = len(parent_key.split(MEDIA_FOLDER_SEP))
            if depth >= MAX_MEDIA_FOLDER_DEPTH:
                messagebox.showwarning(
                    t("common.hint"),
                    t("media_folder.err_max_depth", max_depth=MAX_MEDIA_FOLDER_DEPTH),
                    parent=self.winfo_toplevel(),
                )
                return None

        title = t("media_folder.dlg_new_sub_title") if parent_key else t("media_folder.dlg_new_top_title")
        loc_hint = (
            t("media_folder.dlg_parent_hint", parent=parent_key)
            if parent_key
            else t("media_folder.dlg_top_hint")
        )
        name = ask_media_folder_name_dialog(
            self.winfo_toplevel(),
            self.app,
            title=title,
            prompt=t("media_folder.dlg_name_prompt"),
            location_hint=loc_hint,
            confirm_label_key="media_folder.btn_create",
        )
        if not name:
            return None

        rel_key = f"{parent_key}{MEDIA_FOLDER_SEP}{name}" if parent_key else name
        try:
            root_dir = self.get_root_dir()
            created_path, canon_key = create_media_folder(root_dir, rel_key)
        except Exception as exc:
            messagebox.showerror(t("common.error"), str(exc), parent=self.winfo_toplevel())
            return None

        self.log_fn(t("media_folder.log_created", folder=canon_key))
        self.on_folders_mutated({"action": "created", "key": canon_key, "path": created_path})
        return canon_key

    def _action_rename_selected(self) -> None:
        fkey = self._selected_single_real_folder()
        if not fkey:
            messagebox.showinfo(t("common.hint"), t("media_folder.builtin_locked"), parent=self.winfo_toplevel())
            return
        self._rename_folder_key(fkey)

    def _rename_folder_key(self, old_key: str) -> None:
        old_leaf = old_key.split(MEDIA_FOLDER_SEP)[-1]
        new_name = ask_media_folder_name_dialog(
            self.winfo_toplevel(),
            self.app,
            title=t("media_folder.dlg_rename_title"),
            prompt=t("media_folder.dlg_new_name_prompt"),
            initial_value=old_leaf,
            location_hint=t("media_folder.dlg_current_hint", folder=old_key),
            confirm_label_key="media_folder.btn_rename",
        )
        if not new_name or new_name == old_leaf:
            return
        try:
            root_dir = self.get_root_dir()
            old_path, new_path, canon_old, canon_new = rename_media_folder(root_dir, old_key, new_name)
        except Exception as exc:
            messagebox.showerror(t("common.error"), str(exc), parent=self.winfo_toplevel())
            return

        # 同步更新選取鍵
        remapped_sel: List[str] = []
        for sk in self._selected_keys:
            if sk == canon_old:
                remapped_sel.append(canon_new)
            elif sk.startswith(canon_old + MEDIA_FOLDER_SEP):
                remapped_sel.append(canon_new + sk[len(canon_old) :])
            else:
                remapped_sel.append(sk)
        self._selected_keys = remapped_sel

        self.log_fn(t("media_folder.log_renamed", old=canon_old, new=canon_new))
        self.on_folders_mutated(
            {
                "action": "renamed",
                "old_key": canon_old,
                "new_key": canon_new,
                "old_path": old_path,
                "new_path": new_path,
            }
        )

    def _action_open_selected_in_explorer(self) -> None:
        fkey = self._selected_single_real_folder()
        self._open_folder_in_explorer(fkey or "")

    def _open_folder_in_explorer(self, folder_key: str) -> None:
        try:
            root_dir = self.get_root_dir()
            target_path, _ck = resolve_safe_subfolder_path(root_dir, folder_key, allow_empty=True)
            if not target_path.exists():
                if not folder_key:
                    target_path.mkdir(parents=True, exist_ok=True)
                else:
                    messagebox.showwarning(
                        t("common.hint"),
                        t("media_folder.err_not_found", folder=folder_key),
                        parent=self.winfo_toplevel(),
                    )
                    return
            resolved = target_path.resolve()
            if os.name == "nt":
                c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.Popen(["explorer", str(resolved)], creationflags=c_flags)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(resolved)])
            else:
                subprocess.Popen(["xdg-open", str(resolved)])
        except Exception as exc:
            messagebox.showerror(t("common.error"), str(exc), parent=self.winfo_toplevel())

    def _action_delete_selected(self) -> None:
        fkey = self._selected_single_real_folder()
        if not fkey:
            messagebox.showinfo(t("common.hint"), t("media_folder.builtin_locked"), parent=self.winfo_toplevel())
            return
        self._delete_folder_key(fkey)

    def _delete_folder_key(self, folder_key: str) -> None:
        root_dir = self.get_root_dir()
        try:
            info = inspect_media_folder_contents(root_dir, folder_key)
        except Exception as exc:
            messagebox.showerror(t("common.error"), str(exc), parent=self.winfo_toplevel())
            return

        if not info["exists"]:
            self.on_folders_mutated({"action": "deleted_empty", "key": folder_key, "path": info["path"]})
            return

        if info["has_reparse"]:
            messagebox.showerror(
                t("common.error"),
                t("media_folder.err_reparse_in_folder", folder=folder_key),
                parent=self.winfo_toplevel(),
            )
            return

        # 情況 1：空資料夾 -> 單次確認即刪除
        if info["is_empty"]:
            if not messagebox.askyesno(
                t("media_folder.del_empty_title"),
                t("media_folder.del_empty_msg", folder=folder_key),
                parent=self.winfo_toplevel(),
            ):
                return
            res = delete_empty_media_folder(root_dir, folder_key)
            if not res["ok"]:
                show_scrollable_error_list_dialog(
                    self.winfo_toplevel(),
                    self.app,
                    t("media_folder.err_delete_title"),
                    t("media_folder.err_delete_header", folder=folder_key),
                    res["failures"],
                )
                return
            self._selected_keys = [BUILTIN_ALL_KEY]
            self.log_fn(t("media_folder.log_deleted_empty", folder=folder_key))
            self.on_folders_mutated({"action": "deleted_empty", "key": folder_key, "path": info["path"]})
            return

        # 情況 2：非空資料夾 -> 彈出雙模式防呆視窗
        mode = ask_non_empty_folder_delete_dialog(
            self.winfo_toplevel(),
            self.app,
            folder_key=folder_key,
            folder_path=info["path"],
            file_count=info["file_count"],
            subdir_count=info["subdir_count"],
            preview_files=info["files"],
        )
        if mode == "cancel":
            return

        if mode == "move_to_root":
            res = delete_media_folder_move_to_root(root_dir, folder_key)
            if res["moved"]:
                self.log_fn(t("media_folder.log_moved_to_root", folder=folder_key, count=len(res["moved"])))
            if res["folder_removed"]:
                self._selected_keys = [BUILTIN_ALL_KEY]
                self.log_fn(t("media_folder.log_deleted_empty", folder=folder_key))
            self.on_folders_mutated(
                {
                    "action": "deleted_move_to_root",
                    "key": folder_key,
                    "path": info["path"],
                    "moved": res["moved"],
                    "folder_removed": res["folder_removed"],
                }
            )
            if res["failures"]:
                show_scrollable_error_list_dialog(
                    self.winfo_toplevel(),
                    self.app,
                    t("media_folder.err_move_back_title"),
                    t("media_folder.err_move_back_header", folder=folder_key, count=len(res["failures"])),
                    res["failures"],
                )
        elif mode == "permanent":
            res = delete_media_folder_permanent(root_dir, folder_key)
            if res["folder_removed"]:
                self._selected_keys = [BUILTIN_ALL_KEY]
            self.log_fn(
                t("media_folder.log_deleted_permanent", folder=folder_key, count=len(res["deleted_files"]))
            )
            self.on_folders_mutated(
                {
                    "action": "deleted_permanent",
                    "key": folder_key,
                    "path": info["path"],
                    "deleted_files": res["deleted_files"],
                    "folder_removed": res["folder_removed"],
                }
            )
            if res["failures"]:
                show_scrollable_error_list_dialog(
                    self.winfo_toplevel(),
                    self.app,
                    t("media_folder.err_delete_title"),
                    t("media_folder.err_delete_header", folder=folder_key),
                    res["failures"],
                )

    def _change_folder_color(self, folder_key: str) -> None:
        if not folder_key or folder_key in (BUILTIN_ALL_KEY, BUILTIN_ROOT_KEY):
            return
        cur_color = self._lookup_folder_color(folder_key)
        chosen = ask_media_folder_color_dialog(
            self.winfo_toplevel(),
            self.app,
            folder_key=folder_key,
            current_color=cur_color,
        )
        if chosen is None:
            return
        new_color = validate_folder_color(chosen) if chosen else None
        if callable(self._on_folder_color_changed):
            self._on_folder_color_changed(folder_key, new_color)
        else:
            if new_color:
                self._folder_colors[folder_key] = new_color
            else:
                self._folder_colors.pop(folder_key, None)
            iid = self._key_to_iid.get(folder_key)
            if iid and self.tree.exists(iid):
                self.tree.item(iid, image=self._get_folder_icon(new_color))

    def _on_tree_right_click(self, event: tk.Event) -> None:
        row = self.tree.identify_row(event.y)
        menu = tk.Menu(self, tearoff=0)
        if not row or row in (BUILTIN_ALL_KEY, BUILTIN_ROOT_KEY):
            menu.add_command(
                label=t("media_folder.menu_new_top"),
                command=lambda: self.prompt_create_folder(""),
            )
            menu.add_separator()
            menu.add_command(
                label=t("media_folder.menu_open_explorer"),
                command=lambda: self._open_folder_in_explorer(""),
            )
        else:
            if row not in self.tree.selection():
                self.tree.selection_set((row,))
            fkey = self._iid_to_key.get(row, "")
            leaf = fkey.split(MEDIA_FOLDER_SEP)[-1] if fkey else ""
            menu.add_command(
                label=t("media_folder.menu_new_sub", name=leaf),
                command=lambda pk=fkey: self.prompt_create_folder(pk),
            )
            menu.add_command(
                label=t("media_folder.menu_new_top"),
                command=lambda: self.prompt_create_folder(""),
            )
            menu.add_separator()
            menu.add_command(
                label=t("media_folder.menu_rename", name=leaf),
                command=lambda fk=fkey: self._rename_folder_key(fk),
            )
            menu.add_command(
                label=t("media_folder.menu_change_color"),
                command=lambda fk=fkey: self._change_folder_color(fk),
            )
            menu.add_command(
                label=t("media_folder.menu_open_explorer"),
                command=lambda fk=fkey: self._open_folder_in_explorer(fk),
            )
            menu.add_separator()
            menu.add_command(
                label=t("media_folder.menu_delete", name=leaf),
                command=lambda fk=fkey: self._delete_folder_key(fk),
            )
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # ---------- 浮動拖曳提示卡與目標高亮 ----------

    def _show_ghost(self, text: str, x_root: int, y_root: int) -> None:
        if self._ghost_win is None or not self._ghost_win.winfo_exists():
            win = tk.Toplevel(self.winfo_toplevel())
            win.overrideredirect(True)
            try:
                win.attributes("-alpha", 0.78)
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

    def _set_hover_iid(self, target_iid: Optional[str]) -> None:
        if self._file_drop_hover_iid == target_iid:
            return
        if self._file_drop_hover_iid and self.tree.exists(self._file_drop_hover_iid):
            old_tags = [tg for tg in self.tree.item(self._file_drop_hover_iid, "tags") if tg != "drop_hover"]
            self.tree.item(self._file_drop_hover_iid, tags=tuple(old_tags))
        self._file_drop_hover_iid = target_iid
        if target_iid and self.tree.exists(target_iid):
            cur_tags = list(self.tree.item(target_iid, "tags"))
            if "drop_hover" not in cur_tags:
                cur_tags.append("drop_hover")
            self.tree.item(target_iid, tags=tuple(cur_tags))
            try:
                if self.tree.get_children(target_iid):
                    self.tree.item(target_iid, open=True)
            except Exception:
                pass

    # ---------- 資料夾樹內左鍵拖曳調整父子階層 ----------

    def _on_folder_drag_press(self, event: tk.Event) -> None:
        self._folder_drag_iid = None
        self._folder_drag_key = ""
        self._folder_dragging = False
        self._folder_drag_target_iid = None
        self._folder_drag_to_root = False

        region = self.tree.identify_region(event.x, event.y)
        if region not in ("tree", "cell"):
            return
        elem = str(self.tree.identify_element(event.x, event.y) or "")
        if "indicator" in elem:
            return
        iid = self.tree.identify_row(event.y)
        key = self._iid_to_key.get(iid, "")
        modifiers = int(getattr(event, "state", 0) or 0)
        selected = set(self.tree.selection())
        # 從已選實體資料夾列且未按 Ctrl/Shift 起拖＝搬移資料夾階層；否則交給共用連選
        if key and key not in (BUILTIN_ALL_KEY, BUILTIN_ROOT_KEY) and iid in selected and not (modifiers & 0x0005):
            self._folder_drag_iid = iid
            self._folder_drag_key = key
            self._folder_drag_start_xy = (event.x, event.y)

    def _on_folder_drag_motion(self, event: tk.Event) -> Optional[str]:
        if not self._folder_drag_iid or not self._folder_drag_key:
            return None
        dx = abs(event.x - self._folder_drag_start_xy[0])
        dy = abs(event.y - self._folder_drag_start_xy[1])
        if not self._folder_dragging and (dx + dy) < 6:
            return None
        self._folder_dragging = True
        self.tree.configure(cursor="hand2")

        src_key = self._folder_drag_key
        src_leaf = src_key.split(MEDIA_FOLDER_SEP)[-1]
        tgt_iid = self.tree.identify_row(event.y)

        if not tgt_iid or tgt_iid == BUILTIN_ROOT_KEY:
            self._folder_drag_target_iid = None
            self._folder_drag_to_root = True
            self._set_hover_iid(BUILTIN_ROOT_KEY if tgt_iid == BUILTIN_ROOT_KEY else None)
            self._show_ghost(t("media_folder.drag_folder_to_top", name=src_leaf), event.x_root, event.y_root)
            return "break"

        if tgt_iid == BUILTIN_ALL_KEY:
            self._folder_drag_target_iid = None
            self._folder_drag_to_root = False
            self._set_hover_iid(None)
            self._hide_ghost()
            return "break"

        tgt_key = self._iid_to_key.get(tgt_iid, "")
        if not tgt_key or is_folder_descendant_or_self(tgt_key, src_key):
            self._folder_drag_target_iid = None
            self._folder_drag_to_root = False
            self._set_hover_iid(None)
            self._show_ghost(
                t("media_folder.drag_folder_invalid", name=src_leaf, target=tgt_key or src_leaf),
                event.x_root,
                event.y_root,
            )
            return "break"

        self._folder_drag_target_iid = tgt_iid
        self._folder_drag_to_root = False
        self._set_hover_iid(tgt_iid)
        self._show_ghost(t("media_folder.drag_folder_into", name=src_leaf, target=tgt_key), event.x_root, event.y_root)
        return "break"

    def _on_folder_drag_release(self, _event: tk.Event) -> Optional[str]:
        self.tree.configure(cursor="")
        self._hide_ghost()
        self._set_hover_iid(None)

        was_dragging = self._folder_dragging
        src_key = self._folder_drag_key
        tgt_iid = self._folder_drag_target_iid
        to_root = self._folder_drag_to_root

        self._folder_drag_iid = None
        self._folder_drag_key = ""
        self._folder_dragging = False
        self._folder_drag_target_iid = None
        self._folder_drag_to_root = False

        if not was_dragging or not src_key:
            return None

        dest_parent_key = ""
        if not to_root:
            if not tgt_iid:
                return "break"
            dest_parent_key = self._iid_to_key.get(tgt_iid, "")
            if not dest_parent_key or dest_parent_key in (BUILTIN_ALL_KEY, BUILTIN_ROOT_KEY):
                return "break"

        try:
            root_dir = self.get_root_dir()
            old_path, new_path, canon_old, canon_new = move_media_folder(root_dir, src_key, dest_parent_key)
        except Exception as exc:
            messagebox.showwarning(t("common.hint"), str(exc), parent=self.winfo_toplevel())
            return "break"

        if canon_old != canon_new:
            self._selected_keys = [canon_new]
            self.log_fn(t("media_folder.log_moved_folder", old=canon_old, new=canon_new))
            self.on_folders_mutated(
                {
                    "action": "moved_folder",
                    "old_key": canon_old,
                    "new_key": canon_new,
                    "old_path": old_path,
                    "new_path": new_path,
                }
            )
        return "break"

    # ---------- 右側歷史清單拖曳歸類至左側資料夾樹 ----------

    def is_pointer_over(self, x_root: int, y_root: int) -> bool:
        """判斷螢幕座標是否落於左側資料夾樹可視區域內（供右側清單共用拖曳連選排除條件）。"""
        try:
            if not self.tree.winfo_exists() or not self.tree.winfo_ismapped():
                return False
            x = x_root - self.tree.winfo_rootx()
            y = y_root - self.tree.winfo_rooty()
            return 0 <= x < self.tree.winfo_width() and 0 <= y < self.tree.winfo_height()
        except tk.TclError:
            return False

    def attach_history_tree_drag(
        self,
        history_tree: ttk.Treeview,
        get_path_by_iid: Callable[[str], Optional[Path]],
    ) -> None:
        """將右側歷史 Treeview 綁定拖曳歸類，同時保留游標留於右側清單內的拖曳連選功能。"""
        enable_drag_multi_select(
            history_tree,
            exclude_drag=lambda ev: self.is_pointer_over(ev.x_root, ev.y_root),
        )

        def _on_press(event: tk.Event) -> None:
            row = history_tree.identify_row(event.y)
            if not row:
                self._file_drag_paths = []
                return
            cur_sel = list(history_tree.selection())
            iids = cur_sel if (row in cur_sel and len(cur_sel) > 1) else [row]
            paths: List[Path] = []
            for iid in iids:
                p = get_path_by_iid(iid)
                if p is not None and str(p) not in ("", "."):
                    paths.append(p)
            self._file_drag_paths = paths
            self._file_drag_start_xy = (event.x_root, event.y_root)
            self._file_dragging = False

        def _on_motion(event: tk.Event) -> None:
            if not self._file_drag_paths:
                return
            if not self.is_pointer_over(event.x_root, event.y_root):
                self._set_hover_iid(None)
                self._hide_ghost()
                try:
                    history_tree.configure(cursor="")
                except tk.TclError:
                    pass
                self._file_dragging = False
                return

            fy = event.y_root - self.tree.winfo_rooty()
            tgt_iid = self.tree.identify_row(fy)
            if not tgt_iid or tgt_iid == BUILTIN_ALL_KEY:
                self._set_hover_iid(None)
                self._hide_ghost()
                try:
                    history_tree.configure(cursor="")
                except tk.TclError:
                    pass
                self._file_dragging = False
                return

            dx = abs(event.x_root - self._file_drag_start_xy[0])
            dy = abs(event.y_root - self._file_drag_start_xy[1])
            if not self._file_dragging and (dx + dy) < 8:
                return

            self._file_dragging = True
            try:
                history_tree.configure(cursor="hand2")
            except tk.TclError:
                pass
            self._set_hover_iid(tgt_iid)

            cnt = len(self._file_drag_paths)
            lead = (
                t("media_folder.drag_files_multi", count=cnt)
                if cnt > 1
                else self._file_drag_paths[0].name[:24]
            )
            tgt_key = self._iid_to_key.get(tgt_iid, "")
            if tgt_key == BUILTIN_ROOT_KEY:
                ghost = t("media_folder.drag_files_to_root", item=lead)
            else:
                ghost = t("media_folder.drag_files_to_folder", item=lead, target=tgt_key)
            self._show_ghost(ghost, event.x_root, event.y_root)

        def _on_release(_event: tk.Event) -> None:
            try:
                history_tree.configure(cursor="")
            except tk.TclError:
                pass
            self._hide_ghost()
            was_dragging = self._file_dragging
            paths = list(self._file_drag_paths)
            tgt_iid = self._file_drop_hover_iid
            self._set_hover_iid(None)
            self._file_dragging = False
            self._file_drag_paths = []

            if not was_dragging or not paths or not tgt_iid or tgt_iid == BUILTIN_ALL_KEY:
                return
            tgt_key = self._iid_to_key.get(tgt_iid, "")
            if not tgt_key:
                return
            dest_folder_key = "" if tgt_key == BUILTIN_ROOT_KEY else tgt_key
            self.on_files_dropped(paths, dest_folder_key)

        history_tree.bind("<ButtonPress-1>", _on_press, add="+")
        history_tree.bind("<B1-Motion>", _on_motion, add="+")
        history_tree.bind("<ButtonRelease-1>", _on_release, add="+")

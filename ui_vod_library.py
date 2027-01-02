"""ui_vod_library.py - 本機直播庫管理視窗"""



from __future__ import annotations



import os
from i18n import (
    canonicalize_builtin_name,
    canonicalize_builtin_path,
    localize_builtin_name,
    localize_builtin_path,
    t,
    to_canonical_zh,
    tr_log,
    tr_text,
)
import re

import shutil

import stat

import subprocess

import threading

import time

import hashlib

import copy

import tkinter as tk
from ui_theme import (
    bind_tree_standard_shortcuts,
    create_scrollable_readonly_text,
    enable_drag_multi_select,
    get_theme_palette,
)
from thumbnail_cache import (
    AUDIO_EXTS,
    ThumbnailManager,
    VIDEO_EXTS,
    classify_media_kind,
    find_local_cover_image,
    get_placeholder_png_bytes,
    make_thumb_request_key,
    normalize_thumb_path_key,
)
from ui_tags_groups import (
    _FolderTreeDragHelper,
    VodGroupManagerDialog,
    delete_group_indices,
    group_tree_indices_from_selection,
    is_group_descendant_or_self,
    move_group_subtrees,
    remap_group_subtree_paths,
)



from bot import format_seconds

from media_ops import (

    format_vod_segment_label,

    load_clips_from_mp4_batch,

    merge_vod_segments_lossless,

    register_stream_recording_to_library,

    sanitize_filename,

    scan_local_vod_library,

)

from models import (

    HighlightClip,

    LocalVodEntry,

    VOD_GROUP_SEP,

    _pick_contrast_fg,

    extract_streamer_from_group_key,

    format_vod_group_key,

    resolve_vod_group_color,

    split_vod_group_key,

    vod_group_matches_filter,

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

    Dict,

    List,

    Optional,

    Sequence,

    Tuple,

)


def resolve_vod_entry_thumbnail_source(
    entry: LocalVodEntry,
    downloads_dir: Optional[Path] = None,
) -> Tuple[Optional[Path], str]:
    """
    純本機解析直播條目縮圖來源（嚴絕連網抓圖）：
    1. 優先尋找該場直播同目錄／同名前綴的現成本機封面圖（.webp/.jpg/.jpeg/.png）。
    2. 無封面時取第一個存在且非空的本機影片檔（原片、側錄或外部匯入影片）。
    3. 僅有純音檔回傳 (audio_path, 'audio')；無任何實體檔與封面時回傳 (None, 'video') 顯示占位圖。
    """
    base_dl = Path(downloads_dir) if downloads_dir is not None else (_APP_ROOT_DIR / "downloads")
    stem_hints: List[str] = []
    search_dirs: List[Path] = []
    dedicated_dirs: List[Path] = []

    if entry.video_path is not None:
        if entry.video_path.stem:
            stem_hints.append(entry.video_path.stem)
        search_dirs.append(entry.video_path.parent)

    if entry.info_path is not None:
        st = entry.info_path.name
        if st.lower().endswith(".info.json"):
            st = st[:-10]
        else:
            st = entry.info_path.stem
        if st:
            stem_hints.append(st)
        search_dirs.append(entry.info_path.parent)

    if entry.chat_path is not None:
        st = entry.chat_path.name
        if st.lower().endswith(".live_chat.json"):
            st = st[:-15]
        else:
            st = entry.chat_path.stem
        if st:
            stem_hints.append(st)
        search_dirs.append(entry.chat_path.parent)

    if entry.folder_name and not entry.is_external:
        stem_hints.append(entry.folder_name)
        vod_dir = base_dl / entry.folder_name
        if vod_dir.is_dir():
            search_dirs.append(vod_dir)
            dedicated_dirs.append(vod_dir)

    for seg in (entry.segments or []):
        if not isinstance(seg, dict):
            continue
        sp_raw = str(seg.get("path") or "").strip()
        if not sp_raw:
            continue
        sp = Path(sp_raw)
        if sp.stem:
            stem_hints.append(sp.stem)
        parent_dir = sp.parent
        search_dirs.append(parent_dir)
        try:
            if not entry.is_external and parent_dir.is_dir() and parent_dir.resolve() != base_dl.resolve():
                if str(parent_dir.resolve()).casefold().startswith(str(base_dl.resolve()).casefold() + os.sep):
                    dedicated_dirs.append(parent_dir)
        except OSError:
            pass

    cover = find_local_cover_image(
        search_dirs,
        stem_hints=stem_hints,
        allow_any_in_dedicated_dirs=dedicated_dirs,
    )
    if cover is not None:
        return cover, "image"

    # 2. 退回第一個存在且非空的本機影片檔
    video_candidates: List[Path] = []
    if entry.video_path is not None:
        video_candidates.append(entry.video_path)
    for seg in (entry.segments or []):
        if isinstance(seg, dict):
            sp_raw = str(seg.get("path") or "").strip()
            if sp_raw:
                video_candidates.append(Path(sp_raw))

    audio_fallback: Optional[Path] = None
    for cand in video_candidates:
        try:
            if not cand.is_file() or cand.stat().st_size <= 0:
                continue
        except OSError:
            continue
        ext = cand.suffix.lower()
        if ext in VIDEO_EXTS:
            return cand, "video"
        if ext in AUDIO_EXTS and audio_fallback is None:
            audio_fallback = cand

    if audio_fallback is not None:
        return audio_fallback, "audio"
    return None, "video"

def folder_selection_matches_groups(
    selected_keys: Sequence[str],
    group_values: Sequence[str],
) -> bool:
    """判斷分類樹多選是否命中聯集；內建全部／未分類節點有明確語意。"""
    keys = list(selected_keys)
    values = list(group_values)
    if not keys or "__all__" in keys:
        return True
    if "__unassigned__" in keys and not values:
        return True
    custom_keys = [key for key in keys if key not in ("__all__", "__unassigned__")]
    return any(vod_group_matches_filter(value, key) for value in values for key in custom_keys)


_PROTECTED_ROOT_NAMES = frozenset({"downloads", "clips", "video_downloads", "image_downloads"})
_WIN_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
_APP_ROOT_DIR = Path(__file__).resolve().parent
_PROJECT_MANAGED_ROOTS = frozenset(
    str((_APP_ROOT_DIR / name).resolve()).casefold() for name in _PROTECTED_ROOT_NAMES
)


def _is_symlink_or_reparse_point(path: Path) -> bool:
    """檢查路徑是否為符號連結或 Windows 重解析點（含 NTFS 目錄接合點 Junction）。"""
    p = Path(path)
    try:
        if p.is_symlink():
            return True
    except OSError:
        return True
    try:
        st = os.lstat(str(p))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs and (attrs & _WIN_FILE_ATTRIBUTE_REPARSE_POINT):
        return True
    return False


def _has_reparse_in_chain(target: Path, stop_root: Path) -> bool:
    """由 target 逐層向上檢查至 stop_root（含兩端），任一層為符號連結或重解析點即回傳 True。"""
    try:
        stop_norm = os.path.normcase(os.path.abspath(str(stop_root)))
    except OSError:
        return True
    if _is_symlink_or_reparse_point(stop_root):
        return True
    cur = Path(os.path.abspath(str(target)))
    for _ in range(64):
        if _is_symlink_or_reparse_point(cur):
            return True
        if os.path.normcase(str(cur)) == stop_norm:
            return False
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def _safe_rmtree_no_reparse(root_dir: Path) -> None:
    """防符號連結與 NTFS 接合點遞迴刪除資料夾：遇重解析點或符號連結立即拒絕遞迴內容並拋出 OSError。"""
    p = Path(root_dir)
    if _is_symlink_or_reparse_point(p):
        raise OSError(tr_log(f"拒絕刪除符號連結或重解析點目錄：{p}"))
    if not p.exists():
        return
    if not p.is_dir():
        raise OSError(tr_log(f"目標並非資料夾：{p}"))

    with os.scandir(str(p)) as it:
        entries = list(it)
    for entry in entries:
        ep = Path(entry.path)
        if _is_symlink_or_reparse_point(ep):
            raise OSError(tr_log(f"偵測到符號連結或重解析點，已拒絕刪除：{ep}"))
        if entry.is_dir(follow_symlinks=False):
            _safe_rmtree_no_reparse(ep)
        else:
            ep.unlink()
    p.rmdir()


def _is_safe_managed_subdir(candidate: Path, managed_root: Path) -> bool:
    """驗證 candidate 確為 managed_root 底下的直屬受管子資料夾（防符號連結／接合點、保護根目錄集合與保留名稱）。"""
    cand_p = Path(candidate)
    root_p = Path(managed_root)
    if _is_symlink_or_reparse_point(root_p) or _is_symlink_or_reparse_point(cand_p):
        return False
    if _is_symlink_or_reparse_point(cand_p.parent):
        return False
    try:
        root_res = root_p.resolve()
        cand_res = cand_p.resolve()
    except (OSError, RuntimeError):
        return False
    if _is_symlink_or_reparse_point(root_res) or _is_symlink_or_reparse_point(cand_res):
        return False
    if cand_res == root_res:
        return False
    if cand_res.parent != root_res:
        return False
    if cand_res.name.lower() in _PROTECTED_ROOT_NAMES:
        return False
    if str(cand_res).casefold() in _PROJECT_MANAGED_ROOTS:
        return False
    return True


def _collect_entry_managed_download_subfolders(entry: LocalVodEntry, downloads_root: Path) -> List[Path]:
    """收集同一場（含多段歸併側錄＋VOD）直播在 downloads/ 下全部受管子資料夾，確保連同彈幕與伴隨檔徹底清除。"""
    dl_root_raw = Path(downloads_root)
    if _is_symlink_or_reparse_point(dl_root_raw):
        return []
    try:
        root = dl_root_raw.resolve()
    except (OSError, RuntimeError):
        return []
    if _is_symlink_or_reparse_point(root):
        return []
    folders: dict[str, Path] = {}

    def _add_if_safe_dir(folder: Optional[Path]) -> None:
        if folder is None or _is_symlink_or_reparse_point(folder):
            return
        if not _is_safe_managed_subdir(folder, root):
            return
        try:
            res = folder.resolve()
        except (OSError, RuntimeError):
            return
        if not _is_symlink_or_reparse_point(res) and res.is_dir() and _is_safe_managed_subdir(res, root):
            folders[str(res).casefold()] = res

    folder_name = str(getattr(entry, "folder_name", "") or "").strip()
    if folder_name:
        _add_if_safe_dir(root / folder_name)

    asset_paths: List[Path] = []
    for attr in ("video_path", "chat_path", "subtitle_path", "info_path"):
        p = getattr(entry, attr, None)
        if p is not None:
            asset_paths.append(Path(p))
    for seg in getattr(entry, "segments", None) or []:
        raw_p = seg.get("path") if isinstance(seg, dict) else ""
        if raw_p:
            asset_paths.append(Path(str(raw_p)))

    for ap in asset_paths:
        if _is_symlink_or_reparse_point(ap) or _is_symlink_or_reparse_point(ap.parent):
            continue
        _add_if_safe_dir(ap.parent)
    return list(folders.values())


def _registered_live_subfolders(entry: LocalVodEntry, downloads_root: Path) -> List[Path]:
    """只回傳登記分段所屬、且具側錄標記的 downloads 直屬子資料夾。"""
    if _is_symlink_or_reparse_point(downloads_root):
        return []
    try:
        root = Path(downloads_root).resolve()
    except (OSError, RuntimeError):
        return []
    paths: List[Path] = []
    vp = getattr(entry, "video_path", None)
    if vp:
        paths.append(Path(vp))
    for segment in getattr(entry, "segments", None) or []:
        raw_path = segment.get("path") if isinstance(segment, dict) else ""
        if raw_path:
            paths.append(Path(str(raw_path)))
    folders: dict[str, Path] = {}
    for path in paths:
        if _is_symlink_or_reparse_point(path) or _is_symlink_or_reparse_point(path.parent):
            continue
        try:
            parent = path.resolve().parent
            if not _is_safe_managed_subdir(parent, root):
                continue
            marker = parent / ".vtpulse_live_stream"
            if parent.is_dir() and not _is_symlink_or_reparse_point(marker) and marker.is_file():
                folders[str(parent).casefold()] = parent
        except (OSError, RuntimeError):
            continue
    return list(folders.values())


_VOD_VIDEO_FILE_EXTS = frozenset({
    ".mp4", ".mkv", ".webm", ".mov", ".m4v", ".flv", ".ts", ".avi", ".wmv",
})
_VOD_AUDIO_FILE_EXTS = frozenset({
    ".m4a", ".opus", ".mp3", ".wav", ".aac", ".flac", ".ogg",
})
_COMPANION_EXACT_SUFFIXES = frozenset({
    ".info.json", ".live_chat.json", ".twitch_chat.jsonl", ".danmaku.xml", ".xml",
    ".description", ".annotations.xml", ".jpg", ".jpeg", ".png", ".webp",
    ".vtt", ".srt", ".ass", ".lrc",
    ".m4a", ".opus", ".mp3", ".wav", ".aac", ".flac", ".ogg",
    ".part", ".ytdl", "_ad_cuts.txt",
})
_VIDEO_AND_CHAT_COMPANION_SUFFIXES = frozenset({
    ".live_chat.json", ".twitch_chat.jsonl", ".danmaku.xml",
    ".m4a", ".opus", ".mp3", ".wav", ".aac", ".flac", ".ogg",
})
_COMPANION_SUB_LANG_RE = re.compile(r"^\.[a-z0-9_-]{2,16}\.(?:vtt|srt|ass|ttml|srv[123])$")


def _path_cf_key(p: Path) -> str:
    try:
        return str(Path(p).resolve()).casefold()
    except (OSError, RuntimeError):
        return str(p).casefold()


def _is_strict_companion_for_stems(
    filename: str,
    owned_stems: Sequence[str],
    *,
    allowed_exact_suffixes: frozenset = _COMPANION_EXACT_SUFFIXES,
    allow_lang_subs: bool = True,
) -> bool:
    """精準比對同主檔名伴隨檔後綴（絕不使用寬鬆 stem + '_' 前綴誤傷他場檔案）。"""
    low = filename.casefold()
    for stem in owned_stems:
        if not stem or not low.startswith(stem):
            continue
        rest = low[len(stem):]
        if rest in allowed_exact_suffixes:
            return True
        if allow_lang_subs and _COMPANION_SUB_LANG_RE.fullmatch(rest):
            return True
    return False


def _folder_has_foreign_videos(
    folder: Path,
    owned_keys: set,
    owned_extra_keys: Optional[set] = None,
) -> bool:
    """資料夾內是否存在不屬於「所選場次」的影片、純音訊或他場 .info.json（Fail-Closed 防誤刪判定）。"""
    if _is_symlink_or_reparse_point(folder):
        return True
    extra_keys = owned_extra_keys or set()
    try:
        children = list(Path(folder).iterdir())
        owned_stems: set = set()
        for f in children:
            if _is_symlink_or_reparse_point(f):
                return True
            if not f.is_file():
                continue
            k = _path_cf_key(f)
            if k in owned_keys:
                owned_stems.add(f.stem.casefold())
            elif k in extra_keys:
                low_f = f.name.casefold()
                if low_f.endswith(".info.json"):
                    owned_stems.add(low_f[: -len(".info.json")])
                else:
                    owned_stems.add(f.stem.casefold())

        for f in children:
            if not f.is_file():
                continue
            k = _path_cf_key(f)
            ext = f.suffix.lower()
            low = f.name.casefold()
            if ext in _VOD_VIDEO_FILE_EXTS:
                if k not in owned_keys:
                    return True
            elif ext in _VOD_AUDIO_FILE_EXTS:
                if k not in owned_keys and f.stem.casefold() not in owned_stems:
                    return True
            elif low.endswith(".info.json"):
                info_stem = low[: -len(".info.json")]
                if k not in extra_keys and k not in owned_keys and info_stem not in owned_stems:
                    return True
    except OSError:
        return True
    return False


def _shared_folder_owned_targets(
    folder: Path,
    owned_keys: set,
    extra_assets: Sequence[Path],
    *,
    video_and_chat_only: bool = False,
) -> List[Path]:
    """共用資料夾內僅收集屬於所選場次的影片與嚴格同主檔名伴隨檔，絕不整夾刪除或寬鬆前綴誤刪。"""
    if _is_symlink_or_reparse_point(folder):
        return []
    folder_key = _path_cf_key(folder)
    targets: dict[str, Path] = {}
    owned_stems: List[str] = []
    try:
        children = [f for f in Path(folder).iterdir() if not _is_symlink_or_reparse_point(f) and f.is_file()]
    except OSError:
        return []
    for f in children:
        if _path_cf_key(f) in owned_keys:
            targets[_path_cf_key(f)] = f
            owned_stems.append(f.stem.casefold())

    allowed_suffixes = _VIDEO_AND_CHAT_COMPANION_SUFFIXES if video_and_chat_only else _COMPANION_EXACT_SUFFIXES
    allow_lang_subs = not video_and_chat_only
    for f in children:
        k = _path_cf_key(f)
        if k in targets or f.suffix.lower() in _VOD_VIDEO_FILE_EXTS:
            continue
        if _is_strict_companion_for_stems(
            f.name,
            owned_stems,
            allowed_exact_suffixes=allowed_suffixes,
            allow_lang_subs=allow_lang_subs,
        ):
            targets[k] = f
    for ap in extra_assets:
        try:
            if (
                not _is_symlink_or_reparse_point(ap)
                and ap.is_file()
                and _path_cf_key(ap.parent) == folder_key
                and ap.suffix.lower() not in _VOD_VIDEO_FILE_EXTS
            ):
                targets[_path_cf_key(ap)] = ap
        except OSError:
            continue
    return list(targets.values())


def collect_managed_vod_delete_targets(
    entries: Sequence[LocalVodEntry],
    downloads_dir: Path,
    mode: str,
    clips_base: Optional[Path] = None,
) -> List[Path]:
    """
    依刪除模式安全收集受管刪除目標：
    - 嚴格保護 downloads/、clips/、video_downloads/、image_downloads/ 根目錄本身。
    - 逐層攔截符號連結與 Windows NTFS 接合點，絕不穿透刪除外部目錄。
    - 嚴格保護外部匯入影片所在的任意外部資料夾，不整夾刪除。
    - 共用子資料夾於所有模式（含 video_and_chat）均僅刪所選場次登記檔與嚴格同主檔名伴隨檔。
    """
    dl_raw = Path(downloads_dir)
    if _is_symlink_or_reparse_point(dl_raw):
        return []
    try:
        dl_root = dl_raw.resolve()
    except (OSError, RuntimeError):
        return []
    if _is_symlink_or_reparse_point(dl_root):
        return []

    cb_raw = Path(clips_base) if clips_base is not None else (dl_root.parent / "clips")
    cb_safe = not _is_symlink_or_reparse_point(cb_raw)
    cb_root: Optional[Path] = None
    if cb_safe:
        try:
            cb_root = cb_raw.resolve()
            if _is_symlink_or_reparse_point(cb_root):
                cb_safe = False
                cb_root = None
        except (OSError, RuntimeError):
            cb_safe = False
            cb_root = None

    seen: dict[str, Path] = {}

    def _add_target(p: Path) -> None:
        if _is_symlink_or_reparse_point(p):
            return
        # Collaboration folders are managed by their projects.
        try:
            p.resolve().relative_to(dl_root / "collabs")
            return
        except ValueError:
            pass
        except (OSError, RuntimeError):
            return
        # 逐層防重解析點驗證：目標必位於 dl_root 或 cb_root 內且鏈路上無符號連結／接合點
        inside_dl = False
        inside_cb = False
        try:
            p_res = p.resolve()
            try:
                p_res.relative_to(dl_root)
                inside_dl = p_res != dl_root and not _has_reparse_in_chain(p, dl_root)
            except ValueError:
                inside_dl = False
            if cb_safe and cb_root is not None:
                try:
                    p_res.relative_to(cb_root)
                    inside_cb = p_res != cb_root and not _has_reparse_in_chain(p, cb_root)
                except ValueError:
                    inside_cb = False
        except (OSError, RuntimeError):
            return
        if not (inside_dl or inside_cb):
            return
        key = str(p_res).casefold()
        if key not in seen:
            seen[key] = p

    def _is_inside_downloads(p: Path) -> bool:
        if _is_symlink_or_reparse_point(p) or _has_reparse_in_chain(p, dl_root):
            return False
        try:
            p_res = p.resolve()
            p_res.relative_to(dl_root)
            return p_res != dl_root
        except (OSError, RuntimeError, ValueError):
            return False

    owned_video_keys: set = set()
    owned_extra_keys: set = set()
    for _oe in entries:
        if _oe.is_external and mode != "clips_only":
            continue
        if _oe.video_path and not _is_symlink_or_reparse_point(Path(_oe.video_path)):
            owned_video_keys.add(_path_cf_key(Path(_oe.video_path)))
        for _seg in (_oe.segments or []):
            if isinstance(_seg, dict) and str(_seg.get("path") or "").strip():
                _sp = Path(str(_seg.get("path")))
                if not _is_symlink_or_reparse_point(_sp):
                    owned_video_keys.add(_path_cf_key(_sp))
        for _attr in ("chat_path", "subtitle_path", "info_path"):
            _ep = getattr(_oe, _attr, None)
            if _ep and not _is_symlink_or_reparse_point(Path(_ep)):
                owned_extra_keys.add(_path_cf_key(Path(_ep)))

    def _add_folder_or_owned(folder: Path, extra_assets: Sequence[Path]) -> bool:
        """回傳 True 表示該資料夾為共用資料夾（只刪屬於所選場次的檔案）。"""
        if _is_symlink_or_reparse_point(folder):
            return True
        if _folder_has_foreign_videos(folder, owned_video_keys, owned_extra_keys=owned_extra_keys):
            for fp in _shared_folder_owned_targets(folder, owned_video_keys, extra_assets):
                _add_target(fp)
            return True
        _add_target(folder)
        return False

    for e in entries:
        if e.is_external and mode != "clips_only":
            continue
        managed_dl_folders = _collect_entry_managed_download_subfolders(e, dl_root)
        extra_assets = [
            Path(p) for p in (getattr(e, "chat_path", None), getattr(e, "subtitle_path", None), getattr(e, "info_path", None)) if p
        ]
        shared_names = {
            f.name
            for f in managed_dl_folders
            if _folder_has_foreign_videos(f, owned_video_keys, owned_extra_keys=owned_extra_keys)
        }
        segment_paths = [
            Path(str(seg.get("path")))
            for seg in (e.segments or [])
            if isinstance(seg, dict) and str(seg.get("path") or "").strip()
        ]
        safe_clip_dirs: List[Path] = []
        safe_clip_dir_keys: set = set()

        def _add_safe_clip_dir(cand_clip: Path) -> None:
            if (
                not cand_clip
                or _is_symlink_or_reparse_point(cand_clip)
                or not cand_clip.is_dir()
                or not _is_safe_managed_subdir(cand_clip, cb_root)
                or cand_clip.name in shared_names
            ):
                return
            ck = _path_cf_key(cand_clip)
            if ck not in safe_clip_dir_keys:
                safe_clip_dir_keys.add(ck)
                safe_clip_dirs.append(cand_clip)

        if cb_safe and cb_root is not None:
            if e.clip_dir:
                _add_safe_clip_dir(e.clip_dir)
            for cf in (e.clip_files or []):
                try:
                    if cf.parent != cb_root:
                        _add_safe_clip_dir(cf.parent)
                except OSError:
                    continue
            for sub_dl in managed_dl_folders:
                if sub_dl.name in shared_names:
                    continue
                _add_safe_clip_dir(cb_root / sub_dl.name)

        if mode == "video_only":
            if e.video_path and not _is_symlink_or_reparse_point(e.video_path) and e.video_path.is_file() and _is_inside_downloads(e.video_path):
                _add_target(e.video_path)
            for sp in segment_paths:
                if not _is_symlink_or_reparse_point(sp) and sp.is_file() and _is_inside_downloads(sp):
                    _add_target(sp)
        elif mode == "video_and_chat":
            if e.video_path and not _is_symlink_or_reparse_point(e.video_path) and e.video_path.is_file() and _is_inside_downloads(e.video_path):
                _add_target(e.video_path)
            for sp in segment_paths:
                if not _is_symlink_or_reparse_point(sp) and sp.is_file() and _is_inside_downloads(sp):
                    _add_target(sp)
            if e.chat_path and not _is_symlink_or_reparse_point(e.chat_path) and e.chat_path.is_file() and _is_inside_downloads(e.chat_path):
                _add_target(e.chat_path)
            for folder in managed_dl_folders:
                if folder.name in shared_names:
                    # 共用子資料夾僅刪所選場次登記之影片／分段／聊天室與嚴格同主檔名伴隨檔，禁止整夾無差別 glob
                    chat_extra = [Path(e.chat_path)] if e.chat_path else []
                    for fp in _shared_folder_owned_targets(
                        folder,
                        owned_video_keys,
                        chat_extra,
                        video_and_chat_only=True,
                    ):
                        _add_target(fp)
                else:
                    for pat in ("*.m4a", "*.webm", "*.opus", "*.mp3", "*.wav", "*.live_chat.json", "*.twitch_chat.jsonl", "*.danmaku.xml"):
                        for fp in folder.glob(pat):
                            if not _is_symlink_or_reparse_point(fp) and fp.is_file():
                                _add_target(fp)
        elif mode == "downloads_all":
            for folder in managed_dl_folders:
                _add_folder_or_owned(folder, extra_assets)
            for sp in segment_paths:
                if not _is_symlink_or_reparse_point(sp) and sp.is_file() and _is_inside_downloads(sp):
                    if not any(sp.resolve().parent == f.resolve() for f in managed_dl_folders):
                        _add_target(sp)
        elif mode == "clips_only":
            for cd in safe_clip_dirs:
                _add_target(cd)
        else:
            # mode == "all": 徹底刪除 downloads/ 全部受管關聯資料夾（含彈幕、info.json、字幕等）與 clips/ 精華資料夾
            for folder in managed_dl_folders:
                _add_folder_or_owned(folder, extra_assets)
            for sp in segment_paths:
                if not _is_symlink_or_reparse_point(sp) and sp.is_file() and _is_inside_downloads(sp):
                    if not any(sp.resolve().parent == f.resolve() for f in managed_dl_folders):
                        _add_target(sp)
            for cd in safe_clip_dirs:
                _add_target(cd)

    return list(seen.values())


class VodLibraryWindow(tk.Toplevel):

    """本機舊直播庫與已切精華檢視視窗（支援主播辨識、自訂群組與顏色分類、搜尋舊直播、播放切片、一鍵載回主畫面）"""



    def __init__(self, app: "ClipperApp") -> None:

        super().__init__(app)

        self.app = app

        self.title(tr_text("本機直播庫與已切精華總覽"))

        sw = self.winfo_screenwidth()

        sh = self.winfo_screenheight()

        dw = min(max(1100, int(sw * 0.74)), max(920, sw - 50))

        dh = min(max(680, int(sh * 0.78)), max(580, sh - 70))

        dx = max(10, (sw - dw) // 2)

        dy = max(10, (sh - dh) // 2)

        self.geometry(f"{dw}x{dh}+{dx}+{dy}")

        self.minsize(900, 560)

        self.transient(app)



        self._all_entries: List[LocalVodEntry] = []

        self._filtered_entries: List[LocalVodEntry] = []

        self._current_entry: Optional[LocalVodEntry] = None

        self._current_clips: List[tuple[Path, Optional[HighlightClip]]] = []

        self._clip_meta_cache: dict[Path, Optional[HighlightClip]] = {}

        self.search_var = tk.StringVar()

        self.group_filter_var = tk.StringVar(value="全部主播")

        self.tag_filter_var = tk.StringVar(value="全部類型")

        self._syncing_folder_tree: bool = False

        self._vod_drag_indices: List[int] = []

        self._vod_drag_start_xy: tuple[int, int] = (0, 0)

        self._vod_dragging: bool = False

        self._vod_drag_target_iid: Optional[str] = None

        self._vod_ghost_win: Optional[tk.Toplevel] = None

        self._vod_ghost_lbl: Optional[tk.Label] = None

        self._folder_iid_to_key: dict[str, str] = {}
        self._folder_drag_helper: Optional[_FolderTreeDragHelper] = None
        self._selected_folder_filter_keys: List[str] = []
        self._folder_filter_active: bool = False

        self._vod_undo_stack: List[tuple[dict[str, dict[str, Any]], dict[str, str], dict[str, dict[str, Any]]]] = []



        self._build_ui()

        self._refresh_group_controls()

        self.refresh_library()

        self._library_focus_refresh_id: Optional[str] = None
        self.bind("<FocusIn>", self._queue_focus_refresh, add="+")
        self.bind("<Activate>", self._queue_focus_refresh, add="+")
        self.bind("<F5>", self._on_f5_refresh)
        self.bind("<Control-f>", self._focus_search_entry)
        self.bind("<Control-F>", self._focus_search_entry)

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _on_f5_refresh(self, _event: object = None) -> str:
        self.refresh_library()
        return "break"

    def _focus_search_entry(self, _event: object = None) -> str:
        ent = getattr(self, "search_ent", None)
        if ent is not None and ent.winfo_exists():
            ent.focus_set()
            ent.selection_range(0, "end")
            ent.icursor("end")
        return "break"

    def _clear_search(self) -> None:
        self.search_var.set("")
        ent = getattr(self, "search_ent", None)
        if ent is not None and ent.winfo_exists():
            ent.focus_set()



    def _build_ui(self) -> None:

        top_bar = ttk.Frame(self)
        top_bar.pack(fill="x", padx=10, pady=(8, 4))

        top_row1 = ttk.Frame(top_bar)
        top_row1.pack(fill="x", pady=(0, 4))

        ttk.Label(top_row1, text="搜尋：").pack(side="left")

        self.search_ent = ttk.Entry(top_row1, textvariable=self.search_var, width=20)
        self.search_ent.pack(side="left", padx=(4, 4))

        self.search_clear_btn = ttk.Button(
            top_row1,
            text=t("lib.search_clear_btn"),
            command=self._clear_search,
        )
        self.search_clear_btn.pack(side="left", padx=(0, 8))

        self.search_var.trace_add("write", lambda *_: self._apply_filter())

        ttk.Label(top_row1, text="主播：").pack(side="left")

        self.group_filter_cb = ttk.Combobox(
            top_row1,
            textvariable=self.group_filter_var,
            state="readonly",
            width=46,
        )
        self.group_filter_cb.pack(side="left", padx=(2, 6))
        self.group_filter_cb.bind("<<ComboboxSelected>>", self._on_group_filter_combo_select)

        ttk.Label(top_row1, text="遊戲／類型：").pack(side="left")

        self.tag_filter_cb = ttk.Combobox(
            top_row1,
            textvariable=self.tag_filter_var,
            state="readonly",
            width=22,
        )
        self.tag_filter_cb.pack(side="left", padx=(2, 0))
        self.tag_filter_cb.bind("<<ComboboxSelected>>", lambda _e: self._apply_filter())

        top_row2 = ttk.Frame(top_bar)
        top_row2.pack(fill="x")

        ttk.Button(top_row2, text="🏷️ 管理標籤", command=self._edit_selected_vod_tags).pack(side="left", padx=(0, 5))

        ttk.Button(top_row2, text="🎨 管理資料夾", command=self._open_group_manager).pack(side="left", padx=(0, 5))

        ttk.Button(top_row2, text="＋ 匯入外部影片", command=self._import_external_vods).pack(side="left", padx=(0, 5))

        self.refresh_btn = ttk.Button(top_row2, text=t("lib.refresh_btn"), command=self.refresh_library)
        self.refresh_btn.pack(side="left", padx=(0, 8))

        self.summary_var = tk.StringVar(value="正在掃描本機直播庫...")

        ttk.Label(top_row2, textvariable=self.summary_var, foreground="#555").pack(side="left")



        # 主工作區左右分割：左側資料夾樹（支援直接把直播拖曳放入）、右側上下分割（舊直播清單＋已切精華）

        main_split = ttk.PanedWindow(self, orient="horizontal")

        main_split.pack(fill="both", expand=True, padx=10, pady=4)



        folder_frame = ttk.LabelFrame(main_split, text="📁 分類資料夾（可直接拖曳直播放入）")

        folder_box = ttk.Frame(folder_frame)

        folder_box.pack(fill="both", expand=True, padx=4, pady=4)

        self.folder_tree = ttk.Treeview(folder_box, show="tree", selectmode="extended")

        self.folder_tree.column("#0", width=210, minwidth=150, anchor="w")

        f_scroll = ttk.Scrollbar(folder_box, orient="vertical", command=self.folder_tree.yview)

        self.folder_tree.configure(yscrollcommand=f_scroll.set)

        self.folder_tree.pack(side="left", fill="both", expand=True)

        f_scroll.pack(side="right", fill="y")

        self.folder_tree.tag_configure("drop_hover", background="#bfdbfe", foreground="#1e3a8a")

        self.folder_tree.bind("<<TreeviewSelect>>", self._on_folder_tree_select)

        self.folder_tree.bind("<Button-3>", self._on_folder_tree_right_click)

        self.folder_tree.bind("<F2>", lambda _e: (self._quick_rename_selected_folder_from_lib(), "break")[1])

        bind_tree_standard_shortcuts(
            self.folder_tree,
            on_delete=self._quick_delete_selected_folder_from_lib,
            get_all_iids=self._all_folder_tree_iids,
        )

        self._folder_drag_helper = _FolderTreeDragHelper(
            owner=self,
            tree=self.folder_tree,
            get_groups=lambda: self.app.vod_groups,
            on_drop=self._move_selected_groups_from_library,
            default_hint=t("groups.library_drag_hint"),
            iid_to_index=lambda iid: int(iid[2:]) if iid.startswith("f_") and iid[2:].isdigit() else None,
        )
        enable_drag_multi_select(
            self.folder_tree,
            exclude_drag=lambda _event: bool(self._folder_drag_helper and self._folder_drag_helper._dragging),
        )

        folder_drag_hint = ttk.Label(
            folder_frame,
            text=t("groups.library_drag_hint"),
            wraplength=260,
            justify="left",
            font=("Microsoft JhengHei UI", 8),
        )
        folder_drag_hint._vtp_i18n_key = "groups.library_drag_hint"
        folder_drag_hint.pack(fill="x", padx=6, pady=(2, 5))



        # 右側上下分割：上方舊直播清單、下方對應的所有已切精華

        pane = ttk.PanedWindow(main_split, orient="vertical")

        main_split.add(folder_frame, weight=0)

        main_split.add(pane, weight=1)



        vod_frame = ttk.LabelFrame(pane, text="1. 本機舊直播清單（支援拖曳至左側資料夾分類｜多選右鍵指派或管理標籤｜雙擊載回主畫面）")

        vod_box = ttk.Frame(vod_frame)

        vod_box.pack(fill="both", expand=True, padx=6, pady=4)



        v_cols = ("group", "game_tags", "title", "video", "chat", "clips", "updated")

        self.vod_tree = ttk.Treeview(vod_box, columns=v_cols, show="headings", height=8, selectmode="extended")
        enable_drag_multi_select(
            self.vod_tree,
            exclude_drag=lambda ev: self._is_pointer_over_folder_tree(ev.x_root, ev.y_root),
        )

        self.vod_tree.heading("group", text="主播")

        self.vod_tree.heading("game_tags", text="遊戲／類型")

        self.vod_tree.heading("title", text="直播標題 / 資料夾")

        self.vod_tree.heading("video", text="原片／音訊")

        self.vod_tree.heading("chat", text="彈幕檔")

        self.vod_tree.heading("clips", text="已切精華")

        self.vod_tree.heading("updated", text="最後更新")

        self.vod_tree.column("group", width=118, anchor="center", stretch=False)

        self.vod_tree.column("game_tags", width=135, anchor="w", stretch=False)

        self.vod_tree.column("title", width=400, anchor="w")

        self.vod_tree.column("video", width=98, anchor="center", stretch=False)

        self.vod_tree.column("chat", width=60, anchor="center", stretch=False)

        self.vod_tree.column("clips", width=70, anchor="center", stretch=False)

        self.vod_tree.column("updated", width=118, anchor="center", stretch=False)



        v_scroll = ttk.Scrollbar(vod_box, orient="vertical", command=self.vod_tree.yview)

        self.vod_tree.configure(yscrollcommand=v_scroll.set)

        self.vod_tree.pack(side="left", fill="both", expand=True)

        v_scroll.pack(side="right", fill="y")

        self.vod_tree.bind("<<TreeviewSelect>>", self._on_vod_select)

        self.vod_tree.bind("<ButtonPress-1>", self._on_vod_drag_press)

        self.vod_tree.bind("<B1-Motion>", self._on_vod_drag_motion)

        self.vod_tree.bind("<ButtonRelease-1>", self._on_vod_drag_release)

        self.vod_tree.bind("<Double-1>", lambda _e: self._load_selected_to_main())

        self.vod_tree.bind("<Button-3>", self._on_vod_right_click)

        self.vod_tree.bind("<Delete>", lambda _e: (self._delete_from_vod_tree_key(), "break")[1])

        self.vod_tree.bind("<BackSpace>", lambda _e: (self._delete_from_vod_tree_key(), "break")[1])

        self.vod_tree.bind("<F2>", lambda _e: (self._edit_selected_vod_record(), "break")[1])

        self.vod_tree.bind("<Control-z>", lambda _e: (self._undo_vod_list_action(), "break")[1])

        self.vod_tree.bind("<Control-Z>", lambda _e: (self._undo_vod_list_action(), "break")[1])

        self.vod_tree.bind("<Control-a>", lambda _e: (self.vod_tree.selection_set(self.vod_tree.get_children()), "break")[1])

        self.vod_tree.bind("<Control-A>", lambda _e: (self.vod_tree.selection_set(self.vod_tree.get_children()), "break")[1])



        self.detail_nb = ttk.Notebook(pane)

        clip_frame = ttk.Frame(self.detail_nb)

        seg_frame = ttk.Frame(self.detail_nb)

        self.detail_nb.add(clip_frame, text=tr_text("  ✂️ 已切好的精華切片  "))

        self.detail_nb.add(seg_frame, text=tr_text("  📼 關聯錄影分段 / 區間 (0)  "))



        clip_box = ttk.Frame(clip_frame)

        clip_box.pack(fill="both", expand=True, padx=6, pady=4)



        c_cols = ("idx", "start", "end", "dur", "title", "summary")

        self.clip_tree = ttk.Treeview(
            clip_box,
            columns=c_cols,
            show="tree headings",
            height=9,
            selectmode="extended",
            style="MediaThumb.Treeview",
        )
        enable_drag_multi_select(self.clip_tree)

        self.clip_tree.heading("#0", text="縮圖", anchor="center")

        self.clip_tree.heading("idx", text="#")

        self.clip_tree.heading("start", text="起點")

        self.clip_tree.heading("end", text="終點")

        self.clip_tree.heading("dur", text="片長")

        self.clip_tree.heading("title", text="精華標題 / 檔名")

        self.clip_tree.heading("summary", text="前因 / 爆點摘要")

        self.clip_tree.column("#0", width=92, minwidth=88, anchor="center", stretch=False)

        self.clip_tree.column("idx", width=36, anchor="center", stretch=False)

        self.clip_tree.column("start", width=72, anchor="center", stretch=False)

        self.clip_tree.column("end", width=72, anchor="center", stretch=False)

        self.clip_tree.column("dur", width=56, anchor="center", stretch=False)

        self.clip_tree.column("title", width=240, minwidth=120, anchor="w")

        self.clip_tree.column("summary", width=298, minwidth=140, anchor="w")



        c_scroll = ttk.Scrollbar(clip_box, orient="vertical", command=self.clip_tree.yview)

        self.clip_tree.configure(yscrollcommand=c_scroll.set)

        self.clip_tree.pack(side="left", fill="both", expand=True)

        c_scroll.pack(side="right", fill="y")

        self.clip_tree.bind("<Double-1>", lambda _e: self._play_selected_clip())

        self.clip_tree.bind("<Button-3>", self._on_clip_right_click)

        self.clip_tree.bind("<Delete>", lambda _e: self._delete_selected_clips())

        self.clip_tree.bind("<BackSpace>", lambda _e: self._delete_selected_clips())

        self.clip_tree.bind("<Control-a>", lambda _e: (self.clip_tree.selection_set(self.clip_tree.get_children()), "break")[1])

        self.clip_tree.bind("<Control-A>", lambda _e: (self.clip_tree.selection_set(self.clip_tree.get_children()), "break")[1])



        # 關聯分段 / 區間管理頁（支援無 DVR 分段時間標示、單段載入與 FFmpeg 無損合併）

        seg_ctrl = ttk.Frame(seg_frame)

        seg_ctrl.pack(fill="x", padx=6, pady=(6, 4))

        self.btn_load_segment = ttk.Button(

            seg_ctrl,

            text="📥 載入此分段至主畫面",

            command=self._load_selected_segment_to_main,

            state="disabled",

        )

        self.btn_load_segment.pack(side="left", padx=(0, 6))

        self.btn_open_segment_dir = ttk.Button(

            seg_ctrl,

            text=t("vod_lib.btn_open_segment_folder"),

            command=self._open_selected_segment_folder,

            state="disabled",

        )
        self.btn_open_segment_dir._vtp_i18n_key = "vod_lib.btn_open_segment_folder"

        self.btn_open_segment_dir.pack(side="left", padx=(0, 6))

        self.btn_merge_segments = ttk.Button(

            seg_ctrl,

            text="🔗 無損合併全部段落",

            command=self._merge_all_segments_lossless,

            state="disabled",

        )

        self.btn_merge_segments.pack(side="left", padx=(0, 8))

        self.seg_info_var = tk.StringVar(value=t("vod_lib.seg_hint"))

        ttk.Label(seg_ctrl, textvariable=self.seg_info_var, style="Muted.TLabel").pack(side="left")
        self.seg_merge_prog = ttk.Progressbar(seg_ctrl, mode="indeterminate", length=110)



        seg_box = ttk.Frame(seg_frame)

        seg_box.pack(fill="both", expand=True, padx=6, pady=(0, 4))

        s_cols = ("idx", "desc", "filename", "status")

        self.seg_tree = ttk.Treeview(
            seg_box,
            columns=s_cols,
            show="tree headings",
            height=7,
            selectmode="extended",
            style="MediaThumb.Treeview",
        )
        enable_drag_multi_select(self.seg_tree)

        self.seg_tree.heading("#0", text="縮圖", anchor="center")

        self.seg_tree.heading("idx", text="#")

        self.seg_tree.heading("desc", text="錄製時間／區間與片長")

        self.seg_tree.heading("filename", text="檔案名稱")

        self.seg_tree.heading("status", text="狀態")

        self.seg_tree.column("#0", width=92, minwidth=88, anchor="center", stretch=False)

        self.seg_tree.column("idx", width=36, anchor="center", stretch=False)

        self.seg_tree.column("desc", width=280, minwidth=140, anchor="w")

        self.seg_tree.column("filename", width=318, minwidth=140, anchor="w")

        self.seg_tree.column("status", width=86, anchor="center", stretch=False)

        s_scroll = ttk.Scrollbar(seg_box, orient="vertical", command=self.seg_tree.yview)

        self.seg_tree.configure(yscrollcommand=s_scroll.set)

        self.seg_tree.pack(side="left", fill="both", expand=True)

        s_scroll.pack(side="right", fill="y")

        self.seg_tree.bind("<Double-1>", lambda _e: self._load_selected_segment_to_main())

        self.seg_tree.bind("<Button-3>", self._on_segment_right_click)

        self.seg_tree.bind("<Control-a>", lambda _e: (self.seg_tree.selection_set(self.seg_tree.get_children()), "break")[1])

        self.seg_tree.bind("<Control-A>", lambda _e: (self.seg_tree.selection_set(self.seg_tree.get_children()), "break")[1])

        self._current_segments: List[dict[str, Any]] = []

        self._merging_segments: bool = False



        pane.add(vod_frame, weight=1)

        pane.add(self.detail_nb, weight=1)



        btn_bar = ttk.Frame(self)

        btn_bar.pack(fill="x", padx=10, pady=(4, 10))

        self.btn_play_clip = ttk.Button(btn_bar, text="▶ 播放選中切片", command=self._play_selected_clip)

        self.btn_play_clip.pack(side="left", padx=(0, 6))

        self.btn_del_clip = ttk.Button(btn_bar, text="🗑 刪除選中切片", command=self._delete_selected_clips)

        self.btn_del_clip.pack(side="left", padx=(0, 6))

        self.btn_play_vod = ttk.Button(btn_bar, text="▶ 播放原始直播", command=self._play_selected_vod)

        self.btn_play_vod.pack(side="left", padx=(0, 6))

        self.btn_open_clip_dir = ttk.Button(btn_bar, text=t("vod_lib.btn_open_clip_folder"), command=self._open_clip_folder)
        self.btn_open_clip_dir._vtp_i18n_key = "vod_lib.btn_open_clip_folder"

        self.btn_open_clip_dir.pack(side="left", padx=(0, 6))

        self.btn_open_vod_dir = ttk.Button(btn_bar, text=t("vod_lib.btn_open_source_folder"), command=self._open_vod_folder)
        self.btn_open_vod_dir._vtp_i18n_key = "vod_lib.btn_open_source_folder"

        self.btn_open_vod_dir.pack(side="left", padx=(0, 6))

        ttk.Button(btn_bar, text="關閉", command=self._on_close).pack(side="right", padx=(6, 0))

        self.btn_load_main = ttk.Button(btn_bar, text="★ 載入此直播與所有切片至主畫面", command=self._load_selected_to_main)

        self.btn_load_main.pack(side="right")



    def _get_group_color_map(self) -> dict[str, str]:

        return {

            format_vod_group_key(g): resolve_vod_group_color(format_vod_group_key(g), self.app.vod_groups)

            for g in self.app.vod_groups

            if g.get("name")

        }



    def _refresh_group_controls(self) -> None:

        names: List[str] = []

        # 依多層資料夾樹狀遞迴展開篩選清單

        by_key = {format_vod_group_key(g): g for g in self.app.vod_groups if g.get("name")}

        children_by_p: dict[str, List[str]] = {}

        roots: List[str] = []

        for g in self.app.vod_groups:

            if not g.get("name"):

                continue

            k = format_vod_group_key(g)

            p = str(g.get("parent", "")).strip()

            if not p or p not in by_key:

                roots.append(k)

            else:

                children_by_p.setdefault(p, []).append(k)



        visited: set[str] = set()

        def _walk(key: str, depth: int) -> None:

            if key in visited:

                return

            visited.add(key)

            loc_key = localize_builtin_path("vod_group", key)
            disp = f"{'  ' * depth}└ {loc_key}" if depth > 0 else loc_key

            if disp not in names:

                names.append(disp)

            for ck in children_by_p.get(key, []):

                _walk(ck, depth + 1)



        for rk in roots:

            _walk(rk, 0)

        for n in self.app.list_all_known_streamers():

            if n and n not in names:

                names.append(n)

        prev_g_raw = re.sub(r"^\s*└\s*", "", self.group_filter_var.get()).strip()
        prev_g_canon = canonicalize_builtin_path("vod_group", to_canonical_zh(prev_g_raw))
        prev_t_canon = canonicalize_builtin_name("tag", to_canonical_zh(self.tag_filter_var.get()))

        all_streamers_lbl = tr_text("全部主播")
        unassigned_lbl = t("lib.uncategorized")
        disp_names = [localize_builtin_path("vod_group", n) if "└ " not in n else n for n in names]
        choices = [all_streamers_lbl, unassigned_lbl] + disp_names
        if self._folder_filter_active and len(self._selected_folder_filter_keys) > 1:
            choices.append(t("groups.multi_filter_label"))

        self.group_filter_cb._vtp_i18n_skip = True
        self.group_filter_cb.configure(values=choices)

        if self._folder_filter_active and len(self._selected_folder_filter_keys) > 1:
            self.group_filter_var.set(t("groups.multi_filter_label"))
        elif prev_g_canon == "未分類":
            self.group_filter_var.set(unassigned_lbl)
        else:
            matched_prev = next(
                (v for v in disp_names if canonicalize_builtin_path("vod_group", re.sub(r"^\s*└\s*", "", str(v)).strip()) == prev_g_canon),
                "",
            )
            if matched_prev:
                self.group_filter_var.set(matched_prev)
            elif self.group_filter_var.get() not in choices:
                self.group_filter_var.set(all_streamers_lbl)

        all_tags_lbl = tr_text("全部類型")
        raw_tags = self.app.list_all_game_tags()
        tag_choices = [all_tags_lbl] + [localize_builtin_name("tag", tg) for tg in raw_tags]

        self.tag_filter_cb._vtp_i18n_skip = True
        self.tag_filter_cb.configure(values=tag_choices)

        if prev_t_canon in raw_tags:
            self.tag_filter_var.set(localize_builtin_name("tag", prev_t_canon))
        elif self.tag_filter_var.get() not in tag_choices:
            self.tag_filter_var.set(all_tags_lbl)

        self._refresh_folder_tree()

    def refresh_i18n(self) -> None:
        """語系切換時即時刷新資料夾樹、篩選選單、表格儲存格與分段標籤。"""
        try:
            self.seg_info_var.set(t("vod_lib.seg_hint"))
            self._refresh_group_filter_choices()
            self._apply_filter()
            if hasattr(self, "_current_entry"):
                self._render_segment_tree_for_entry(self._current_entry)
        except Exception:
            pass



    def _refresh_folder_tree(self) -> None:

        """重建左側多層資料夾樹，並統計每個資料夾（含子資料夾）底下的直播數"""

        if not hasattr(self, "folder_tree"):

            return

        open_state: dict[str, bool] = {}

        def _collect_open(node: str) -> None:

            for ch in self.folder_tree.get_children(node):

                k = self._folder_iid_to_key.get(ch, "")

                if k:

                    open_state[k] = bool(self.folder_tree.item(ch, "open"))

                _collect_open(ch)

        _collect_open("")



        self._syncing_folder_tree = True

        try:

            for item in self.folder_tree.get_children():

                self.folder_tree.delete(item)

            self._folder_iid_to_key.clear()



            # 統計每個資料夾的直播數（含所有子孫）

            valid_keys = {format_vod_group_key(g) for g in self.app.vod_groups if g.get("name")}

            total_cnt = len(self._all_entries)

            unassigned_cnt = 0

            assigned_keys: List[str] = []

            for e in self._all_entries:

                grp = self.app.vod_group_map.get(e.folder_name, "")

                if grp and grp in valid_keys:

                    assigned_keys.append(grp)

                else:

                    unassigned_cnt += 1



            self.folder_tree.insert("", "end", iid="__all__", text=t("vod_lib.node_all_count", count=total_cnt))

            self._folder_iid_to_key["__all__"] = "__all__"

            self.folder_tree.insert("", "end", iid="__unassigned__", text=t("vod_lib.node_unassigned_count", count=unassigned_cnt))

            self._folder_iid_to_key["__unassigned__"] = "__unassigned__"



            key_to_iid: dict[str, str] = {}

            remaining = list(enumerate(self.app.vod_groups))

            max_rounds = len(remaining) + 2



            def _insert_folder(idx: int, g: dict[str, Any], parent_iid: str) -> None:

                gname = str(g.get("name", "")).strip()

                gkey = format_vod_group_key(g)

                cnt = sum(1 for ak in assigned_keys if vod_group_matches_filter(ak, gkey))

                bg = resolve_vod_group_color(gkey, self.app.vod_groups)

                iid = f"f_{idx}"

                tags: tuple[str, ...] = ()

                if bg:

                    tag = f"fcol_{idx}"

                    self.folder_tree.tag_configure(tag, background=bg, foreground=_pick_contrast_fg(bg))

                    tags = (tag,)

                cnt_txt = f" ({cnt})" if cnt > 0 else ""

                disp_gname = localize_builtin_name("vod_group", gname)

                self.folder_tree.insert(

                    parent_iid,

                    "end",

                    iid=iid,

                    text=f"📁 {disp_gname}{cnt_txt}",

                    tags=tags,

                    open=open_state.get(gkey, True),

                )

                key_to_iid[gkey] = iid

                self._folder_iid_to_key[iid] = gkey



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

                    _insert_folder(idx, g, key_to_iid.get(parent, ""))

                    progressed = True

                if not progressed:

                    for idx, g in next_rem:

                        if str(g.get("name", "")).strip():

                            _insert_folder(idx, g, "")

                    break

                remaining = next_rem



            # 同步目前選取狀態

            if self._folder_filter_active:
                selected_iids = [iid for iid, key in self._folder_iid_to_key.items() if key in self._selected_folder_filter_keys]
                if selected_iids:
                    self.folder_tree.selection_set(selected_iids)
                    self.folder_tree.see(selected_iids[0])
            else:
                cur_f = re.sub(r"^\s*└\s*", "", self.group_filter_var.get()).strip()
                if cur_f in ("全部主播", "全部群組", ""):
                    self.folder_tree.selection_set("__all__")
                elif cur_f == "未分類":
                    self.folder_tree.selection_set("__unassigned__")
                elif cur_f in key_to_iid:
                    self.folder_tree.selection_set(key_to_iid[cur_f])
                    self.folder_tree.see(key_to_iid[cur_f])

        finally:

            self._syncing_folder_tree = False



    def _on_folder_tree_select(self, _event: object = None) -> None:

        if self._syncing_folder_tree:

            return

        sel = self.folder_tree.selection()

        if not sel:

            return

        keys = [self._folder_iid_to_key.get(iid, "") for iid in sel]
        self._selected_folder_filter_keys = [key for key in keys if key]
        self._folder_filter_active = True
        if "__all__" in self._selected_folder_filter_keys:
            self.group_filter_var.set(tr_text("全部主播"))
        elif len(self._selected_folder_filter_keys) > 1:
            self.group_filter_var.set(t("groups.multi_filter_label"))
            values = list(self.group_filter_cb.cget("values") or ())
            if t("groups.multi_filter_label") not in values:
                values.append(t("groups.multi_filter_label"))
                self.group_filter_cb.configure(values=values)
        elif self._selected_folder_filter_keys == ["__unassigned__"]:
            self.group_filter_var.set(t("lib.uncategorized"))
        elif self._selected_folder_filter_keys:
            key = self._selected_folder_filter_keys[0]
            vals = list(self.group_filter_cb.cget("values") or [])
            matched_disp = next(
                (v for v in vals if canonicalize_builtin_path("vod_group", re.sub(r"^\s*└\s*", "", str(v)).strip()) == key),
                localize_builtin_path("vod_group", key),
            )
            self.group_filter_var.set(matched_disp)
        self._apply_filter()


    def _on_group_filter_combo_select(self, _event: Optional[tk.Event] = None) -> None:
        if self._folder_filter_active and len(self._selected_folder_filter_keys) > 1:
            if self.group_filter_var.get() == t("groups.multi_filter_label"):
                return
        self._folder_filter_active = False
        self._selected_folder_filter_keys = []
        self._apply_filter()


    def _all_folder_tree_iids(self) -> List[str]:
        result: List[str] = []
        def collect(parent: str) -> None:
            for iid in self.folder_tree.get_children(parent):
                result.append(iid)
                collect(iid)
        collect("")
        return result


    def _refresh_open_group_manager(self) -> None:
        manager = getattr(self.app, "_vod_group_manager_window", None)
        if manager is not None:
            try:
                if manager.winfo_exists():
                    manager._refresh_list()
            except (AttributeError, tk.TclError):
                pass


    def _move_selected_groups_from_library(
        self,
        src_indices: List[int],
        tgt_idx: Optional[int],
        action: str,
    ) -> None:
        groups = self.app.vod_groups
        roots = sorted(set(i for i in src_indices if 0 <= i < len(groups)))
        roots = [
            i for i in roots
            if not any(
                i != j and groups[j].get("name") and
                (format_vod_group_key(groups[i]) == format_vod_group_key(groups[j]) or
                 format_vod_group_key(groups[i]).startswith(format_vod_group_key(groups[j]) + VOD_GROUP_SEP))
                for j in roots
            )
        ]
        if action == "into" and tgt_idx is not None:
            dest_parent = format_vod_group_key(groups[tgt_idx])
        elif action in ("before", "after") and tgt_idx is not None:
            dest_parent = str(groups[tgt_idx].get("parent", "")).strip()
        else:
            dest_parent = ""
        old_new = {
            format_vod_group_key(groups[i]): (
                f"{dest_parent}{VOD_GROUP_SEP}{str(groups[i].get('name', '')).strip()}" if dest_parent
                else str(groups[i].get("name", "")).strip()
            )
            for i in roots
        }
        ok, _new_pos, err = move_group_subtrees(
            groups,
            src_indices,
            tgt_idx,
            action,
            group_map=self.app.vod_group_map,
        )
        if not ok:
            if err:
                messagebox.showwarning(tr_log("提示"), tr_log(err), parent=self)
            return
        if self._folder_filter_active:
            remapped = []
            for key in self._selected_folder_filter_keys:
                new_key = key
                for old_root, new_root in old_new.items():
                    if key == old_root:
                        new_key = new_root
                        break
                    if key.startswith(old_root + VOD_GROUP_SEP):
                        new_key = new_root + key[len(old_root):]
                        break
                remapped.append(new_key)
            self._selected_folder_filter_keys = remapped
        self.app._save_config()
        self.app._update_auto_group_badge(
            self.app.vod_group_map.get(self.app._current_vod_folder, "") if self.app._current_vod_folder else ""
        )
        self._refresh_group_controls()
        self._refresh_open_group_manager()
        self._apply_filter()



    def _quick_add_folder_from_lib(self, parent_key: str) -> None:

        """從直播庫左側資料夾樹右鍵快速新增子資料夾或頂層資料夾"""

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

        ent_name = ttk.Entry(box, textvariable=name_v, width=34)

        ent_name.pack(fill="x", pady=(2, 6))

        ttk.Label(box, text="自動匹配關鍵字（選填，逗號分隔）：").pack(anchor="w")

        ent_kw = ttk.Entry(box, textvariable=kw_v, width=34)

        ent_kw.pack(fill="x", pady=(2, 0))



        def _submit(_e: object = None) -> None:

            nm = name_v.get().strip()

            if not nm:

                messagebox.showwarning(tr_log("提示"), tr_log("請輸入資料夾名稱。"), parent=dlg)

                return

            if VOD_GROUP_SEP.strip() in nm:

                messagebox.showwarning(tr_log("提示"), tr_log("名稱請勿包含「/」符號。"), parent=dlg)

                return

            new_entry: dict[str, Any] = {"name": nm, "parent": parent_key, "color": "", "keywords": kw_v.get().strip()}

            new_key = format_vod_group_key(new_entry)

            if any(format_vod_group_key(g) == new_key for g in self.app.vod_groups):

                messagebox.showwarning(tr_log("提示"), tr_log(f"已存在同名資料夾「{new_key}」。"), parent=dlg)

                return

            from models import find_similar_tag

            from ui_tags_groups import _confirm_similar_tag_dialog

            existing_names = [str(g.get("name", "")).strip() for g in self.app.vod_groups if g.get("name")]

            sim = find_similar_tag(nm, existing_names, threshold=0.8)

            if sim is not None:

                ex_name, score = sim

                choice = _confirm_similar_tag_dialog(dlg, self.app, "分類資料夾", nm, ex_name, score)

                if choice in ("cancel", "use_existing"):

                    if choice == "use_existing":

                        dlg.destroy()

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

            self.app._save_config()

            dlg.destroy()

            self._refresh_group_controls()

            self._apply_filter()



        ttk.Button(btn_f, text="＋ 新增", command=_submit).pack(side="left")

        ttk.Button(btn_f, text="取消", command=dlg.destroy).pack(side="right")

        ent_name.bind("<Return>", _submit)

        ent_kw.bind("<Return>", _submit)

        dlg.bind("<Escape>", lambda _e: dlg.destroy())

        if hasattr(self.app, "_fit_dialog_to_content"):

            self.app._fit_dialog_to_content(dlg, min_w=400, max_w=560, min_h=190, max_h=300)

        ent_name.focus_set()



    def _quick_rename_selected_folder_from_lib(self) -> None:

        sel = self.folder_tree.selection()

        if not sel:

            return

        row = sel[0]

        if row.startswith("f_") and row[2:].isdigit():

            self._quick_rename_folder_from_lib(int(row[2:]))



    def _quick_rename_folder_from_lib(self, idx: int) -> None:

        """從直播庫左側資料夾樹右鍵或 F2 快速重新命名資料夾"""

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

            remap_group_subtree_paths(self.app.vod_groups, old_key, new_key, group_map=self.app.vod_group_map)

            self.app.rename_vod_label_everywhere(old_name, new_name)

            self.app._save_config()

            dlg.destroy()

            self._refresh_group_controls()

            self._apply_filter()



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



    def _quick_color_folder_from_lib(self, idx: int, hex_c: Optional[str]) -> None:

        if not (0 <= idx < len(self.app.vod_groups)):

            return

        if hex_c is None:

            init_c = str(self.app.vod_groups[idx].get("color", "")).strip() or "#dbeafe"

            chosen = colorchooser.askcolor(color=init_c, title="變更資料夾顏色", parent=self)

            if not (chosen and chosen[1]):

                return

            hex_c = str(chosen[1])

        self.app.vod_groups[idx]["color"] = (hex_c or "").strip()

        self.app._save_config()

        self._refresh_folder_tree()

        self._apply_filter()



    def _quick_delete_selected_folder_from_lib(self) -> None:

        sel = self.folder_tree.selection()

        if not sel:

            return

        indices = group_tree_indices_from_selection(
            sel,
            lambda iid: int(iid[2:]) if iid.startswith("f_") and iid[2:].isdigit() else None,
            len(self.app.vod_groups),
        )
        if not indices:
            messagebox.showinfo(tr_log("提示"), t("groups.builtin_locked"), parent=self)
            return
        self._quick_delete_folder_indices_from_lib(indices)



    def _quick_delete_folder_from_lib(self, idx: int) -> None:

        """從直播庫左側分類資料夾樹右鍵或 Delete 鍵刪除分類資料夾（不刪影片檔，子資料夾往上一層保留）"""

        if 0 <= idx < len(self.app.vod_groups):
            self._quick_delete_folder_indices_from_lib([idx])


    def _quick_delete_folder_indices_from_lib(self, indices: List[int]) -> None:
        indices = sorted(set(i for i in indices if 0 <= i < len(self.app.vod_groups)))
        if not indices:
            return
        names = [format_vod_group_key(self.app.vod_groups[i]) for i in indices]
        preview = "\n".join(f"• {name}" for name in names[:10])
        if len(names) > 10:
            preview += f"\n…以及其他 {len(names) - 10} 個資料夾"
        message = t("groups.confirm_delete_message", count=len(names), folders=preview)
        if not self._ask_fitted_confirmation(
            t("groups.confirm_delete"), message, confirm_key="groups.confirm_delete"
        ):
            return
        delete_group_indices(self.app.vod_groups, indices, self.app.vod_group_map)
        self._folder_filter_active = False
        self._selected_folder_filter_keys = []
        self.group_filter_var.set("全部主播")
        self.app._save_config()
        self.app._update_auto_group_badge(
            self.app.vod_group_map.get(self.app._current_vod_folder, "") if self.app._current_vod_folder else ""
        )
        self._refresh_group_controls()
        self._refresh_open_group_manager()
        self._apply_filter()



    def _on_folder_tree_right_click(self, event: tk.Event) -> None:

        row = self.folder_tree.identify_row(event.y)

        menu = tk.Menu(self, tearoff=0)

        if not row or row in ("__all__", "__unassigned__"):

            menu.add_command(label=tr_text("＋ 新增頂層資料夾..."), command=lambda: self._quick_add_folder_from_lib(""))

            menu.add_separator()

            menu.add_command(label=tr_text("🎨 開啟分類資料夾管理視窗..."), command=self._open_group_manager)

            try:

                menu.tk_popup(event.x_root, event.y_root)

            finally:

                menu.grab_release()

            return

        if row not in self.folder_tree.selection():
            self.folder_tree.selection_set(row)

        gkey = self._folder_iid_to_key.get(row, "")

        idx = int(row[2:]) if row.startswith("f_") and row[2:].isdigit() else -1

        gname = split_vod_group_key(gkey)[1] if gkey else ""

        menu.add_command(

            label=tr_text(f"＋ 在「{gname}」底下新增子資料夾..."),

            command=lambda pk=gkey: self._quick_add_folder_from_lib(pk),

        )

        if 0 <= idx < len(self.app.vod_groups):

            menu.add_command(

                label=tr_text(f"✏️ 重新命名「{gname}」..."),

                command=lambda i=idx: self._quick_rename_folder_from_lib(i),

            )

            menu.add_separator()

            menu.add_command(label=tr_text(f"🎨 變更「{gname}」顏色..."), command=lambda i=idx: self._quick_color_folder_from_lib(i, None))

            menu.add_command(label=tr_text("✕ 恢復透明顯色（跟隨背景）"), command=lambda i=idx: self._quick_color_folder_from_lib(i, ""))

            menu.add_separator()

            menu.add_command(
                label=t("groups.delete_selected_label", count=len(self.folder_tree.selection())),
                command=self._quick_delete_selected_folder_from_lib,
            )

        menu.add_separator()

        menu.add_command(label=tr_text("🎨 開啟分類資料夾管理視窗..."), command=self._open_group_manager)

        try:

            menu.tk_popup(event.x_root, event.y_root)

        finally:

            menu.grab_release()



    # ---------- 拖曳右側直播檔放入左側資料夾（支援單選與多選＋半透明預覽）----------

    def _show_vod_drag_ghost(self, text: str, x_root: int, y_root: int) -> None:

        if self._vod_ghost_win is None or not self._vod_ghost_win.winfo_exists():

            win = tk.Toplevel(self)

            win.overrideredirect(True)

            try:

                win.attributes("-alpha", 0.76)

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

            self._vod_ghost_win = win

            self._vod_ghost_lbl = lbl

        elif self._vod_ghost_lbl is not None:

            self._vod_ghost_lbl.configure(text=text)

        try:

            self._vod_ghost_win.geometry(f"+{x_root + 16}+{y_root + 14}")

        except Exception:

            pass



    def _hide_vod_drag_ghost(self) -> None:

        if self._vod_ghost_win is not None:

            try:

                if self._vod_ghost_win.winfo_exists():

                    self._vod_ghost_win.destroy()

            except Exception:

                pass

            self._vod_ghost_win = None

            self._vod_ghost_lbl = None



    def _set_folder_drop_hover(self, target_iid: Optional[str]) -> None:

        if self._vod_drag_target_iid == target_iid:

            return

        if self._vod_drag_target_iid and self.folder_tree.exists(self._vod_drag_target_iid):

            old_tags = [t for t in self.folder_tree.item(self._vod_drag_target_iid, "tags") if t != "drop_hover"]

            self.folder_tree.item(self._vod_drag_target_iid, tags=tuple(old_tags))

        self._vod_drag_target_iid = target_iid

        if target_iid and self.folder_tree.exists(target_iid):

            cur_tags = list(self.folder_tree.item(target_iid, "tags"))

            if "drop_hover" not in cur_tags:

                cur_tags.append("drop_hover")

            self.folder_tree.item(target_iid, tags=tuple(cur_tags))

            # 若懸停在收合的母資料夾上，自動展開方便直接拖進子資料夾

            try:

                if self.folder_tree.get_children(target_iid):

                    self.folder_tree.item(target_iid, open=True)

            except Exception:

                pass



    def _on_vod_drag_press(self, event: tk.Event) -> None:

        row = self.vod_tree.identify_row(event.y)

        if not row or not row.isdigit():

            self._vod_drag_indices = []

            return

        cur_sel = [int(i) for i in self.vod_tree.selection() if i.isdigit()]

        r_idx = int(row)

        # 若按在已多選的列上，保留全部選取一起拖曳；否則拖曳當前這筆

        self._vod_drag_indices = cur_sel if (r_idx in cur_sel and len(cur_sel) > 1) else [r_idx]

        self._vod_drag_start_xy = (event.x_root, event.y_root)

        self._vod_dragging = False



    def _is_pointer_over_folder_tree(self, x_root: int, y_root: int) -> bool:
        x = x_root - self.folder_tree.winfo_rootx()
        y = y_root - self.folder_tree.winfo_rooty()
        return 0 <= x < self.folder_tree.winfo_width() and 0 <= y < self.folder_tree.winfo_height()


    def _on_vod_drag_motion(self, event: tk.Event) -> None:
        if not self._vod_drag_indices:
            return

        if not self._is_pointer_over_folder_tree(event.x_root, event.y_root):
            self._set_folder_drop_hover(None)
            self._hide_vod_drag_ghost()
            self.configure(cursor="")
            self._vod_dragging = False
            return

        fx = event.x_root - self.folder_tree.winfo_rootx()
        fy = event.y_root - self.folder_tree.winfo_rooty()
        tgt_iid = self.folder_tree.identify_row(fy)
        if not tgt_iid or tgt_iid == "__all__":
            self._set_folder_drop_hover(None)
            self._hide_vod_drag_ghost()
            self.configure(cursor="")
            self._vod_dragging = False
            return

        dx = abs(event.x_root - self._vod_drag_start_xy[0])
        dy = abs(event.y_root - self._vod_drag_start_xy[1])
        if not self._vod_dragging and (dx + dy) < 8:
            return

        valid_indices = [i for i in self._vod_drag_indices if 0 <= i < len(self._filtered_entries)]
        if not valid_indices:
            self._set_folder_drop_hover(None)
            self._hide_vod_drag_ghost()
            self.configure(cursor="")
            self._vod_dragging = False
            self._vod_drag_indices = []
            return
        self._vod_drag_indices = valid_indices
        self._vod_dragging = True
        self.configure(cursor="hand2")
        cnt = len(valid_indices)
        lead = f"🎬 {cnt} 場直播" if cnt > 1 else f"🎬 {self._filtered_entries[valid_indices[0]].title[:18]}"
        self._set_folder_drop_hover(tgt_iid)
        tgt_key = self._folder_iid_to_key.get(tgt_iid, "")
        if tgt_key == "__unassigned__":
            self._show_vod_drag_ghost(f"{lead}  →  移出至「未分類」", event.x_root, event.y_root)
        else:
            self._show_vod_drag_ghost(f"{lead}  ↳  放入「{tgt_key}」", event.x_root, event.y_root)



    def _on_vod_drag_release(self, _event: tk.Event) -> None:

        self.configure(cursor="")

        self._hide_vod_drag_ghost()

        was_dragging = self._vod_dragging

        indices = list(self._vod_drag_indices)

        tgt_iid = self._vod_drag_target_iid

        self._set_folder_drop_hover(None)

        self._vod_dragging = False

        self._vod_drag_indices = []

        if not was_dragging or not indices or not tgt_iid or tgt_iid == "__all__":

            return

        tgt_key = self._folder_iid_to_key.get(tgt_iid, "")

        if not tgt_key:

            return

        target_group = "" if tgt_key == "__unassigned__" else tgt_key

        moved_cnt = 0

        for idx in indices:

            if 0 <= idx < len(self._filtered_entries):

                fname = self._filtered_entries[idx].folder_name

                if target_group:

                    self.app.vod_group_map[fname] = target_group

                else:

                    self.app.vod_group_map.pop(fname, None)

                moved_cnt += 1

        if moved_cnt > 0:

            self.app._save_config()

            cur_grp = self.app.vod_group_map.get(self.app._current_vod_folder, "") if self.app._current_vod_folder else ""

            self.app._update_auto_group_badge(cur_grp)

            self._refresh_folder_tree()

            self._apply_filter()

            dest_lbl = f"「{target_group}」" if target_group else "「未分類」"

            self.app.log(tr_log(f"[本機直播庫] 已將 {moved_cnt} 場直播拖曳歸類至 {dest_lbl}。"))



    def _edit_selected_vod_tags(self) -> None:

        entries = self._get_selected_vod_entries()

        if not entries:

            messagebox.showinfo(tr_log("提示"), tr_log("請先在上方清單點選一場直播。"), parent=self)

            return

        e = entries[0]



        def _after(_s: List[str], _t: List[str]) -> None:

            self._refresh_group_controls()

            self._apply_filter()



        self.app.open_vod_tags_dialog(

            folder_name=e.folder_name,

            title=e.title,

            uploader=e.uploader,

            parent=self,

            on_saved=_after,

        )



    def _open_group_manager(self) -> None:

        VodGroupManagerDialog(self, self.app)



    def _assign_group_to_selected(self, group_name: str) -> None:

        sel = self.vod_tree.selection()

        if not sel:

            return

        self._push_vod_list_undo()

        for iid in sel:

            idx = int(iid)

            if 0 <= idx < len(self._filtered_entries):

                fname = self._filtered_entries[idx].folder_name

                if group_name:

                    self.app.vod_group_map[fname] = group_name

                else:

                    self.app.vod_group_map.pop(fname, None)

        self.app._save_config()

        cur_grp = self.app.vod_group_map.get(self.app._current_vod_folder, "") if self.app._current_vod_folder else ""

        self.app._update_auto_group_badge(cur_grp)

        self._refresh_folder_tree()

        self._apply_filter()



    def _get_selected_vod_entries(self) -> List[LocalVodEntry]:

        sel = self.vod_tree.selection()

        out: List[LocalVodEntry] = []

        for iid in sel:

            if iid.isdigit():

                idx = int(iid)

                if 0 <= idx < len(self._filtered_entries):

                    out.append(self._filtered_entries[idx])

        return out



    def _display_vod_title(self, entry: LocalVodEntry) -> str:

        title = entry.title

        if entry.is_external and (not entry.video_path or not entry.video_path.is_file()):

            title += "（檔案遺失）"

        if entry.note.strip():

            title += f"｜備註：{entry.note.strip()}"

        return title



    def _delete_from_vod_tree_key(self) -> None:

        entries = self._get_selected_vod_entries()

        if entries and all(entry.is_external for entry in entries):

            self._delete_external_vods_and_clips()

        else:

            self._delete_selected_vods("all")



    def _push_vod_list_undo(self) -> None:

        self._vod_undo_stack.append((

            copy.deepcopy(self.app.external_vod_records),

            dict(self.app.vod_group_map),

            copy.deepcopy(self.app.vod_library_overrides),

        ))

        if len(self._vod_undo_stack) > 30:

            self._vod_undo_stack = self._vod_undo_stack[-30:]



    def _build_fitted_confirmation_dialog(
        self,
        title: str,
        message: str,
        confirm_key: str = "common.ok",
        *,
        header_text: str = "",
        detail_text: str = "",
        danger: bool = False,
        on_finish: Optional[Callable[[bool], None]] = None,
    ) -> tk.Toplevel:
        """建立固定底列優先（Fixed Footer First）且長內容自動轉為可捲動唯讀 Text 的確認彈窗。"""
        dlg = tk.Toplevel(self)
        dlg.title(title)
        dlg.transient(self)
        dlg.grab_set()

        box = ttk.Frame(dlg, padding=12)
        box.pack(fill="both", expand=True)

        # 1. 優先固定底部按鈕列，確保任何內容長度都不會把按鈕擠出視窗
        buttons = ttk.Frame(box)
        buttons.pack(side="bottom", fill="x", pady=(10, 0))

        def _finish(value: bool) -> None:
            if on_finish is not None:
                on_finish(value)
            if dlg.winfo_exists():
                dlg.destroy()

        confirm_btn_kw: dict[str, Any] = {"text": t(confirm_key), "command": lambda: _finish(True)}
        if danger:
            confirm_btn_kw["style"] = "Danger.TButton"
        confirm_button = ttk.Button(buttons, **confirm_btn_kw)
        confirm_button._vtp_i18n_key = confirm_key
        confirm_button.pack(side="right", padx=(6, 0))

        cancel_button = ttk.Button(buttons, text=t("common.cancel"), command=lambda: _finish(False))
        cancel_button._vtp_i18n_key = "common.cancel"
        cancel_button.pack(side="right")

        # 2. 中間內容區：若指定 detail_text 或訊息行數／長度較長，自動改用頂部摘要 + 捲動唯讀 Text
        eff_header = str(header_text or "").strip()
        eff_detail = str(detail_text or "").strip()
        raw_msg = str(message or "").strip()
        use_scrollable = bool(eff_detail) or (raw_msg.count("\n") >= 5) or (len(raw_msg) >= 260)

        scroll_text_widget: Optional[tk.Text] = None
        if use_scrollable:
            if not eff_detail:
                if "\n\n" in raw_msg:
                    first_part, rest_part = raw_msg.split("\n\n", 1)
                    eff_header = eff_header or first_part.strip()
                    eff_detail = rest_part.strip()
                else:
                    eff_detail = raw_msg
            if eff_header:
                ttk.Label(
                    box,
                    text=eff_header,
                    justify="left",
                    wraplength=760,
                    font=("Microsoft JhengHei UI", 9, "bold"),
                ).pack(side="top", anchor="w", fill="x", pady=(0, 8))
            scroll_outer, scroll_text_widget, _sb = create_scrollable_readonly_text(
                box,
                eff_detail,
                min_lines=5,
                max_lines=16,
                width=82,
            )
            scroll_outer.pack(side="top", fill="both", expand=True)
        else:
            ttk.Label(box, text=raw_msg, justify="left", wraplength=760).pack(
                side="top", anchor="w", fill="x", pady=(0, 4)
            )

        dlg._vtp_footer = buttons
        dlg._vtp_confirm_btn = confirm_button
        dlg._vtp_cancel_btn = cancel_button
        dlg._vtp_scroll_text = scroll_text_widget

        dlg.bind("<Escape>", lambda _event: _finish(False))
        dlg.protocol("WM_DELETE_WINDOW", lambda: _finish(False))

        self.app._fit_dialog_to_content(dlg, min_w=500, max_w=820, min_h=170, max_h=600)
        return dlg

    def _ask_fitted_confirmation(
        self,
        title: str,
        message: str,
        confirm_key: str = "common.ok",
        *,
        header_text: str = "",
        detail_text: str = "",
        danger: bool = False,
    ) -> bool:
        answer = [False]

        def _on_finish(value: bool) -> None:
            answer[0] = value

        dlg = self._build_fitted_confirmation_dialog(
            title,
            message,
            confirm_key=confirm_key,
            header_text=header_text,
            detail_text=detail_text,
            danger=danger,
            on_finish=_on_finish,
        )
        self.wait_window(dlg)
        return answer[0]

    def _show_delete_failed_dialog(self, failed_items: Sequence[str], ok_cnt: int = 0) -> None:
        """刪除遇檔案占用或權限錯誤時，以固定底列＋可捲動唯讀 Text 明確列出所有殘留路徑，絕不靜默吞錯。"""
        if not failed_items:
            return
        dlg = tk.Toplevel(self)
        dlg.title(t("vod_lib.delete_failed_title"))
        dlg.transient(self)
        dlg.grab_set()

        box = ttk.Frame(dlg, padding=12)
        box.pack(fill="both", expand=True)

        buttons = ttk.Frame(box)
        buttons.pack(side="bottom", fill="x", pady=(10, 0))
        ok_btn = ttk.Button(buttons, text=t("common.ok"), command=dlg.destroy)
        ok_btn._vtp_i18n_key = "common.ok"
        ok_btn.pack(side="right")

        header = t("vod_lib.delete_failed_header", ok=ok_cnt, failed=len(failed_items))
        ttk.Label(
            box,
            text=header,
            justify="left",
            wraplength=760,
            font=("Microsoft JhengHei UI", 9, "bold"),
        ).pack(side="top", anchor="w", fill="x", pady=(0, 8))

        scroll_outer, _txt, _sb = create_scrollable_readonly_text(
            box,
            "\n".join(failed_items),
            min_lines=5,
            max_lines=16,
            width=82,
        )
        scroll_outer.pack(side="top", fill="both", expand=True)

        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        dlg.protocol("WM_DELETE_WINDOW", dlg.destroy)
        self.app._fit_dialog_to_content(dlg, min_w=520, max_w=820, min_h=200, max_h=600)
        self.wait_window(dlg)



    def _undo_vod_list_action(self) -> None:

        if not self._vod_undo_stack:

            return

        records, groups, overrides = self._vod_undo_stack.pop()

        self.app.external_vod_records = records

        self.app.vod_group_map = groups

        self.app.vod_library_overrides = overrides

        self.app._save_config()

        self.refresh_library()



    def _import_external_vods(self) -> None:

        paths = filedialog.askopenfilenames(

            parent=self,

            title="匯入外部影片",

            filetypes=[

                ("影音檔案", "*.mp4 *.mkv *.mov *.flv *.ts *.webm *.m4v *.avi *.mpg *.mpeg *.m2ts"),

                ("所有檔案", "*.*"),

            ],

        )

        if not paths:

            return

        supported = {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".m4v", ".avi", ".mpg", ".mpeg", ".m2ts"}



        def _normalized(path: str) -> str:

            try:

                return os.path.normcase(str(Path(path).resolve())).casefold()

            except OSError:

                return os.path.normcase(os.path.abspath(path)).casefold()



        known_paths = {

            _normalized(str(record.get("video_path", "")))

            for record in self.app.external_vod_records.values()

            if isinstance(record, dict) and str(record.get("video_path", "")).strip()

        }

        known_paths.update(

            _normalized(str(entry.video_path))

            for entry in self._all_entries

            if entry.video_path is not None and entry.video_path.is_file()

        )

        added = 0

        duplicates = 0

        invalid = 0

        self._push_vod_list_undo()

        for raw_path in paths:

            video_path = Path(raw_path)

            if video_path.suffix.lower() not in supported or not video_path.is_file():

                invalid += 1

                continue

            normalized = _normalized(str(video_path))

            if normalized in known_paths:

                duplicates += 1

                continue

            safe_stem = re.sub(r"[^A-Za-z0-9_一-鿿-]+", "_", video_path.stem).strip("_.-")[:72] or "影片"

            digest = hashlib.sha256(normalized.encode("utf-8", errors="ignore")).hexdigest()[:10]

            key = f"ext_{digest}_{safe_stem}"

            suffix = 2

            while key in self.app.external_vod_records:

                key = f"ext_{digest}_{safe_stem}_{suffix}"

                suffix += 1

            try:

                stored_path = str(video_path.resolve())

            except OSError:

                stored_path = str(video_path.absolute())

            self.app.external_vod_records[key] = {

                "video_path": stored_path,

                "custom_title": video_path.stem,

                "custom_uploader": "",

                "explicit_ai_import": True,

                "note": "",

                "added_at": time.time(),

            }

            known_paths.add(normalized)

            added += 1

        if added:

            self.app._save_config()

            self.refresh_library()

        else:

            self._vod_undo_stack.pop()

        if duplicates or invalid:

            messagebox.showinfo(

                tr_log("外部影片匯入結果"),

                tr_log(f"已新增 {added} 筆，略過 {duplicates} 筆重複路徑，略過 {invalid} 筆無效或不支援的檔案。"),

                parent=self,

            )



    def _edit_selected_vod_metadata(self) -> None:
        entries = self._get_selected_vod_entries()
        if not entries:
            return
        dlg = tk.Toplevel(self)
        dlg.title(t("vod.edit_metadata"))
        dlg.transient(self)
        dlg.grab_set()
        box = ttk.Frame(dlg, padding=12)
        box.pack(fill="both", expand=True)
        single = entries[0] if len(entries) == 1 else None
        tags = self.app.get_vod_meta_tags(single.folder_name, single.title, single.uploader)[1] if single else []
        streamer = tk.StringVar(value=single.uploader if single else "")
        categories = tk.StringVar(value=", ".join(tags))
        ttk.Label(box, text=t("vod.streamer")).pack(anchor="w")
        ttk.Entry(box, textvariable=streamer, width=48).pack(fill="x", pady=(2, 8))
        ttk.Label(box, text=t("vod.categories")).pack(anchor="w")
        ttk.Entry(box, textvariable=categories, width=48).pack(fill="x", pady=(2, 8))
        if not single:
            ttk.Label(box, text=t("vod.batch_keep"), wraplength=400).pack(anchor="w")

        init_streamer = streamer.get().strip()
        init_categories = categories.get().strip()

        def _is_dirty() -> bool:
            return (
                streamer.get().strip() != init_streamer
                or categories.get().strip() != init_categories
            )

        def save() -> None:
            name = streamer.get().strip()
            raw_tags = categories.get().strip()
            clean_tags = list(dict.fromkeys(s.strip() for s in re.split(r"[,，、]", raw_tags) if s.strip()))
            self._push_vod_list_undo()
            for entry in entries:
                key = entry.folder_name
                record = self.app.external_vod_records.get(key)
                if record is None:
                    record = self.app.vod_library_overrides.setdefault(key, {})
                if name or single:
                    record["custom_uploader"] = name
                meta = self.app.vod_tags_map.setdefault(key, {})
                if name or single:
                    meta["streamers"] = [name] if name else []
                if raw_tags or single:
                    meta["tags"] = clean_tags
            self.app._save_config()
            dlg.destroy()
            self.refresh_library()

        def _request_close(_event: object = None) -> None:
            if _is_dirty():
                from ui_theme import ask_unsaved_changes_three_way

                ans = ask_unsaved_changes_three_way(dlg)
                if ans is None:
                    return
                if ans is True:
                    save()
                    return
            dlg.destroy()

        btn_bar = ttk.Frame(box)
        btn_bar.pack(side="bottom", fill="x", pady=(8, 0))
        save_btn = ttk.Button(
            btn_bar,
            text=t("vod.save"),
            command=save,
            style="Primary.TButton",
            state="disabled",
        )
        save_btn.pack(side="right", padx=(6, 0))
        ttk.Button(btn_bar, text="取消", command=_request_close).pack(side="right")

        def _sync_dirty(*_args: object) -> None:
            if save_btn.winfo_exists():
                save_btn.configure(state="normal" if _is_dirty() else "disabled")

        streamer.trace_add("write", _sync_dirty)
        categories.trace_add("write", _sync_dirty)
        dlg._vtp_save_btn = save_btn  # type: ignore[attr-defined]
        dlg._vtp_is_dirty = _is_dirty  # type: ignore[attr-defined]
        dlg._vtp_streamer_var = streamer  # type: ignore[attr-defined]
        dlg._vtp_categories_var = categories  # type: ignore[attr-defined]
        dlg.protocol("WM_DELETE_WINDOW", _request_close)
        dlg.bind("<Escape>", _request_close)
        self.app._fit_dialog_to_content(dlg, min_w=380, max_w=560, min_h=180, max_h=330)

    def _edit_selected_vod_record(self) -> None:

        entries = self._get_selected_vod_entries()

        if len(entries) != 1:

            messagebox.showinfo(tr_log("提示"), tr_log("請選取一場直播後再編輯標題與紀錄。"), parent=self)

            return

        entry = entries[0]

        external = self.app.external_vod_records.get(entry.folder_name)

        current_override = self.app.vod_library_overrides.get(entry.folder_name, {})

        dlg = tk.Toplevel(self)

        dlg.title(tr_text("編輯標題與紀錄"))

        dlg.transient(self)

        dlg.grab_set()

        box = ttk.Frame(dlg, padding=12)

        box.pack(fill="both", expand=True)

        buttons = ttk.Frame(box)

        buttons.pack(side="bottom", fill="x", pady=(8, 0))

        title_var = tk.StringVar(value=str((external or current_override).get("custom_title") or entry.title))

        uploader_var = tk.StringVar(value=str((external or current_override).get("custom_uploader") or entry.uploader))

        ttk.Label(box, text="顯示標題：").pack(anchor="w")

        ttk.Entry(box, textvariable=title_var, width=64).pack(fill="x", pady=(2, 8))

        ttk.Label(box, text="主播／頻道名稱：").pack(anchor="w")

        ttk.Entry(box, textvariable=uploader_var, width=64).pack(fill="x", pady=(2, 8))

        ttk.Label(box, text="備註：").pack(anchor="w")

        note_text = tk.Text(box, width=64, height=5, wrap="word")

        note_text.pack(fill="both", expand=True, pady=(2, 0))

        note_text.insert("1.0", str((external or current_override).get("note") or entry.note))

        init_title = title_var.get().strip()

        init_uploader = uploader_var.get().strip()

        init_note = note_text.get("1.0", "end-1c").strip()



        def _is_dirty() -> bool:

            return (

                title_var.get().strip() != init_title

                or uploader_var.get().strip() != init_uploader

                or note_text.get("1.0", "end-1c").strip() != init_note

            )



        def _save() -> None:

            custom_title = title_var.get().strip() or entry.title

            custom_uploader = uploader_var.get().strip()

            note = note_text.get("1.0", "end-1c").strip()

            self._push_vod_list_undo()

            if entry.is_external and isinstance(external, dict):

                external.update({"custom_title": custom_title, "custom_uploader": custom_uploader, "note": note})

            else:

                self.app.vod_library_overrides[entry.folder_name] = {

                    "custom_title": custom_title,

                    "custom_uploader": custom_uploader,

                    "note": note,

                }

            self.app._save_config()

            dlg.destroy()

            self.refresh_library()



        def _request_close(_event: object = None) -> None:

            if _is_dirty():

                from ui_theme import ask_unsaved_changes_three_way



                ans = ask_unsaved_changes_three_way(dlg)

                if ans is None:

                    return

                if ans is True:

                    _save()

                    return

            dlg.destroy()



        save_btn = ttk.Button(

            buttons,

            text="✓ 儲存",

            command=_save,

            style="Primary.TButton",

            state="disabled",

        )

        save_btn.pack(side="right", padx=(6, 0))

        ttk.Button(buttons, text="取消", command=_request_close).pack(side="right")



        def _sync_dirty(*_args: object) -> None:

            try:

                if note_text.edit_modified():

                    note_text.edit_modified(False)

            except Exception:

                pass

            if save_btn.winfo_exists():

                save_btn.configure(state="normal" if _is_dirty() else "disabled")



        title_var.trace_add("write", _sync_dirty)

        uploader_var.trace_add("write", _sync_dirty)

        note_text.edit_modified(False)

        note_text.bind("<<Modified>>", _sync_dirty)

        dlg._vtp_save_btn = save_btn  # type: ignore[attr-defined]

        dlg._vtp_is_dirty = _is_dirty  # type: ignore[attr-defined]

        dlg._vtp_title_var = title_var  # type: ignore[attr-defined]

        dlg._vtp_uploader_var = uploader_var  # type: ignore[attr-defined]

        dlg._vtp_note_text = note_text  # type: ignore[attr-defined]

        dlg.protocol("WM_DELETE_WINDOW", _request_close)

        dlg.bind("<Escape>", _request_close)

        self.app._fit_dialog_to_content(dlg, min_w=520, max_w=700, min_h=300, max_h=500)



    def _relink_selected_external_vod(self) -> None:

        entries = self._get_selected_vod_entries()

        if len(entries) != 1 or not entries[0].is_external:

            messagebox.showinfo(tr_log("提示"), tr_log("請只選取一筆外部影片建檔後重新指定路徑。"), parent=self)

            return

        entry = entries[0]

        path = filedialog.askopenfilename(

            parent=self,

            title="重新指定外部影片路徑",

            filetypes=[("影音檔案", "*.mp4 *.mkv *.mov *.flv *.ts *.webm *.m4v *.avi *.mpg *.mpeg *.m2ts"), ("所有檔案", "*.*")],

        )

        if not path:

            return

        new_path = Path(path)

        if not new_path.is_file():

            messagebox.showerror(tr_log("路徑無效"), tr_log("選取的檔案目前無法讀取。"), parent=self)

            return

        if new_path.suffix.lower() not in {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".m4v", ".avi", ".mpg", ".mpeg", ".m2ts"}:

            messagebox.showerror(tr_log("格式不支援"), tr_log("請選擇支援的影片格式。"), parent=self)

            return

        self._push_vod_list_undo()

        self.app.external_vod_records[entry.folder_name]["video_path"] = str(new_path.resolve())

        self.app._save_config()

        self.refresh_library()



    def _remove_external_records_only(self) -> None:

        entries = [entry for entry in self._get_selected_vod_entries() if entry.is_external]

        if not entries:

            return

        self._push_vod_list_undo()

        for entry in entries:

            self.app.external_vod_records.pop(entry.folder_name, None)

            self.app.vod_group_map.pop(entry.folder_name, None)

        self.app._save_config()

        self.refresh_library()
        msg = tr_log(f"✓ 已從直播庫移除 {len(entries)} 筆外部建檔索引（外部原檔與切片已保留；按 Ctrl+Z 可復原）")
        self.summary_var.set(msg)
        self.app.log(tr_log(f"[本機直播庫] {msg}"))



    def _delete_external_vods_and_clips(self) -> None:

        entries = [entry for entry in self._get_selected_vod_entries() if entry.is_external]

        if not entries:

            return

        if not self._ask_fitted_confirmation(

            "確認刪除外部直播",

            f"即將永久刪除 {len(entries)} 筆外部直播原檔與對應切片。是否繼續？",
            confirm_key="lib.confirm_delete",

        ):

            return

        detail_lines: List[str] = []

        for entry in entries:

            source = str(entry.video_path) if entry.video_path else "（未記錄路徑）"

            detail_lines.append(f"直播：{entry.title}\n原始影片：{source}\n切片資料夾：{entry.clip_dir}")

        if not self._ask_fitted_confirmation(

            "第二次確認永久刪除",

            "這些檔案將無法復原。請確認外部原始影片完整路徑與切片資料夾：\n\n" + "\n\n".join(detail_lines),
            confirm_key="lib.confirm_delete",
            header_text=t("vod_lib.delete_confirm_header", count=len(entries)),
            detail_text="\n\n".join(detail_lines),

        ):

            return



        # 刪除前若分頁 1 正載入這些外部影片，先安全卸載釋放檔案控制碼
        pre_targets: List[Path] = []
        for entry in entries:
            if entry.video_path:
                pre_targets.append(entry.video_path)
            if entry.clip_dir:
                pre_targets.append(entry.clip_dir)
        if hasattr(self.app, "_unload_media_for_deleted_targets"):
            if self.app._unload_media_for_deleted_targets(pre_targets, [e.folder_name for e in entries]) is False:
                return
        VodLibraryWindow._invalidate_lib_thumbnails(self, pre_targets)

        removed_keys: List[str] = []
        deleted_paths: List[Path] = []
        failed: List[str] = []
        selected_folder_names = {e.folder_name for e in entries}
        other_clip_dir_keys = {
            _path_cf_key(other.clip_dir)
            for other in (getattr(self, "_all_entries", None) or [])
            if getattr(other, "folder_name", None) not in selected_folder_names and getattr(other, "clip_dir", None)
        }

        for entry in entries:
            entry_failed = False
            try:
                if entry.video_path and _is_symlink_or_reparse_point(entry.video_path):
                    entry_failed = True
                    failed.append(f"{entry.video_path}（符號連結或重解析點，已拒絕刪除）")
                    self.app.log(tr_log(f"[外部直播刪除] 已拒絕刪除符號連結原始影片：{entry.video_path}"))
                elif entry.video_path and entry.video_path.is_file():
                    entry.video_path.unlink()
                    deleted_paths.append(entry.video_path)
                    self.app.log(tr_log(f"[外部直播刪除] 已刪除原始影片：{entry.video_path}"))
            except OSError as exc:
                entry_failed = True
                failed.append(f"{entry.video_path}（{exc}）")
            try:
                if entry.clip_dir and (_is_symlink_or_reparse_point(entry.clip_dir) or entry.clip_dir.is_dir()):
                    clips_root = Path(
                        self.app.out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips")
                    )
                    if not _is_safe_managed_subdir(entry.clip_dir, clips_root):
                        entry_failed = True
                        failed.append(f"{entry.clip_dir}（非受管切片資料夾，已拒絕刪除）")
                        self.app.log(tr_log(f"[外部直播刪除] 已拒絕刪除非受管切片路徑：{entry.clip_dir}"))
                    elif _path_cf_key(entry.clip_dir) in other_clip_dir_keys:
                        self.app.log(tr_log(f"[外部直播刪除] 切片資料夾與其他場次共用，已保留：{entry.clip_dir}"))
                    else:
                        _safe_rmtree_no_reparse(entry.clip_dir)
                        deleted_paths.append(entry.clip_dir)
                        self.app.log(tr_log(f"[外部直播刪除] 已刪除切片資料夾：{entry.clip_dir}"))
            except OSError as exc:
                entry_failed = True
                failed.append(f"{entry.clip_dir}（{exc}）")
            if not entry_failed:
                removed_keys.append(entry.folder_name)

        if removed_keys or deleted_paths:
            if hasattr(self.app, "_cleanup_deleted_vod_metadata"):
                self.app._cleanup_deleted_vod_metadata(removed_keys, deleted_paths, remove_external=True)
            else:
                for key in removed_keys:
                    self.app.external_vod_records.pop(key, None)
                    self.app.vod_group_map.pop(key, None)
                self.app._save_config()

        self.refresh_library()

        if failed:
            self._show_delete_failed_dialog(failed, ok_cnt=len(deleted_paths))



    def _on_vod_right_click(self, event: tk.Event) -> None:

        row = self.vod_tree.identify_row(event.y)

        if not row:

            return

        cur_sel = self.vod_tree.selection()

        if row not in cur_sel:

            self.vod_tree.selection_set(row)

            self._on_vod_select()

            cur_sel = (row,)



        entries = self._get_selected_vod_entries()

        cnt = len(entries)

        suffix = f"（已選 {cnt} 場）" if cnt > 1 else ""

        downloads_dir = Path(__file__).resolve().parent / "downloads"

        has_any_vid = any(e.video_path and e.video_path.is_file() for e in entries)

        has_any_vid_or_chat = any(

            (e.video_path and e.video_path.is_file()) or (e.chat_path and e.chat_path.is_file())

            for e in entries

        )

        has_any_dl_folder = any((downloads_dir / e.folder_name).is_dir() for e in entries)

        has_any_clips = any(bool(e.clip_files) or e.clip_dir.is_dir() for e in entries)



        menu = tk.Menu(self, tearoff=0)

        menu.add_command(label=tr_text("🏷️ 管理標籤（主播／遊戲類型）..."), command=self._edit_selected_vod_tags)

        sub = tk.Menu(menu, tearoff=0)

        by_key = {format_vod_group_key(g): g for g in self.app.vod_groups if g.get("name")}

        children_map: dict[str, List[dict[str, Any]]] = {}

        top_list: List[dict[str, Any]] = []

        for g in self.app.vod_groups:

            if not g.get("name"):

                continue

            gp = str(g.get("parent", "")).strip()

            if not gp or gp not in by_key:

                top_list.append(g)

            else:

                children_map.setdefault(gp, []).append(g)



        def _populate_group_menu(target_menu: tk.Menu, items: Sequence[dict[str, Any]], depth: int = 0) -> None:

            for item in items:

                ikey = format_vod_group_key(item)

                iname = str(item.get("name", "")).strip()

                kids = children_map.get(ikey, [])

                if kids and depth < 5:

                    kid_menu = tk.Menu(target_menu, tearoff=0)

                    kid_menu.add_command(

                        label=tr_text(f"📁 {iname}（指派至此資料夾）"),

                        command=lambda n=ikey: self._assign_group_to_selected(n),

                    )

                    kid_menu.add_separator()

                    _populate_group_menu(kid_menu, kids, depth + 1)

                    target_menu.add_cascade(label=f"📁 {iname}", menu=kid_menu)

                else:

                    target_menu.add_command(

                        label=f"● {iname}",

                        command=lambda n=ikey: self._assign_group_to_selected(n),

                    )



        _populate_group_menu(sub, top_list)

        sub.add_separator()

        sub.add_command(label=tr_text("取消分類（設為未分類）"), command=lambda: self._assign_group_to_selected(""))

        menu.add_cascade(label=tr_text(f"📁 移至分類資料夾{suffix}"), menu=sub)

        menu.add_command(label=tr_text("🎨 管理分類資料夾與顏色..."), command=self._open_group_manager)

        menu.add_separator()

        menu.add_command(label=tr_text("★ 載入至主畫面"), command=self._load_selected_to_main)

        menu.add_command(label=t("vod.edit_metadata"), command=self._edit_selected_vod_metadata)
        menu.add_command(label=tr_text("✏️ 編輯標題與紀錄…"), command=self._edit_selected_vod_record)

        menu.add_separator()

        menu.add_command(
            label=t("vod_lib.menu_open_source_folder"),
            command=self._open_vod_folder,
            state="normal" if len(entries) == 1 else "disabled",
        )

        menu.add_command(
            label=t("vod_lib.menu_open_clip_folder"),
            command=self._open_clip_folder,
            state="normal" if (len(entries) == 1 and has_any_clips) else "disabled",
        )

        menu.add_separator()

        external_entries = [entry for entry in entries if entry.is_external]

        if len(entries) == 1 and len(external_entries) == 1 and (not external_entries[0].video_path or not external_entries[0].video_path.is_file()):

            menu.add_command(label=tr_text("🔗 重新指定影片路徑…"), command=self._relink_selected_external_vod)

        if external_entries:

            menu.add_command(

                label=tr_text("📤 僅從直播庫移除建檔（保留外部原檔與切片）"),

                command=self._remove_external_records_only,

            )

            menu.add_command(

                label=tr_text("⚠️ 刪除整場直播（連同外部原檔＋所有切片全刪）"),

                command=self._delete_external_vods_and_clips,

            )

            menu.add_separator()

        if len(external_entries) < len(entries):

            menu.add_command(

                label=tr_text(f"🗑 僅刪除原始影片（保留彈幕與切片）{suffix}"),

                command=lambda: self._delete_selected_vods("video_only"),

                state="normal" if has_any_vid else "disabled",

            )

            menu.add_command(

                label=tr_text(f"🗑 刪除影片＋彈幕（保留切片與主播資訊）{suffix}"),

                command=lambda: self._delete_selected_vods("video_and_chat"),

                state="normal" if has_any_vid_or_chat else "disabled",

            )

            menu.add_command(

                label=tr_text(f"🧹 將剩餘下載檔案全數刪除（僅保留切片）{suffix}"),

                command=lambda: self._delete_selected_vods("downloads_all"),

                state="normal" if has_any_dl_folder else "disabled",

            )

        menu.add_command(

            label=tr_text(f"🗑 僅刪除所有切片（保留原片）{suffix}"),

            command=lambda: self._delete_selected_vods("clips_only"),

            state="normal" if has_any_clips else "disabled",

        )

        if len(external_entries) < len(entries):

            menu.add_command(

                label=tr_text(f"⚠️ 刪除整場直播（原片＋彈幕＋切片全刪）{suffix}"),

                command=lambda: self._delete_selected_vods("all"),

            )

        try:

            menu.tk_popup(event.x_root, event.y_root)

        finally:

            menu.grab_release()



    def _delete_selected_vods(self, mode: str) -> None:

        """

        檔案管理刪除選中的直播：

        - mode == 'video_only': 僅刪除 downloads/<folder>/*.mp4（保留彈幕／字幕與所有切片）

        - mode == 'video_and_chat': 刪除原片（含純音訊）＋彈幕檔，保留 .info.json 與所有切片

        - mode == 'downloads_all': 徹底刪除整個 downloads/<folder>（原片、彈幕、字幕、剩餘檔全清，僅保留 clips/ 切片）

        - mode == 'clips_only': 僅刪除 clips/<folder> 整個切片資料夾（保留原片）

        - mode == 'all': 徹底刪除 downloads/<folder> 與 clips/<folder>

        """

        if mode == "external_remove":

            self._remove_external_records_only()

            return

        if mode == "external_all":

            self._delete_external_vods_and_clips()

            return

        selected_entries = self._get_selected_vod_entries()

        entries = selected_entries if mode == "clips_only" else [entry for entry in selected_entries if not entry.is_external]

        if not entries:

            return

        downloads_dir = Path(__file__).resolve().parent / "downloads"
        clips_base = Path(self.app.out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))
        targets = collect_managed_vod_delete_targets(entries, downloads_dir, mode, clips_base=clips_base)

        if not targets:
            messagebox.showinfo(tr_log("提示"), tr_log("所選直播沒有可刪除的對應檔案。"), parent=self)
            return

        mode_title = {
            "video_only": "僅刪除原始影片（保留彈幕與切片）",
            "video_and_chat": "刪除影片＋彈幕（保留所有切片與主播資訊）",
            "downloads_all": "將剩餘下載檔案全數刪除（清空 downloads/，僅保留切片）",
            "clips_only": "僅刪除所有切片資料夾（保留原片）",
            "all": "永久刪除整場直播（原片＋彈幕＋所有切片）",
        }[mode]

        if mode in ("all", "downloads_all"):
            detail_blocks: List[str] = [f"• {e.title}" for e in entries]
            detail_blocks.append("")
            detail_blocks.append(t("vod_lib.delete_targets_section"))
            detail_blocks.extend(f"  - {p}" for p in targets)
            detail_txt = "\n".join(detail_blocks)
        else:
            detail_txt = "\n".join(f"• {e.title}" for e in entries)

        if not self._ask_fitted_confirmation(
            tr_log(f"確認{mode_title}"),
            tr_log(f"確定要執行「{mode_title}」嗎？（此動作無法復原）\n\n目標直播（共 {len(entries)} 場）：\n{detail_txt}"),
            confirm_key="lib.confirm_delete",
            header_text=tr_log(f"確定要執行「{mode_title}」嗎？（共選取 {len(entries)} 筆，此動作無法復原）"),
            detail_text=detail_txt,
        ):
            return

        # 刪除前若分頁 1 正載入這些直播，先安全卸載釋放控制碼並避免關閉時回寫舊草稿
        folder_names = [e.folder_name for e in entries]
        if hasattr(self.app, "_unload_media_for_deleted_targets"):
            if self.app._unload_media_for_deleted_targets(targets, folder_names) is False:
                return
        VodLibraryWindow._invalidate_lib_thumbnails(self, targets)

        ok_cnt = 0
        deleted_paths: List[Path] = []
        failed: List[str] = []

        for target_p in targets:
            try:
                if _is_symlink_or_reparse_point(target_p):
                    raise OSError(tr_log(f"符號連結或重解析點，已拒絕刪除：{target_p}"))
                if target_p.is_dir():
                    if not (
                        _is_safe_managed_subdir(target_p, downloads_dir)
                        or _is_safe_managed_subdir(target_p, clips_base)
                    ):
                        raise OSError(tr_log(f"非受管目錄，已拒絕刪除：{target_p}"))
                    _safe_rmtree_no_reparse(target_p)
                elif target_p.is_file():
                    if _has_reparse_in_chain(target_p, downloads_dir) and _has_reparse_in_chain(target_p, clips_base):
                        raise OSError(tr_log(f"路徑含符號連結或重解析點，已拒絕刪除：{target_p}"))
                    target_p.unlink()
                else:
                    continue
                ok_cnt += 1
                deleted_paths.append(target_p)
                self.app.log(tr_log(f"[直播庫刪除] 已刪除：{target_p}"))
            except Exception as exc:
                failed.append(f"{target_p}（{exc}）")

        if mode == "all":
            # 僅針對沒有殘留受管目錄的場次清除中繼資料、草稿與搜尋索引
            all_deleted_folder_names = [
                e.folder_name
                for e in entries
                if not any(p.exists() for p in _collect_entry_managed_download_subfolders(e, downloads_dir))
            ]
            # 同時納入已刪除子資料夾名稱（涵蓋合併卡片的多個資料夾鍵）
            extra_names = [p.name for p in deleted_paths if p.parent.resolve() == downloads_dir.resolve()]
            cleanup_names = list(dict.fromkeys(all_deleted_folder_names + extra_names))
            if hasattr(self.app, "_cleanup_deleted_vod_metadata"):
                self.app._cleanup_deleted_vod_metadata(cleanup_names, deleted_paths, remove_external=False)
            else:
                for fname in cleanup_names:
                    self.app.vod_group_map.pop(fname, None)
                    self.app.vod_library_overrides.pop(fname, None)
                self.app._save_config()
        elif deleted_paths and hasattr(self.app, "_cleanup_deleted_vod_metadata"):
            # 僅刪影片／彈幕時保留候選草稿，只清除失效路徑欄位並同步清理搜尋索引
            self.app._cleanup_deleted_vod_metadata([], deleted_paths, remove_external=False, remove_drafts=False)

        self.refresh_library()

        if failed:
            self._show_delete_failed_dialog(failed, ok_cnt=ok_cnt)



    def _on_clip_right_click(self, event: tk.Event) -> None:

        row = self.clip_tree.identify_row(event.y)

        if not row:

            return

        cur_sel = self.clip_tree.selection()

        if row not in cur_sel:

            self.clip_tree.selection_set(row)

            cur_sel = (row,)

        cnt = len(cur_sel)

        suffix = f"（已選 {cnt} 支）" if cnt > 1 else ""

        menu = tk.Menu(self, tearoff=0)

        menu.add_command(label=tr_text(f"▶ 播放選中切片{suffix}"), command=self._play_selected_clip)

        menu.add_command(label=tr_text("📂 在檔案總管中顯示"), command=self._reveal_selected_clip)

        menu.add_separator()

        menu.add_command(label=tr_text(f"🗑 刪除選中切片檔案{suffix}"), command=self._delete_selected_clips)

        try:

            menu.tk_popup(event.x_root, event.y_root)

        finally:

            menu.grab_release()



    def _reveal_selected_clip(self) -> None:

        sel = self.clip_tree.selection()

        if not sel or not sel[0].isdigit():

            return

        pos = int(sel[0])

        if 0 <= pos < len(self._current_clips):

            self.app._action_open_in_folder(self._current_clips[pos][0])



    def _delete_selected_clips(self) -> None:

        """批次永久刪除下方清單中選中的切片 .mp4 檔案，並同步刷新直播庫"""

        sel = self.clip_tree.selection()

        if not sel:

            messagebox.showinfo(tr_log("提示"), tr_log("請先在下方切片清單點選（或 Ctrl/Shift 多選）要刪除的精華片段。"), parent=self)

            return

        clips_base = Path(self.app.out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))
        clips_base_safe = not _is_symlink_or_reparse_point(clips_base)
        clips_base_res: Optional[Path] = None
        if clips_base_safe:
            try:
                clips_base_res = clips_base.resolve()
                if _is_symlink_or_reparse_point(clips_base_res):
                    clips_base_safe = False
                    clips_base_res = None
            except (OSError, RuntimeError):
                clips_base_safe = False
                clips_base_res = None

        def _is_safe_managed_clip_file(cp: Path) -> bool:
            if not clips_base_safe or clips_base_res is None:
                return False
            if _is_symlink_or_reparse_point(cp) or _has_reparse_in_chain(cp, clips_base_res):
                return False
            try:
                cp_res = cp.resolve()
                cp_res.relative_to(clips_base_res)
                if cp_res == clips_base_res:
                    return False
                if _is_symlink_or_reparse_point(cp_res):
                    return False
                return cp.is_file()
            except (OSError, RuntimeError, ValueError):
                return False

        targets: List[Path] = []
        rejected_unsafe: List[str] = []

        for iid in sel:

            if iid.isdigit():

                pos = int(iid)

                if 0 <= pos < len(self._current_clips):

                    cp = self._current_clips[pos][0]

                    if _is_safe_managed_clip_file(cp):
                        targets.append(cp)
                    elif _is_symlink_or_reparse_point(cp) or cp.exists():
                        rejected_unsafe.append(f"{cp}（非受管切片路徑或符號連結，已拒絕刪除）")
                        self.app.log(tr_log(f"[直播庫刪除切片] 已拒絕刪除不安全路徑：{cp}"))

        if not targets:
            if rejected_unsafe:
                self._show_delete_failed_dialog(rejected_unsafe, ok_cnt=0)
            return

        detail_txt = "\n".join(f"• {p}" for p in targets)
        header_txt = tr_log(f"確定要永久刪除以下 {len(targets)} 支精華切片嗎？（此動作無法復原）")

        if not self._ask_fitted_confirmation(
            tr_log("確認刪除切片"),
            f"{header_txt}\n\n{detail_txt}",
            confirm_key="lib.confirm_delete",
            header_text=header_txt,
            detail_text=detail_txt,
            danger=True,
        ):

            return

        # 刪除前若分頁 1 正載入這些切片，先安全卸載釋放檔案控制碼
        if hasattr(self.app, "_unload_media_for_deleted_targets"):
            if self.app._unload_media_for_deleted_targets(targets, []) is False:
                return
        VodLibraryWindow._invalidate_lib_thumbnails(self, targets)

        ok_cnt = 0
        failed: List[str] = list(rejected_unsafe)

        for p in targets:

            try:
                if not _is_safe_managed_clip_file(p):
                    raise OSError(tr_log("非受管切片路徑或符號連結，已拒絕刪除"))

                p.unlink()
                ok_cnt += 1

                self._clip_meta_cache.pop(p, None)

                self.app.log(tr_log(f"[直播庫刪除切片] 已刪除：{p}"))

            except Exception as exc:

                failed.append(f"{p}（{exc}）")

        self.refresh_library()

        if failed:

            self._show_delete_failed_dialog(failed, ok_cnt=ok_cnt)



    def _auto_classify_unassigned(self) -> None:

        """對尚未手動分類的舊直播自動依主播名與關鍵字歸類（若已關閉自動分類則略過）"""

        if not self.app.auto_group_enabled_var.get():

            return

        changed = False

        valid_names = {format_vod_group_key(g) for g in self.app.vod_groups if g.get("name")}

        for e in self._all_entries:

            cur = self.app.vod_group_map.get(e.folder_name, "")

            if cur and cur in valid_names:

                continue

            meta = self.app._extract_vod_entry_metadata(e) if hasattr(self.app, "_extract_vod_entry_metadata") else None
            matched = self.app._match_vod_group_with_autocreate(e.title, e.uploader, metadata=meta)

            if matched:

                self.app.vod_group_map[e.folder_name] = matched

                valid_names.add(matched)

                changed = True

        if changed:

            self.app._save_config()



    def refresh_library(self) -> None:

        downloads_dir = Path(__file__).resolve().parent / "downloads"

        clips_base = Path(self.app.out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))

        self._clip_meta_cache.clear()

        before_records = copy.deepcopy(self.app.external_vod_records)
        self._all_entries = scan_local_vod_library(

            downloads_dir,

            clips_base,

            external_records=self.app.external_vod_records,

            entry_overrides=self.app.vod_library_overrides,

        )

        if self.app.external_vod_records != before_records:
            self.app._save_config()

        self._auto_classify_unassigned()

        total_clips = sum(len(e.clip_files) for e in self._all_entries)

        self.summary_var.set(tr_log(f"共找到 {len(self._all_entries)} 場舊直播、{total_clips} 支已切精華"))

        self._refresh_folder_tree()

        self._apply_filter()

        if self.app._sheet_window and self.app._sheet_window.winfo_exists():

            self.app._sheet_window.resync_library_status(manual=False)


    def _queue_focus_refresh(self, _event: Optional[tk.Event] = None) -> None:
        pending_id = getattr(self, "_library_focus_refresh_id", None)
        if pending_id is not None:
            try:
                self.after_cancel(pending_id)
            except tk.TclError:
                pass
        self._library_focus_refresh_id = self.after(180, self._refresh_after_focus)


    def _refresh_after_focus(self) -> None:
        self._library_focus_refresh_id = None
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        if self._vod_dragging:
            return
        self.refresh_library()



    def _apply_filter(self) -> None:

        kw = self.search_var.get().strip().lower()

        raw_g_filter = self.group_filter_var.get()

        g_filter = re.sub(r"^\s*└\s*", "", raw_g_filter).strip()

        t_filter = self.tag_filter_var.get()

        g_colors = self._get_group_color_map()



        filtered: List[LocalVodEntry] = []

        meta_cache: dict[str, tuple[List[str], List[str]]] = {}

        for e in self._all_entries:

            streamers, game_tags = self.app.get_vod_meta_tags(e.folder_name, title=e.title, uploader=e.uploader)

            meta_cache[e.folder_name] = (streamers, game_tags)

            grp = self.app.vod_group_map.get(e.folder_name, "")

            if grp and grp not in g_colors:

                grp = ""

            all_s = list(streamers)

            if grp and grp not in all_s:

                all_s.insert(0, grp)



            g_filter_clean = re.sub(r"^\s*└\s*", "", g_filter).strip()
            g_filter_canon = canonicalize_builtin_path("vod_group", to_canonical_zh(g_filter_clean))

            t_filter_canon = canonicalize_builtin_name("tag", to_canonical_zh(t_filter))

            if self._folder_filter_active:
                if not folder_selection_matches_groups(self._selected_folder_filter_keys, all_s):
                    continue
            elif g_filter_canon == "未分類" and all_s:
                continue
            elif g_filter_canon not in ("全部主播", "全部群組", "未分類"):
                if not any(vod_group_matches_filter(s, g_filter_canon) for s in all_s):
                    continue

            if t_filter_canon != "全部類型" and t_filter_canon not in game_tags:

                continue

            if kw:

                hay = f"{e.title} {e.folder_name} {e.uploader} {e.note} {' '.join(all_s)} {' '.join(game_tags)}".lower()

                if kw not in hay:

                    continue

            filtered.append(e)

        self._filtered_entries = filtered



        prev_folder = self._current_entry.folder_name if self._current_entry is not None else ""

        for item in self.vod_tree.get_children():

            self.vod_tree.delete(item)



        # 僅對有指定顏色（含繼承自母資料夾顏色）的群組註冊顏色 tag；全層皆未設色者維持透明

        group_tag_by_name: dict[str, str] = {}

        for idx_g, g in enumerate(self.app.vod_groups):

            gkey = format_vod_group_key(g)

            bg = resolve_vod_group_color(gkey, self.app.vod_groups) if gkey else ""

            if bg and gkey:

                self.vod_tree.tag_configure(f"grp_{idx_g}", background=bg, foreground=_pick_contrast_fg(bg))

                group_tag_by_name[gkey] = f"grp_{idx_g}"



        s_root = self.app.auto_group_streamer_root_var.get().strip()

        for idx, entry in enumerate(self._filtered_entries):

            streamers, game_tags = meta_cache.get(entry.folder_name, ([], []))

            grp = self.app.vod_group_map.get(entry.folder_name, "")

            if grp not in group_tag_by_name:

                grp = next((s for s in streamers if s in group_tag_by_name), grp)

            # 本機主播清單中的「主播」欄只顯示純主播名稱，不顯示多層資料夾路徑

            if streamers:

                grp_lbl = "、".join(localize_builtin_name("vod_group", s) for s in streamers)

            elif grp:

                raw_s = extract_streamer_from_group_key(grp, s_root) or split_vod_group_key(grp)[1]
                grp_lbl = localize_builtin_name("vod_group", raw_s)

            else:

                grp_lbl = t("lib.uncategorized")

            up_lbl = "、".join(localize_builtin_name("tag", tg) for tg in game_tags) if game_tags else "—"

            seg_cnt = len(entry.segments)

            if seg_cnt > 1:

                vid_lbl = t("vod_lib.cell_segments", count=seg_cnt)

            elif entry.video_path and entry.video_path.is_file():

                gb = entry.size_bytes / (1024 ** 3)

                size_lbl = f"{gb:.2f} GB" if gb >= 0.1 else f"{entry.size_bytes / (1024 ** 2):.0f} MB"

                vid_lbl = (
                    t("vod_lib.cell_audio_size", size=size_lbl)
                    if entry.video_path.suffix.lower() in (".mp3", ".m4a", ".wav", ".opus")
                    else size_lbl
                )

            elif entry.is_external and entry.video_path:

                vid_lbl = t("vod_lib.cell_missing")

            else:

                vid_lbl = tr_text("（無原片）")

            chat_lbl = t("vod_lib.cell_yes") if entry.chat_path else t("vod_lib.cell_no")

            clip_lbl = t("vod_lib.cell_clips", count=len(entry.clip_files)) if entry.clip_files else "-"

            dt_lbl = time.strftime("%Y-%m-%d %H:%M", time.localtime(entry.mtime)) if entry.mtime > 0 else "-"

            tags = (group_tag_by_name[grp],) if grp in group_tag_by_name else ()

            self.vod_tree.insert(

                "",

                "end",

                iid=str(idx),

                values=(grp_lbl, up_lbl, self._display_vod_title(entry), vid_lbl, chat_lbl, clip_lbl, dt_lbl),

                tags=tags,

            )



        if self._filtered_entries:

            keep_iid = "0"
            if prev_folder:
                for i_keep, e_keep in enumerate(self._filtered_entries):
                    if e_keep.folder_name == prev_folder:
                        keep_iid = str(i_keep)
                        break

            self.vod_tree.selection_set(keep_iid)

            self._on_vod_select()

        else:

            self._current_entry = None

            self._current_clips = []

            for item in self.clip_tree.get_children():

                self.clip_tree.delete(item)

            self._render_segment_tree_for_entry(None)

            if hasattr(self, "clip_header_var"):
                self.clip_header_var.set("")

            self._sync_library_buttons()



    def _sync_library_buttons(self) -> None:

        """依目前所選舊直播是否具備原片／下載資料夾／切片，自動鎖定無法使用的按鈕"""

        selected = self._get_selected_vod_entries()

        entry = self._current_entry if len(selected) <= 1 else None

        has_vod = bool(entry and entry.video_path and entry.video_path.is_file())

        has_seg_file = bool(
            entry and any(
                Path(str(s.get("path") or "")).is_file()
                for s in (entry.segments or [])
                if isinstance(s, dict) and str(s.get("path") or "").strip()
            )
        )

        has_vod_dir = bool(
            entry
            and (
                has_vod
                or has_seg_file
                or (entry.chat_path and entry.chat_path.is_file())
                or entry.is_external
                or (Path(__file__).resolve().parent / "downloads" / entry.folder_name).is_dir()
            )
        )

        has_clips = bool(entry and entry.clip_files)

        has_clip_dir = bool(
            entry
            and (
                entry.clip_dir.is_dir()
                or any(cf.is_file() for cf in (entry.clip_files or []))
            )
        )

        self.btn_play_vod.configure(state="normal" if has_vod else "disabled")

        self.btn_open_vod_dir.configure(state="normal" if has_vod_dir else "disabled")

        self.btn_play_clip.configure(state="normal" if has_clips else "disabled")

        self.btn_del_clip.configure(state="normal" if has_clips else "disabled")

        self.btn_open_clip_dir.configure(state="normal" if has_clip_dir else "disabled")

        self.btn_load_main.configure(state="normal" if entry is not None else "disabled")

        segs = list(entry.segments) if entry is not None else []

        mergeable = [

            s for s in segs

            if str(s.get("kind") or "") != "merged" and Path(str(s.get("path") or "")).is_file()

        ]

        if hasattr(self, "btn_load_segment"):

            self.btn_load_segment.configure(state="normal" if segs else "disabled")

        if hasattr(self, "btn_open_segment_dir"):

            self.btn_open_segment_dir.configure(state="normal" if segs else "disabled")

        if hasattr(self, "btn_merge_segments"):

            can_merge = (len(mergeable) >= 2) and (not getattr(self, "_merging_segments", False))

            self.btn_merge_segments.configure(state="normal" if can_merge else "disabled")



    def _render_segment_tree_for_entry(self, entry: Optional[LocalVodEntry]) -> None:

        if not hasattr(self, "seg_tree"):

            return

        row_maps = getattr(self, "_vod_thumb_row_keys", None)
        if isinstance(row_maps, dict):
            row_maps.setdefault("seg", {}).clear()

        for item in self.seg_tree.get_children():

            self.seg_tree.delete(item)

        self._current_segments = []

        segs = list(entry.segments) if entry is not None else []

        if not segs and entry is not None and entry.video_path is not None:

            segs = [{

                "path": str(entry.video_path),

                "kind": "live_record",

                "recorded_at": entry.mtime,

                "duration_sec": 0.0,

                "start_sec": None,

                "end_sec": None,

                "label": "",

            }]

        self._current_segments = segs

        for idx, seg in enumerate(segs, 1):

            p = Path(str(seg.get("path") or ""))

            desc = format_vod_segment_label(idx, seg)

            st = t("vod_lib.seg_status_exists") if p.is_file() else t("vod_lib.seg_status_missing")

            iid = str(idx - 1)

            self.seg_tree.insert("", "end", iid=iid, values=(f"{idx:02d}", desc, p.name, st))

            seg_kind = classify_media_kind(p)
            self._attach_lib_row_thumbnail("seg", self.seg_tree, iid, p if p.is_file() else None, seg_kind)

        if hasattr(self, "detail_nb"):

            self.detail_nb.tab(1, text=tr_text(f"  📼 關聯錄影分段 / 區間 ({len(segs)})  "))

        if segs:

            self.seg_tree.selection_set("0")



    def _on_segment_right_click(self, event: tk.Event) -> None:

        if not hasattr(self, "seg_tree"):

            return

        row = self.seg_tree.identify_row(event.y)

        if not row:

            return

        if row not in self.seg_tree.selection():

            self.seg_tree.selection_set(row)

        sel = self.seg_tree.selection()

        menu = tk.Menu(self, tearoff=0)

        menu.add_command(
            label=t("vod_lib.menu_load_segment"),
            command=self._load_selected_segment_to_main,
            state="normal" if len(sel) == 1 else "disabled",
        )

        menu.add_command(
            label=t("vod_lib.menu_open_segment_folder"),
            command=self._open_selected_segment_folder,
            state="normal" if len(sel) == 1 else "disabled",
        )

        try:

            menu.tk_popup(event.x_root, event.y_root)

        finally:

            menu.grab_release()

    def _open_selected_segment_folder(self) -> None:

        if self._current_entry is None:

            messagebox.showinfo(tr_log("提示"), t("vod_lib.select_vod_first"), parent=self)

            return

        sel = self.seg_tree.selection() if hasattr(self, "seg_tree") else ()

        if not sel:

            messagebox.showinfo(tr_log("提示"), t("vod_lib.select_segment_first"), parent=self)

            return

        if len(sel) > 1:

            messagebox.showinfo(tr_log("提示"), t("vod_lib.open_folder_single_only"), parent=self)

            return

        try:

            idx = int(sel[0])

        except (TypeError, ValueError):

            return

        if not (0 <= idx < len(self._current_segments)):

            return

        seg = self._current_segments[idx]

        raw_p = str(seg.get("path") or "").strip()

        if not raw_p:

            messagebox.showwarning(tr_log("檔案遺失"), t("vod_lib.segment_file_missing", path=""), parent=self)

            return

        seg_path = Path(raw_p)

        if not seg_path.is_file():

            messagebox.showwarning(tr_log("檔案遺失"), t("vod_lib.segment_file_missing", path=str(seg_path)), parent=self)

            return

        self._reveal_in_file_manager(seg_path, fallback_dir=seg_path.parent)

    def _load_selected_segment_to_main(self) -> None:

        entry = self._current_entry

        if entry is None:

            messagebox.showinfo(tr_log("提示"), tr_log("請先選擇一場直播。"), parent=self)

            return

        sel = self.seg_tree.selection() if hasattr(self, "seg_tree") else ()

        if not sel:

            messagebox.showinfo(tr_log("提示"), tr_log("請先在關聯分段清單中選取一個段落。"), parent=self)

            return

        idx = int(sel[0])

        if not (0 <= idx < len(self._current_segments)):

            return

        seg = self._current_segments[idx]

        seg_path = Path(str(seg.get("path") or ""))

        if not seg_path.is_file():

            messagebox.showwarning(tr_log("檔案遺失"), tr_log(f"找不到此分段檔案：\n{seg_path}"), parent=self)

            return

        seg_entry = copy.copy(entry)

        seg_entry.video_path = seg_path

        self.app.load_vod_entry_from_library(seg_entry)

        self._on_close()



    def _merge_all_segments_lossless(self) -> None:

        entry = self._current_entry

        if entry is None or getattr(self, "_merging_segments", False):

            return

        segs = [

            s for s in entry.segments

            if str(s.get("kind") or "") != "merged" and Path(str(s.get("path") or "")).is_file()

        ]

        if len(segs) < 2:

            messagebox.showinfo(tr_log("提示"), tr_log("此直播至少需要 2 個存在的錄影分段才能執行無損合併。"), parent=self)

            return

        seg_paths = [Path(str(s["path"])) for s in segs]

        ext = seg_paths[0].suffix.lower() or ".mkv"

        if ext not in (".mkv", ".mp4", ".mov", ".ts"):

            ext = ".mkv"

        safe_base = sanitize_filename(entry.title) or "合併直播"

        out_path = seg_paths[0].parent / f"{safe_base}_完整無損合併{ext}"



        self._merging_segments = True

        self._sync_library_buttons()

        self.seg_info_var.set(tr_log(f"⏳ 正在以 FFmpeg (-c copy) 無損合併 {len(seg_paths)} 個分段..."))
        if hasattr(self, "seg_merge_prog"):
            if not self.seg_merge_prog.winfo_manager():
                self.seg_merge_prog.pack(side="right", padx=(6, 0))
            self.seg_merge_prog.start(12)



        def _worker() -> None:

            try:

                merged = merge_vod_segments_lossless(seg_paths, out_path, log=self.app.log)

                now_ts = time.time()

                total_dur = sum(float(s.get("duration_sec") or 0.0) for s in segs)



                def _on_done() -> None:

                    self._merging_segments = False

                    register_stream_recording_to_library(

                        self.app.external_vod_records,

                        merged,

                        entry.source_url or "",

                        title=entry.title,

                        uploader=entry.uploader,

                        kind="merged",

                        recorded_at=now_ts,

                        duration_sec=total_dur if total_dur > 0 else None,

                    )

                    self.app._save_config()

                    if self.winfo_exists():

                        if hasattr(self, "seg_merge_prog"):
                            self.seg_merge_prog.stop()
                            self.seg_merge_prog.pack_forget()
                        self.seg_info_var.set(tr_log(f"✓ 無損合併完成（共 {len(seg_paths)} 段）：{merged.name}"))

                        self.refresh_library()
                        self.app.log(tr_log(f"[本機直播庫] 已無損合併 {len(seg_paths)} 個分段為單檔：{merged}"))



                self.app.after(0, _on_done)

            except Exception as exc:

                err_msg = str(exc)



                def _on_err() -> None:

                    self._merging_segments = False

                    self._sync_library_buttons()

                    if self.winfo_exists():

                        if hasattr(self, "seg_merge_prog"):
                            self.seg_merge_prog.stop()
                            self.seg_merge_prog.pack_forget()
                        self.seg_info_var.set(tr_log(f"❌ 合併失敗：{err_msg[:60]}"))

                        messagebox.showerror(tr_log("無損合併失敗"), err_msg, parent=self)



                self.app.after(0, _on_err)



        threading.Thread(target=_worker, daemon=True).start()



    def _get_lib_thumb_manager(self) -> ThumbnailManager:
        getter = getattr(self.app, "_get_thumb_manager", None)
        if callable(getter):
            return getter()
        mgr = getattr(self, "_local_thumb_manager", None)
        if mgr is None:
            mgr = ThumbnailManager()
            self._local_thumb_manager = mgr
        return mgr

    def _get_lib_placeholder_photo(self, kind: str) -> Optional[tk.PhotoImage]:
        if not hasattr(self, "tk"):
            return None
        cache: Optional[Dict[Tuple[str, bool], tk.PhotoImage]] = getattr(self, "_vod_thumb_placeholders", None)
        if cache is None:
            cache = {}
            self._vod_thumb_placeholders = cache
        is_dark = bool(get_theme_palette().get("is_dark", False))
        key = (kind, is_dark)
        photo = cache.get(key)
        if photo is not None:
            return photo
        try:
            photo = tk.PhotoImage(master=self, data=get_placeholder_png_bytes(kind, is_dark=is_dark))
            cache[key] = photo
            return photo
        except (tk.TclError, RuntimeError, AttributeError):
            return None

    def _invalidate_lib_thumbnails(self, paths: Sequence[Path]) -> None:
        if not paths:
            return
        app_obj = getattr(self, "app", None)
        app_inv = getattr(app_obj, "_invalidate_thumbnails_for_paths", None) if app_obj is not None else None
        if callable(app_inv):
            try:
                app_inv(paths)
            except Exception:
                pass
        else:
            local_mgr = getattr(self, "_local_thumb_manager", None)
            if local_mgr is not None:
                try:
                    local_mgr.invalidate_many(paths)
                except Exception:
                    pass
        photo_map: Optional[Dict[str, tk.PhotoImage]] = getattr(self, "_vod_thumb_photos", None)
        if not photo_map:
            return
        for p in paths:
            try:
                tkey = normalize_thumb_path_key(Path(p))
            except Exception:
                continue
            prefix_dir = tkey.rstrip("\\/") + os.sep
            prefix_ts = tkey + "@t="
            for k in [
                k for k in list(photo_map.keys())
                if k == tkey or k.startswith(prefix_ts) or k.startswith(prefix_dir)
            ]:
                photo_map.pop(k, None)

    def _attach_lib_row_thumbnail(
        self,
        bucket: str,
        tree: ttk.Treeview,
        iid: str,
        source_path: Optional[Path],
        fallback_kind: str = "video",
    ) -> None:
        """為本機直播庫主清單／切片清單掛載列內縮圖（先占位後非同步回填，視窗關閉或列變更自動作廢）。"""
        if not hasattr(self, "tk") or not hasattr(tree, "winfo_exists") or getattr(self, "_vod_window_closed", False):
            return
        row_maps: Optional[Dict[str, Dict[str, str]]] = getattr(self, "_vod_thumb_row_keys", None)
        if row_maps is None:
            row_maps = {"vod": {}, "clip": {}}
            self._vod_thumb_row_keys = row_maps
        bmap = row_maps.setdefault(bucket, {})

        photo_map: Optional[Dict[str, tk.PhotoImage]] = getattr(self, "_vod_thumb_photos", None)
        if photo_map is None:
            photo_map = {}
            self._vod_thumb_photos = photo_map

        req_key = make_thumb_request_key(source_path) if source_path is not None else ""
        bmap[iid] = req_key

        if req_key and req_key in photo_map and fallback_kind in ("image", "video"):
            try:
                if tree.exists(iid):
                    tree.item(iid, image=photo_map[req_key])
            except (tk.TclError, RuntimeError):
                pass
            return

        ph = self._get_lib_placeholder_photo(fallback_kind)
        if ph is not None:
            try:
                if tree.exists(iid):
                    tree.item(iid, image=ph)
            except (tk.TclError, RuntimeError):
                pass

        if source_path is None or fallback_kind not in ("image", "video"):
            return

        is_dark = bool(get_theme_palette().get("is_dark", False))
        mgr = self._get_lib_thumb_manager()

        def _on_ready(done_key: str, png_bytes: bytes, is_placeholder: bool) -> None:
            if getattr(self, "_vod_window_closed", False):
                return

            def _apply() -> None:
                if getattr(self, "_vod_window_closed", False):
                    return
                try:
                    if not self.winfo_exists() or not tree.winfo_exists() or not tree.exists(iid):
                        return
                except (tk.TclError, RuntimeError):
                    return
                if bmap.get(iid) != done_key:
                    return
                if is_placeholder:
                    ph_now = self._get_lib_placeholder_photo(fallback_kind)
                    if ph_now is not None:
                        try:
                            tree.item(iid, image=ph_now)
                        except (tk.TclError, RuntimeError):
                            pass
                    return
                photo = photo_map.get(done_key)
                if photo is None:
                    try:
                        if len(photo_map) >= 400:
                            oldest = next(iter(photo_map), None)
                            if oldest is not None:
                                photo_map.pop(oldest, None)
                        photo = tk.PhotoImage(master=self, data=png_bytes)
                        photo_map[done_key] = photo
                    except (tk.TclError, RuntimeError):
                        return
                try:
                    if tree.exists(iid) and bmap.get(iid) == done_key:
                        tree.item(iid, image=photo)
                except (tk.TclError, RuntimeError):
                    pass

            try:
                self.after(0, _apply)
            except (tk.TclError, RuntimeError):
                pass

        mgr.request_thumbnail(source_path, _on_ready, is_dark=is_dark)

    def refresh_theme(self) -> None:
        """主題切換時同步刷新下方精華切片與關聯錄影占位縮圖配色。"""
        if getattr(self, "_vod_window_closed", False):
            return
        try:
            if not self.winfo_exists():
                return
            if self._current_entry is not None:
                self._render_clip_tree_for_entry(self._current_entry)
                self._render_segment_tree_for_entry(self._current_entry)
        except Exception:
            pass

    def _render_clip_tree_for_entry(self, entry: LocalVodEntry) -> None:

        row_maps = getattr(self, "_vod_thumb_row_keys", None)
        if isinstance(row_maps, dict):
            row_maps.setdefault("clip", {}).clear()

        for item in self.clip_tree.get_children():

            self.clip_tree.delete(item)

        self._current_clips = []

        for pos, cf in enumerate(entry.clip_files):

            meta = self._clip_meta_cache.get(cf)

            self._current_clips.append((cf, meta))

            if meta is not None:

                dur = max(0, int(meta.end_time - meta.start_time))

                idx_lbl = f"{meta.original_index:02d}" if meta.original_index is not None else f"{pos + 1:02d}"

                from models import format_clip_summary
                summary = format_clip_summary(meta)

                self.clip_tree.insert(

                    "",

                    "end",

                    iid=str(pos),

                    values=(

                        idx_lbl,

                        format_seconds(int(meta.start_time)),

                        format_seconds(int(meta.end_time)),

                        f"{dur}s",

                        meta.title,

                        summary,

                    ),

                )

            else:

                self.clip_tree.insert("", "end", iid=str(pos), values=(f"{pos + 1:02d}", "-", "-", "-", cf.name, tr_log("讀取中...")))

            cf_kind = classify_media_kind(cf)
            self._attach_lib_row_thumbnail("clip", self.clip_tree, str(pos), cf if cf.is_file() else None, cf_kind)



    def _on_vod_select(self, _event: object = None) -> None:

        sel = self.vod_tree.selection()

        if not sel:

            self._current_entry = None

            self._sync_library_buttons()

            return

        idx = int(sel[0])

        if not (0 <= idx < len(self._filtered_entries)):

            self._current_entry = None

            self._sync_library_buttons()

            return

        entry = self._filtered_entries[idx]

        self._current_entry = entry

        self._sync_library_buttons()



        # 先即時畫出切片清單與關聯分段（0ms 不卡主執行緒），未快取的 metadata 改於背景執行緒載入

        self._render_clip_tree_for_entry(entry)

        self._render_segment_tree_for_entry(entry)

        uncached = [cf for cf in entry.clip_files if cf not in self._clip_meta_cache]

        if not uncached:

            return



        gen = getattr(self, "_vod_sel_gen", 0) + 1

        self._vod_sel_gen = gen



        def _bg_load() -> None:

            loaded = load_clips_from_mp4_batch(uncached)



            def _apply() -> None:

                if not self.winfo_exists():

                    return

                for cf, meta in loaded:

                    self._clip_meta_cache[cf] = meta

                if getattr(self, "_vod_sel_gen", 0) == gen and self._current_entry is entry:

                    self._render_clip_tree_for_entry(entry)



            try:
                if self.winfo_exists():
                    self.after(0, _apply)
            except (tk.TclError, RuntimeError):
                pass



        threading.Thread(target=_bg_load, daemon=True).start()



    def _reveal_in_file_manager(self, target_file: Optional[Path], fallback_dir: Optional[Path] = None) -> bool:

        """安全開啟檔案總管；Windows 若檔案存在優先以 explorer /select 反白該檔，否則開啟資料夾。"""

        try:

            no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

            if target_file is not None and target_file.is_file():

                resolved = target_file.resolve()

                if os.name == "nt":

                    subprocess.Popen(["explorer", "/select,", str(resolved)], creationflags=no_win)

                else:

                    subprocess.Popen(["xdg-open", str(resolved.parent)])

                return True

            if fallback_dir is not None and fallback_dir.is_dir():

                resolved_dir = fallback_dir.resolve()

                if os.name == "nt":

                    subprocess.Popen(["explorer", str(resolved_dir)], creationflags=no_win)

                else:

                    subprocess.Popen(["xdg-open", str(resolved_dir)])

                return True

        except Exception as exc:

            show_target = target_file or fallback_dir or ""

            messagebox.showerror(tr_log("開啟失敗"), tr_log(f"無法開啟：{show_target}\n{exc}"), parent=self)

            return True

        return False

    def _open_with_os(self, target: Path) -> None:

        try:

            resolved = target.resolve()

            no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

            if os.name == "nt":

                if resolved.is_dir():

                    subprocess.Popen(["explorer", str(resolved)], creationflags=no_win)

                else:

                    os.startfile(str(resolved))  # type: ignore[attr-defined]

            else:

                subprocess.Popen(["xdg-open", str(resolved)])

        except Exception as exc:

            messagebox.showerror(tr_log("開啟失敗"), tr_log(f"無法開啟：{target}\n{exc}"), parent=self)



    def _play_selected_clip(self) -> None:

        sel = self.clip_tree.selection()

        if not sel:

            messagebox.showinfo(tr_log("提示"), tr_log("請先在下方清單點選至少一支已切好的精華片段。"), parent=self)

            return

        targets: List[Path] = []

        for iid in sel:

            pos = int(iid)

            if 0 <= pos < len(self._current_clips):

                clip_path = self._current_clips[pos][0]

                if clip_path.is_file():

                    targets.append(clip_path)

        if not targets:

            return

        if len(targets) > 5:

            if not messagebox.askyesno(tr_log("確認批次播放"), tr_log(f"已選取 {len(targets)} 支精華，確定要全部開啟播放嗎？"), parent=self):

                return

        for cp in targets:

            self._open_with_os(cp)



    def _play_selected_vod(self) -> None:

        if not self._current_entry or not self._current_entry.video_path or not self._current_entry.video_path.is_file():

            messagebox.showwarning(tr_log("提示"), tr_log("這場紀錄在 downloads/ 中找不到原始影片或備援音訊。"), parent=self)

            return

        self._open_with_os(self._current_entry.video_path)



    def _open_clip_folder(self) -> None:

        selected = self._get_selected_vod_entries()

        if len(selected) > 1:

            messagebox.showinfo(tr_log("提示"), t("vod_lib.open_folder_single_only"), parent=self)

            return

        entry = selected[0] if selected else self._current_entry

        if not entry:

            messagebox.showinfo(tr_log("提示"), t("vod_lib.select_vod_first"), parent=self)

            return

        selected_clip: Optional[Path] = None
        if hasattr(self, "clip_tree"):
            c_sel = self.clip_tree.selection()
            if c_sel:
                try:
                    c_pos = int(c_sel[0])
                    if 0 <= c_pos < len(self._current_clips):
                        cand = self._current_clips[c_pos][0]
                        if cand.is_file():
                            selected_clip = cand
                except (TypeError, ValueError):
                    selected_clip = None

        first_clip = selected_clip or next((cf for cf in (entry.clip_files or []) if cf.is_file()), None)

        clip_dir = (
            first_clip.parent
            if first_clip is not None
            else (entry.clip_dir if entry.clip_dir.is_dir() else None)
        )

        if not self._reveal_in_file_manager(first_clip, fallback_dir=clip_dir):

            messagebox.showinfo(tr_log("提示"), t("vod_lib.no_clip_folder"), parent=self)

    def _open_vod_folder(self) -> None:

        selected = self._get_selected_vod_entries()

        if len(selected) > 1:

            messagebox.showinfo(tr_log("提示"), t("vod_lib.open_folder_single_only"), parent=self)

            return

        entry = selected[0] if selected else self._current_entry

        if not entry:

            messagebox.showinfo(tr_log("提示"), t("vod_lib.select_vod_first"), parent=self)

            return

        target_file: Optional[Path] = None

        if entry.video_path is not None and entry.video_path.is_file():

            target_file = entry.video_path

        if target_file is None:

            for seg in entry.segments or []:

                raw_p = str(seg.get("path") or "").strip() if isinstance(seg, dict) else ""

                if raw_p and Path(raw_p).is_file():

                    target_file = Path(raw_p)

                    break

        if target_file is None and entry.chat_path is not None and entry.chat_path.is_file():

            target_file = entry.chat_path

        if target_file is not None:

            self._reveal_in_file_manager(target_file, fallback_dir=target_file.parent)

            return

        if entry.is_external:

            messagebox.showwarning(tr_log("提示"), t("vod_lib.external_source_offline"), parent=self)

            return

        dl_dir = Path(__file__).resolve().parent / "downloads" / entry.folder_name

        fallback_dir = dl_dir if dl_dir.is_dir() else (entry.video_path.parent if entry.video_path and entry.video_path.parent.is_dir() else None)

        if not self._reveal_in_file_manager(None, fallback_dir=fallback_dir):

            messagebox.showinfo(tr_log("提示"), t("vod_lib.no_source_folder"), parent=self)



    def _load_selected_to_main(self) -> None:

        if not self._current_entry:

            messagebox.showinfo(tr_log("提示"), tr_log("請先選擇一場舊直播。"), parent=self)

            return

        self.app.load_vod_entry_from_library(self._current_entry)

        self._on_close()



    def _on_close(self) -> None:

        self._vod_window_closed = True
        local_mgr = getattr(self, "_local_thumb_manager", None)
        if local_mgr is not None:
            self._local_thumb_manager = None
            try:
                local_mgr.shutdown()
            except Exception:
                pass
        for attr in ("_vod_thumb_photos", "_vod_thumb_placeholders", "_vod_thumb_row_keys"):
            obj = getattr(self, attr, None)
            if isinstance(obj, dict):
                obj.clear()
        pending_id = getattr(self, "_library_focus_refresh_id", None)
        if pending_id is not None:
            self._library_focus_refresh_id = None
            try:
                self.after_cancel(pending_id)
            except tk.TclError:
                pass
        self._hide_vod_drag_ghost()

        self.app._library_window = None

        self.destroy()


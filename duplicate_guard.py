"""
duplicate_guard.py - 檔案重複偵測、全形檔名正規化、時間軸前綴比對與 (複合) 遞增命名模組。
"""

from __future__ import annotations

import os
import re
import urllib.parse
from pathlib import Path
from typing import Iterator, Optional

from auth_cdp import is_symlink_or_reparse_point
from bot import extract_video_id, sanitize_download_title

_FULLWIDTH_TO_UNDER = str.maketrans({
    "｜": "_", "|": "_",
    "：": "_", ":": "_",
    "？": "_", "?": "_",
    "＂": "_", '"': "_",
    "＊": "_", "*": "_",
    "＜": "_", "<": "_",
    "＞": "_", ">": "_",
    "⧸": "_", "／": "_", "/": "_",
    "⧹": "_", "＼": "_", "\\": "_",
})


_RANGE_PREFIX_RE = re.compile(
    r"^(\((?:複合\d*|(?:\d{4}|\d{6})-(?:\d{4}|\d{6}|END)(?:\+(?:\d{4}|\d{6})-(?:\d{4}|\d{6}|END)|等\d+段)?)\))"
)


def next_compound_prefix(out_dir: Path, base_stem: str, ext: str) -> str:
    """為多段合併檔案自動決定不重複的 (複合)、(複合2)、(複合3)... 前綴"""
    clean_body = _RANGE_PREFIX_RE.sub("", (base_stem or "").strip())
    if find_existing_generic_file(out_dir, clean_body, ext, range_prefix="(複合)") is None:
        return "(複合)"
    idx = 2
    while True:
        cand = f"(複合{idx})"
        if find_existing_generic_file(out_dir, clean_body, ext, range_prefix=cand) is None:
            return cand
        idx += 1


def _normalize_range_prefix(prefix: str) -> str:
    """將 4 碼 (0030-0100) 與 6 碼 (000030-000100) 統一正規化為 6 碼以利重複比對"""
    p = (prefix or "").strip()
    if not p:
        return ""
    return re.sub(r"(?<!\d)(\d{4})(?!\d)", lambda m: "00" + m.group(1), p)


def _extract_range_prefix(stem: str) -> str:
    """擷取檔名開頭的時間軸標示（4 碼 MMSS 或 6 碼 HHMMSS），並正規化為統一比對鍵"""
    m = _RANGE_PREFIX_RE.match((stem or "").strip())
    return _normalize_range_prefix(m.group(1)) if m else ""


def _canonical_stem_key(stem: str) -> str:
    """將檔名正規化為比對鍵（統一 yt-dlp --windows-filenames 全形替代字元與 sanitize 底線）"""
    s = (stem or "").translate(_FULLWIDTH_TO_UNDER)
    s = re.sub(r"[\s_]+", "_", s).strip(" ._").lower()
    return s


def _iter_safe_managed_dirs(base_dir: Path, max_depth: int = 5) -> Iterator[Path]:
    """安全走訪受管目錄與其實體子資料夾（上限 5 層，自動跳過隱藏夾、暫存夾與符號連結／接合點）。"""
    if not base_dir.is_dir() or is_symlink_or_reparse_point(base_dir):
        return
    try:
        root_res = base_dir.resolve()
    except OSError:
        return
    if is_symlink_or_reparse_point(root_res):
        return
    yield root_res

    def _walk(cur: Path, depth: int) -> Iterator[Path]:
        if depth >= max_depth:
            return
        try:
            with os.scandir(str(cur)) as it:
                entries = list(it)
        except OSError:
            return
        for de in entries:
            if de.name.startswith("."):
                continue
            ep = Path(de.path)
            if is_symlink_or_reparse_point(ep):
                continue
            try:
                if not de.is_dir(follow_symlinks=False):
                    continue
                ep_res = ep.resolve()
                ep_res.relative_to(root_res)
            except (OSError, ValueError):
                continue
            yield ep_res
            yield from _walk(ep_res, depth + 1)

    yield from _walk(root_res, 0)


def _is_path_within_safe_root(candidate: Path, scope_root: Path) -> bool:
    """檢查檔案不為符號連結／重解析點，且解析路徑嚴格落於 scope_root 內。"""
    if is_symlink_or_reparse_point(candidate):
        return False
    try:
        cand_res = candidate.resolve()
        cand_res.relative_to(scope_root)
        return cand_res != scope_root
    except (OSError, ValueError):
        return False


def find_existing_generic_file(
    out_dir: Path,
    stem: str,
    ext: str,
    url: str = "",
    url_map_by_path: Optional[dict[str, str]] = None,
    range_prefix: str = "",
    search_root: Optional[Path] = None,
) -> Optional[Path]:
    """
    檢查目標資料夾（及受管實體子資料夾）內是否已存在「相同名稱＋相同格式（副檔名）＋相同下載時間範圍」的影片／音訊檔：
    - 若檔案格式不同（如 .mp4 vs .mp3）或下載時間範圍不同（如完整版 vs (000100-000230)），不視為重複
    - 若同格式且同範圍，優先依網址／YouTube ID 秒速命中，其次以正規化檔名比對（相容 yt-dlp 全形符號）
    - 支援檔案已搬移至受管實體子資料夾後仍可正確防重複偵測
    """
    norm_ext = (ext if ext.startswith(".") else f".{ext}").lower()
    want_prefix = _normalize_range_prefix(range_prefix)
    scope_base = search_root if search_root is not None else out_dir

    if url and url_map_by_path and scope_base.is_dir() and not is_symlink_or_reparse_point(scope_base):
        try:
            scope_resolved = scope_base.resolve()
            req_vid = extract_video_id(url)
            for p_str, saved_u in url_map_by_path.items():
                if not saved_u:
                    continue
                same_u = saved_u.strip() == url.strip()
                if not same_u and req_vid:
                    same_u = extract_video_id(saved_u) == req_vid
                if same_u:
                    p = Path(p_str)
                    if (
                        p.is_file()
                        and p.suffix.lower() == norm_ext
                        and _is_path_within_safe_root(p, scope_resolved)
                        and _extract_range_prefix(p.stem) == want_prefix
                    ):
                        return p
        except Exception:
            pass

    if not stem or not stem.strip() or not scope_base.is_dir():
        return None

    dirs_to_check: list[Path] = []
    if out_dir.is_dir() and not is_symlink_or_reparse_point(out_dir):
        dirs_to_check.append(out_dir)
    if search_root is not None or bool(url):
        seen_dirs = {str(d.resolve()).casefold() for d in dirs_to_check}
        for d in _iter_safe_managed_dirs(scope_base):
            dk = str(d).casefold()
            if dk not in seen_dirs:
                seen_dirs.add(dk)
                dirs_to_check.append(d)

    eff_stem = stem if (not want_prefix or stem.startswith(want_prefix)) else f"{want_prefix}{stem}"
    safe = sanitize_download_title(eff_stem)[:76]
    if safe:
        for check_dir in dirs_to_check:
            cand = check_dir / f"{safe}{norm_ext}"
            if not is_symlink_or_reparse_point(cand) and cand.is_file() and _extract_range_prefix(cand.stem) == want_prefix:
                return cand

    base_stem_only = _RANGE_PREFIX_RE.sub("", stem.strip())
    target_key = _canonical_stem_key(base_stem_only)
    if not target_key:
        return None
    target_key_60 = _canonical_stem_key(base_stem_only[:60])

    for check_dir in dirs_to_check:
        try:
            children = list(check_dir.iterdir())
        except OSError:
            continue
        for p in children:
            if is_symlink_or_reparse_point(p) or not p.is_file() or p.suffix.lower() != norm_ext:
                continue
            if _extract_range_prefix(p.stem) != want_prefix:
                continue
            pk = _canonical_stem_key(_RANGE_PREFIX_RE.sub("", p.stem.strip()))
            if not pk:
                continue
            if pk == target_key or pk == target_key_60:
                return p
            if len(pk) >= 40 and len(target_key) >= 40 and pk[:40] == target_key[:40]:
                return p
    return None


def predict_media_ext(url: str, webp_action: str = "png") -> str:
    """依圖片／GIF 網址與 WebP 轉檔設定推測最終儲存副檔名（無法推測則回傳空字串）"""
    raw_ext = Path(urllib.parse.urlsplit(url).path).suffix.lower()
    if raw_ext == ".webp":
        return ".png" if webp_action == "png" else (".jpg" if webp_action == "jpg" else ".webp")
    if raw_ext == ".jpeg":
        return ".jpg"
    if raw_ext in (".png", ".jpg", ".gif", ".bmp"):
        return raw_ext
    return ""


def find_existing_media_file(
    out_dir: Path,
    stem: str,
    url: str,
    webp_action: str = "png",
    url_map_by_path: Optional[dict[str, str]] = None,
    search_root: Optional[Path] = None,
) -> Optional[Path]:
    """檢查目標資料夾（及受管實體子資料夾）內是否已存在相同名稱與格式的圖片／GIF（或同網址先前已下載且仍存在的檔案）"""
    scope_base = search_root if search_root is not None else out_dir
    dirs_to_check: list[Path] = []
    if out_dir.is_dir() and not is_symlink_or_reparse_point(out_dir):
        dirs_to_check.append(out_dir)
    if search_root is not None or bool(url):
        seen_dirs = {str(d.resolve()).casefold() for d in dirs_to_check}
        for d in _iter_safe_managed_dirs(scope_base):
            dk = str(d).casefold()
            if dk not in seen_dirs:
                seen_dirs.add(dk)
                dirs_to_check.append(d)

    safe = sanitize_download_title(stem)[:60] if stem.strip() else ""
    pred_ext = predict_media_ext(url, webp_action)
    if safe and pred_ext:
        for check_dir in dirs_to_check:
            cand = check_dir / f"{safe}{pred_ext}"
            if not is_symlink_or_reparse_point(cand) and cand.is_file():
                return cand
    elif safe:
        for check_dir in dirs_to_check:
            for ext in (".gif", ".png", ".jpg", ".jpeg", ".webp"):
                cand = check_dir / f"{safe}{ext}"
                if not is_symlink_or_reparse_point(cand) and cand.is_file():
                    return cand
    if url and url_map_by_path and scope_base.is_dir() and not is_symlink_or_reparse_point(scope_base):
        try:
            scope_resolved = scope_base.resolve()
            for p_str, saved_u in url_map_by_path.items():
                if saved_u == url:
                    p = Path(p_str)
                    if p.is_file() and _is_path_within_safe_root(p, scope_resolved):
                        return p
        except Exception:
            pass
    return None


def suggest_non_colliding_stem(out_dir: Path, stem: str, ext: str = "") -> str:
    """為重複檔案建議不衝突的新檔名（例如原檔名_2、原檔名_3）"""
    safe = sanitize_download_title(stem)[:56] or "file"
    norm_ext = (ext if ext.startswith(".") else f".{ext}") if ext else ""
    n = 2
    while True:
        cand_stem = f"{safe}_{n}"
        if norm_ext:
            if not (out_dir / f"{cand_stem}{norm_ext}").is_file():
                return cand_stem
        else:
            if not any((out_dir / f"{cand_stem}{e}").is_file() for e in (".mp4", ".mp3", ".gif", ".png", ".jpg", ".webp")):
                return cand_stem
        n += 1

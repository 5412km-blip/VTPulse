"""
duplicate_guard.py - 檔案重複偵測、全形檔名正規化、時間軸前綴比對與 (複合) 遞增命名模組。
"""

from __future__ import annotations

import re
import urllib.parse
from pathlib import Path
from typing import Optional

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


def find_existing_generic_file(
    out_dir: Path,
    stem: str,
    ext: str,
    url: str = "",
    url_map_by_path: Optional[dict[str, str]] = None,
    range_prefix: str = "",
) -> Optional[Path]:
    """
    檢查目標資料夾內是否已存在「相同名稱＋相同格式（副檔名）＋相同下載時間範圍」的影片／音訊檔：
    - 若檔案格式不同（如 .mp4 vs .mp3）或下載時間範圍不同（如完整版 vs (000100-000230)），不視為重複
    - 若同格式且同範圍，優先依網址／YouTube ID 秒速命中，其次以正規化檔名比對（相容 yt-dlp 全形符號）
    """
    norm_ext = (ext if ext.startswith(".") else f".{ext}").lower()
    want_prefix = _normalize_range_prefix(range_prefix)

    if url and url_map_by_path and out_dir.is_dir():
        try:
            out_resolved = out_dir.resolve()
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
                        and p.parent.resolve() == out_resolved
                        and _extract_range_prefix(p.stem) == want_prefix
                    ):
                        return p
        except Exception:
            pass

    if not stem or not stem.strip() or not out_dir.is_dir():
        return None

    eff_stem = stem if (not want_prefix or stem.startswith(want_prefix)) else f"{want_prefix}{stem}"
    safe = sanitize_download_title(eff_stem)[:76]
    if safe:
        cand = out_dir / f"{safe}{norm_ext}"
        if cand.is_file() and _extract_range_prefix(cand.stem) == want_prefix:
            return cand

    base_stem_only = _RANGE_PREFIX_RE.sub("", stem.strip())
    target_key = _canonical_stem_key(base_stem_only)
    if not target_key:
        return None
    target_key_60 = _canonical_stem_key(base_stem_only[:60])

    for p in out_dir.iterdir():
        if not p.is_file() or p.suffix.lower() != norm_ext:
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
) -> Optional[Path]:
    """檢查目標資料夾內是否已存在相同名稱與格式的圖片／GIF（或同網址先前已下載且仍存在的檔案）"""
    safe = sanitize_download_title(stem)[:60] if stem.strip() else ""
    pred_ext = predict_media_ext(url, webp_action)
    if safe and pred_ext:
        cand = out_dir / f"{safe}{pred_ext}"
        if cand.is_file():
            return cand
    elif safe:
        for ext in (".gif", ".png", ".jpg", ".jpeg", ".webp"):
            cand = out_dir / f"{safe}{ext}"
            if cand.is_file():
                return cand
    if url and url_map_by_path:
        try:
            out_resolved = out_dir.resolve()
            for p_str, saved_u in url_map_by_path.items():
                if saved_u == url:
                    p = Path(p_str)
                    if p.is_file() and p.parent.resolve() == out_resolved:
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

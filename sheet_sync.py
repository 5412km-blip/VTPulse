"""本機 Excel (.xlsx) / CSV 表格與 Google 試算表批次讀取（含儲存格超連結抽取）、下載任務解析與原位時間軸回寫模組"""

from __future__ import annotations

import csv
from i18n import get_language, t, to_canonical_zh, tr_log
import io
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


OFFICIAL_SHEET_TEMPLATE_COPY_URL = (
    "https://docs.google.com/spreadsheets/d/1FiD4LWdRxlclDhR69bvoRrtjI4aFYJPGQ0ulguu6hkw/copy"
)

SYSTEM_SHEET_NAMES: Tuple[str, ...] = (
    "⚙️ Channels",
    "⚙️ 頻道清單",
    "Template",
    "範本",
    "Highlight Review",
    "精華審核清單",
    "ハイライト確認リスト",
    "하이라이트 검토 목록",
)

_SYSTEM_SHEET_NAMES_NORM = frozenset(
    re.sub(r"\s+", " ", s.replace("\ufe0f", "").strip()).lower()
    for s in SYSTEM_SHEET_NAMES
)


def is_system_sheet_name(name: str) -> bool:
    """判斷分頁名稱是否為《For VTPulse use》系統／輔助分頁（自動略過不誤讀）。"""
    raw = str(name or "").strip()
    if not raw:
        return False
    norm = re.sub(r"\s+", " ", raw.replace("\ufe0f", "")).strip().lower()
    if norm in _SYSTEM_SHEET_NAMES_NORM:
        return True
    stripped_gear = norm.lstrip("⚙").strip()
    if stripped_gear in ("channels", "頻道清單"):
        return True
    return False


def open_official_sheet_template_copy(
    *,
    local_only: Optional[bool] = None,
    opener: Optional[Callable[[str], Any]] = None,
) -> Tuple[bool, str]:
    """
    安全開啟官方《For VTPulse use》Google 試算表 /copy 範本連結：
    若已啟用「🔒 僅本機模式」，嚴格攔截外連並回傳四語提示，引導改用本機 .xlsx 範本匯出。
    """
    eff_local_only = (
        bool(local_only) if local_only is not None else False
    ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")
    if eff_local_only:
        return False, t("sheet.template_copy_local_only_blocked")
    fn = opener if opener is not None else webbrowser.open
    fn(OFFICIAL_SHEET_TEMPLATE_COPY_URL)
    return True, t("sheet.template_copy_opened")


_GSHEET_ID_RE = re.compile(r"docs\.google\.com/spreadsheets/d/([A-Za-z0-9_-]+)")
_GSHEET_GID_RE = re.compile(r"[#?&]gid=(\d+)")
_HTTP_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_SINGLE_TS_RE = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})(?::(\d{2}))?(?!\d)")
_SHEET_RANGE_LINE_RE = re.compile(
    r"^\s*(?:(?:#?\d{1,3}[\.\)、\]]|[•・\-\*])\s*)?"
    r"[\[\(【（]?\s*"
    r"(\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)"
    r"\s*(?:-|–|—|~|～|至|\bto\b)\s*"
    r"(\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)"
    r"\s*[\]\)】）]?"
    r"(?:\s*[\|｜:：\-–—]\s*|\s+)?(.*)$",
    re.IGNORECASE,
)
_SHEET_INLINE_RANGE_RE = re.compile(
    r"(\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)"
    r"\s*(?:-|–|—|~|～|至|\bto\b)\s*"
    r"(\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)",
    re.IGNORECASE,
)


def _parse_ts_token_to_sec(token: str) -> Optional[int]:
    """將 HH:MM:SS 或 MM:SS（支援全形冒號）轉為整數秒數。"""
    cleaned = str(token or "").strip().replace("：", ":")
    parts = cleaned.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        m, s = nums
        if m >= 0 and 0 <= s < 60:
            return m * 60 + s
    elif len(nums) == 3:
        h, m, s = nums
        if h >= 0 and 0 <= m < 60 and 0 <= s < 60:
            return h * 3600 + m * 60 + s
    return None


def parse_sheet_timeline_to_clips(
    raw_text: str,
    *,
    default_title: str = "",
    default_summary: str = "",
    child_rows: Optional[Sequence["SheetTaskRow"]] = None,
    ui_language: Optional[str] = None,
) -> List[Any]:
    """
    將表格「時間軸」多行文字（與同網址的「已登記精華」子列）精準還原為 HighlightClip 清單：
    - 支援 HH:MM:SS-HH:MM:SS、MM:SS~MM:SS、全形符號、編號前綴、括號、多語系標題與特殊字元。
    - 若提供 child_rows，會自動以時間區間配對補齊每筆片段的 setup / punchline / reason 摘要。
    - 若 raw_text 為空但 child_rows 非空，則直接由 child_rows 還原。
    """
    from models import HighlightClip, parse_clip_comment_fields

    song_prefixes = ("[歌曲]", "[Song]", "[歌]", "[노래]")

    def _build_clip(s_sec: int, e_sec: int, title_raw: str, summary_raw: str) -> HighlightClip:
        t_clean = str(title_raw or "").strip()
        is_song = False
        if t_clean.startswith("🎵"):
            is_song = True
            t_clean = t_clean.lstrip("🎵").strip()
        for pfx in song_prefixes:
            if t_clean.startswith(pfx):
                is_song = True
                break
        if not t_clean:
            t_clean = str(default_title or "").strip() or f"{_format_hms_clock(s_sec)}-{_format_hms_clock(e_sec)}"
        setup, punchline, reason = parse_clip_comment_fields(summary_raw)
        return HighlightClip(
            is_highlight=True,
            start_time=float(s_sec),
            end_time=float(e_sec),
            title=t_clean,
            reason=reason,
            peak_sec=int((s_sec + e_sec) // 2),
            setup=setup,
            punchline=punchline,
            selected=True,
            clip_type="song" if is_song else "talk",
        )

    # 先索引同網址子列（以 (start_sec, end_sec) 供摘要與標題補齊）
    child_by_span: Dict[Tuple[int, int], "SheetTaskRow"] = {}
    parsed_children: List[Tuple[int, int, str, str]] = []
    for cr in (child_rows or ()):
        cr_rng = str(getattr(cr, "time_range", "") or "").strip()
        m_cr = _SHEET_INLINE_RANGE_RE.search(cr_rng)
        if not m_cr:
            continue
        cs = _parse_ts_token_to_sec(m_cr.group(1))
        ce = _parse_ts_token_to_sec(m_cr.group(2))
        if cs is None or ce is None or ce <= cs:
            continue
        cr_title = str(getattr(cr, "title", "") or "").strip()
        cr_sum = str(getattr(cr, "summary", "") or "").strip()
        child_by_span.setdefault((cs, ce), cr)
        parsed_children.append((cs, ce, cr_title, cr_sum))

    clips: List[HighlightClip] = []
    seen_keys: set[Tuple[int, int, str]] = set()
    lines = [ln.strip() for ln in str(raw_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n") if ln.strip()]

    for ln in lines:
        # 若單行含多個純區間（例如 "00:10-00:40, 02:00-03:15"），逐段拆解
        inline_matches = list(_SHEET_INLINE_RANGE_RE.finditer(ln))
        if len(inline_matches) >= 2:
            leftover = _SHEET_INLINE_RANGE_RE.sub("", ln)
            if not re.sub(r"[\s,;，、；\[\]\(\)（）【】\-–—~～]+", "", leftover):
                for im in inline_matches:
                    s_sec = _parse_ts_token_to_sec(im.group(1))
                    e_sec = _parse_ts_token_to_sec(im.group(2))
                    if s_sec is None or e_sec is None or e_sec <= s_sec:
                        continue
                    cr = child_by_span.get((s_sec, e_sec))
                    t_val = str(cr.title).strip() if (cr and str(cr.title or "").strip()) else ""
                    s_val = str(cr.summary).strip() if (cr and str(cr.summary or "").strip()) else default_summary
                    clip = _build_clip(s_sec, e_sec, t_val, s_val)
                    key = (int(clip.start_time), int(clip.end_time), clip.title)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        clips.append(clip)
                continue

        m = _SHEET_RANGE_LINE_RE.match(ln)
        if not m:
            continue
        s_sec = _parse_ts_token_to_sec(m.group(1))
        e_sec = _parse_ts_token_to_sec(m.group(2))
        if s_sec is None or e_sec is None or e_sec <= s_sec:
            continue
        title_part = str(m.group(3) or "").strip()
        cr = child_by_span.get((s_sec, e_sec))
        if not title_part and cr is not None:
            title_part = str(cr.title or "").strip()
        sum_part = str(cr.summary or "").strip() if cr is not None else default_summary
        clip = _build_clip(s_sec, e_sec, title_part, sum_part)
        key = (int(clip.start_time), int(clip.end_time), clip.title)
        if key not in seen_keys:
            seen_keys.add(key)
            clips.append(clip)

    if not clips and parsed_children:
        for cs, ce, cr_title, cr_sum in parsed_children:
            clip = _build_clip(cs, ce, cr_title, cr_sum)
            key = (int(clip.start_time), int(clip.end_time), clip.title)
            if key not in seen_keys:
                seen_keys.add(key)
                clips.append(clip)

    return clips


@dataclass
class TimelineClassification:
    """表格時間軸欄位的自動分類結果"""
    kind: str  # "empty" | "exact" | "approx_points" | "invalid"
    exact_segments: List[Tuple[Optional[int], Optional[int]]]
    approx_points: List[int]


def extract_approx_timepoints(raw_text: str) -> List[int]:
    """從文字中抽取所有大概時間點（支援 HH:MM:SS 與 MM:SS），去重並依時間排序"""
    txt = (raw_text or "").strip()
    if not txt:
        return []
    pts: List[int] = []
    for m in _SINGLE_TS_RE.finditer(txt):
        a, b, c = int(m.group(1)), int(m.group(2)), m.group(3)
        if c is not None:
            sec = a * 3600 + b * 60 + int(c)
        else:
            sec = a * 60 + b
        if sec >= 0 and sec not in pts:
            pts.append(sec)
    pts.sort()
    return pts


def classify_sheet_timeline(
    raw_text: str,
    parse_multi_fn: Any,
) -> TimelineClassification:
    """
    智慧判別表格「時間軸」欄位內容屬於哪一類：
    - empty: 空白
    - exact: 格式完全正確的標準起訖區間（例 '0030-0100, 02:15-03:00'）
    - approx_points: 只標了大概時間點（例 '15:20 很好笑、1:05:10'）
    - invalid: 純文字備註或格式錯誤
    """
    txt = (raw_text or "").strip()
    if not txt:
        return TimelineClassification("empty", [], [])

    # 1. 嘗試以嚴格標準區間解析（必須含區間符號 '-' 或 '~' 才算標準起訖區間）
    if "-" in txt or "~" in txt or "～" in txt:
        try:
            segs = parse_multi_fn(txt.replace("～", "-"))
            valid = [
                (s, e)
                for s, e in segs
                if (s is not None or e is not None) and (e is None or (s or 0) < e)
            ]
            # 確保每一段都有效、沒有混入壞掉的段落
            if valid and len(valid) == len(segs):
                return TimelineClassification("exact", valid, [])
        except Exception:
            pass

    # 2. 嘗試抽取大概時間點（如 15:20、1:05:30 等）
    pts = extract_approx_timepoints(txt)
    if pts:
        return TimelineClassification("approx_points", [], pts)

    # 3. 其餘視為格式錯誤／純文字備註
    return TimelineClassification("invalid", [], [])

# 彈性四語表頭別名對照（注意順序：複合／特定表頭優先於通用表頭；支援以 [/／|｜] 拆段比對）
_HEADER_SPLIT_RE = re.compile(r"[/／|｜]")

_HEADER_ALIASES: Dict[str, Tuple[str, ...]] = {
    "stream_source": (
        "直播名稱/stream title",
        "直播名稱或網址",
        "直播標題或網址",
        "影片名稱或網址",
        "名稱或網址",
        "標題或網址",
        "stream_or_url",
        "title_or_url",
        "stream_source",
        "stream title or url",
        "配信名またはurl",
        "방송 제목 또는 url",
    ),
    "review_status": (
        "審核狀態",
        "審核",
        "是否保留",
        "決定",
        "review status",
        "review_status",
        "review",
        "確認状態",
        "確認ステータス",
        "검토 상태",
        "검토",
    ),
    "preview_link": (
        "空降預覽連結",
        "預覽連結",
        "空降連結",
        "jump preview link",
        "preview link",
        "preview_link",
        "preview",
        "jump_url",
        "プレビューリンク",
        "ジャンププレビュー",
        "바로가기 미리보기",
        "미리보기 링크",
    ),
    "stream_date": (
        "直播日期/stream date",
        "直播日期",
        "開播日期",
        "影片日期",
        "日期",
        "stream date",
        "stream_date",
        "video date",
        "date",
        "配信日",
        "配信日時",
        "방송 날짜",
        "방송일",
        "날짜",
    ),
    "url": (
        "網址",
        "連結",
        "直播網址",
        "影片網址",
        "來源網址",
        "url",
        "link",
        "video_url",
        "vod_url",
        "動画url",
        "配信url",
        "영상 url",
    ),
    "time_range": (
        "時間軸/timestamps",
        "時間軸（選填）",
        "時間軸(選填)",
        "時間軸",
        "時間區間",
        "時間",
        "時間點",
        "範圍",
        "區間",
        "起訖時間",
        "起迄時間",
        "time range",
        "time_range",
        "timestamps",
        "timestamp",
        "time",
        "range",
        "タイムスタンプ",
        "タイムライン（任意）",
        "タイムライン(任意)",
        "タイムライン",
        "타임스탬프",
        "타임라인 (선택)",
        "타임라인(선택)",
        "타임라인",
    ),
    "title": (
        "直播標題",
        "直播名稱",
        "影片名稱",
        "片名",
        "標題",
        "檔名",
        "精華標題",
        "名稱",
        "自訂檔名",
        "stream title",
        "video title",
        "title",
        "name",
        "filename",
        "配信タイトル",
        "配信名",
        "動画タイトル",
        "방송 제목",
        "방송명",
        "영상 제목",
    ),
    "mode": ("模式", "類型", "動作", "mode", "type", "action", "モード", "모드"),
    "status": ("狀態", "進度", "status", "state", "ステータス", "状態", "상태"),
    "output_file": (
        "輸出檔案",
        "檔案路徑",
        "儲存路徑",
        "路徑",
        "output file",
        "output_file",
        "output",
        "file",
        "出力ファイル",
        "출력 파일",
    ),
    "summary": (
        "摘要",
        "備註",
        "前因爆點",
        "說明",
        "summary",
        "note",
        "notes",
        "reason",
        "要約",
        "요약",
    ),
    "group": (
        "分類（選填）",
        "分類(選填)",
        "分類",
        "群組",
        "主播",
        "頻道",
        "group",
        "category",
        "uploader",
        "分類（任意）",
        "分類(任意)",
        "グループ",
        "분류 (선택)",
        "분류(선택)",
        "분류",
        "그룹",
    ),
}

CORE_EXPORT_HEADERS: List[str] = [
    "狀態",
    "直播名稱或網址",
    "時間軸（選填）",
    "分類（選填）",
]

RESULT_EXPORT_HEADERS: List[str] = [
    "審核狀態",
    "空降預覽連結",
    "摘要",
    "輸出檔案",
]

STANDARD_EXPORT_HEADERS: List[str] = CORE_EXPORT_HEADERS + RESULT_EXPORT_HEADERS

# 官方國際通用範本《For VTPulse use》標準欄位結構（A1 刻意留空給 🔄 Update 按鈕與狀態膠囊）
OFFICIAL_TEMPLATE_CORE_HEADERS: List[str] = [
    "",
    "直播名稱/Stream Title",
    "直播日期/Stream Date",
    "時間軸/Timestamps",
]

OFFICIAL_TEMPLATE_HEADERS: List[str] = OFFICIAL_TEMPLATE_CORE_HEADERS + RESULT_EXPORT_HEADERS

_REVIEW_APPROVED_VALUES = {"保留", "keep", "ok", "通過", "確認", "yes", "y", "true", "1", "核准"}
_REVIEW_SKIPPED_VALUES = {"略過", "跳過", "忽略", "刪除", "skip", "no", "n", "false", "0", "drop", "reject"}
_HYPERLINK_FORMULA_RE = re.compile(
    r'^\s*=\s*HYPERLINK\s*\(\s*"((?:[^"]|"")*)"\s*(?:[,;]\s*"((?:[^"]|"")*)"\s*)?\)\s*$',
    re.IGNORECASE,
)
_HYPERLINK_FORMULA_URL_RE = re.compile(r'=\s*HYPERLINK\s*\(\s*"((?:[^"]|"")*)"', re.IGNORECASE)
_PROTECTED_SOURCE_HEADERS = frozenset(
    h.lower()
    for k in ("stream_source", "url", "title")
    for h in _HEADER_ALIASES[k]
)


def _sanitize_http_url(raw_url: str) -> str:
    """嚴格驗證並正規化外部超連結：僅接受 http:// 與 https://，拒絕控制字元與非 HTTP 協定。"""
    s = str(raw_url or "").strip()
    if not s:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        return ""
    try:
        sp = urllib.parse.urlsplit(s)
    except ValueError:
        return ""
    if sp.scheme.lower() not in ("http", "https") or not sp.hostname:
        return ""
    return s


def _parse_hyperlink_formula(raw_text: str) -> Tuple[str, str]:
    """
    解析 =HYPERLINK("url", "text") / =HYPERLINK("url"; "text") / =HYPERLINK("url") 公式。
    回傳 (safe_http_url, display_text)；若連結非合法 http(s) 協定則 safe_http_url 回傳空字串。
    """
    s = str(raw_text or "").strip()
    if not s:
        return "", ""
    m = _HYPERLINK_FORMULA_RE.match(s)
    if m:
        raw_u = m.group(1).replace('""', '"').strip()
        raw_t = (m.group(2) or "").replace('""', '"').strip()
        return _sanitize_http_url(raw_u), raw_t
    m2 = _HYPERLINK_FORMULA_URL_RE.search(s)
    if m2:
        raw_u = m2.group(1).replace('""', '"').strip()
        return _sanitize_http_url(raw_u), ""
    return "", ""


def _strip_control_chars(text: str) -> str:
    return "".join(ch for ch in str(text or "") if ord(ch) >= 32 and ord(ch) != 127)


def build_stream_hyperlink_formula(video_url: str, title: str) -> str:
    """產生 Google 試算表「直播名稱或網址」儲存格用的安全 =HYPERLINK("url", "title") 公式。"""
    safe_u = _sanitize_http_url(video_url)
    clean_t = _strip_control_chars(title).strip()
    if safe_u and clean_t and clean_t != safe_u:
        esc_u = safe_u.replace('"', '""')
        esc_t = _escape_csv_formula_cell(clean_t).replace('"', '""')
        return f'=HYPERLINK("{esc_u}", "{esc_t}")'
    if safe_u:
        return _escape_csv_formula_cell(safe_u)
    return _escape_csv_formula_cell(clean_t)


def _format_hms_clock(seconds: int) -> str:
    s = max(0, int(seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{sec:02d}"


def build_timestamp_jump_url(video_url: str, start_sec: float) -> str:
    """
    產生平台精準時間點空降網址：
    - YouTube（youtube.com/watch、youtu.be、youtube.com/live）：保留既有參數並寫入／覆蓋 t=<整數秒>s
    - Twitch（twitch.tv/videos/...）：保留既有參數並寫入／覆蓋 t=<時>h<分>m<秒>s
    - 其他平台回傳原網址
    """
    raw = (video_url or "").strip()
    if not raw:
        return ""
    try:
        sec = max(0, int(float(start_sec)))
    except (TypeError, ValueError):
        return raw
    try:
        sp = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw
    if sp.scheme not in ("http", "https") or not sp.hostname:
        return raw
    host = sp.hostname.lower()
    path_low = (sp.path or "").lower()

    if "youtube.com" in host or host == "youtu.be" or host.endswith(".youtu.be"):
        is_yt_video = (
            host == "youtu.be"
            or host.endswith(".youtu.be")
            or path_low.startswith(("/watch", "/live/", "/shorts/"))
        )
        if not is_yt_video:
            return raw
        q_pairs = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(sp.query, keep_blank_values=True)
            if k.lower() not in ("t", "time_continue")
        ]
        q_pairs.append(("t", f"{sec}s"))
        return urllib.parse.urlunsplit((sp.scheme, sp.netloc, sp.path, urllib.parse.urlencode(q_pairs), sp.fragment))

    if "twitch.tv" in host and "/videos/" in path_low:
        h, rem = divmod(sec, 3600)
        m, s = divmod(rem, 60)
        q_pairs = [
            (k, v)
            for k, v in urllib.parse.parse_qsl(sp.query, keep_blank_values=True)
            if k.lower() != "t"
        ]
        q_pairs.append(("t", f"{h}h{m}m{s}s"))
        return urllib.parse.urlunsplit((sp.scheme, sp.netloc, sp.path, urllib.parse.urlencode(q_pairs), sp.fragment))

    return raw


def strip_timestamp_params_from_url(video_url: str) -> str:
    """移除空降連結中的 t / time_continue 查詢參數，還原乾淨原始影片網址。"""
    raw = (video_url or "").strip()
    if not raw:
        return ""
    try:
        sp = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw
    if sp.scheme not in ("http", "https") or not sp.hostname:
        return raw
    q_pairs = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(sp.query, keep_blank_values=True)
        if k.lower() not in ("t", "time_continue")
    ]
    return urllib.parse.urlunsplit((sp.scheme, sp.netloc, sp.path, urllib.parse.urlencode(q_pairs), sp.fragment))


def extract_first_start_sec(time_range: str) -> Optional[int]:
    """從時間軸字串（如 '00:20:34-00:25:10'、'0030-0100' 或 '15:20'）抽取第一個起始秒數。"""
    txt = (time_range or "").strip()
    if not txt:
        return None
    pts = extract_approx_timepoints(txt)
    if pts:
        return int(pts[0])
    # 相容純數字簡寫（如 0030-0100 -> 30 秒）
    m_num = re.search(r"(?<!\d)(\d{3,6})\s*[-~～到至]", txt)
    if m_num:
        digits = m_num.group(1)
        if len(digits) <= 4:
            digits = digits.zfill(4)
            return int(digits[:2]) * 60 + int(digits[2:])
        digits = digits.zfill(6)
        return int(digits[:2]) * 3600 + int(digits[2:4]) * 60 + int(digits[4:])
    return None


def build_preview_hyperlink_formula(video_url: str, time_range: str) -> str:
    """產生 Google 試算表可點擊之 =HYPERLINK("空降網址", "▶ HH:MM:SS 前往預覽") 公式（嚴格防範公式注入與非 HTTP 協定）。"""
    safe_src = _sanitize_http_url(video_url)
    if not safe_src:
        return ""
    start_sec = extract_first_start_sec(time_range)
    if start_sec is None:
        return safe_src
    jump_url = _sanitize_http_url(build_timestamp_jump_url(safe_src, start_sec))
    if not jump_url:
        return ""
    safe_url = jump_url.replace('"', '""')
    from i18n import t as _t
    label = _strip_control_chars(f"▶ {_format_hms_clock(start_sec)} {_t('sheet.jump_preview_lbl')}").replace('"', '""')
    return f'=HYPERLINK("{safe_url}", "{label}")'


def is_review_approved(row: "SheetTaskRow") -> bool:
    from i18n import normalize_sheet_review_code

    rv = (getattr(row, "review_status", "") or "").strip()
    st = (getattr(row, "status", "") or "").strip()
    return (
        rv.lower() in _REVIEW_APPROVED_VALUES
        or st.lower() in _REVIEW_APPROVED_VALUES
        or normalize_sheet_review_code(rv) == "keep"
        or normalize_sheet_review_code(st) == "keep"
    )


def is_review_skipped(row: "SheetTaskRow") -> bool:
    from i18n import normalize_sheet_review_code

    rv = (getattr(row, "review_status", "") or "").strip()
    st = (getattr(row, "status", "") or "").strip()
    return (
        rv.lower() in _REVIEW_SKIPPED_VALUES
        or st.lower() in _REVIEW_SKIPPED_VALUES
        or normalize_sheet_review_code(rv) == "skip"
        or normalize_sheet_review_code(st) == "skip"
    )


def filter_rows_by_review_status(
    rows: Sequence["SheetTaskRow"],
    only_approved: bool = False,
) -> List["SheetTaskRow"]:
    """依審核狀態篩選待執行列：一律跳過「略過」列；若 only_approved=True 則僅保留狀態為「保留」的列。"""
    out: List[SheetTaskRow] = []
    for r in rows:
        if is_review_skipped(r):
            continue
        if only_approved and not is_review_approved(r):
            continue
        out.append(r)
    return out

# 官方國際通用範本《For VTPulse use》四語二合一 Apps Script（單一真相來源；絕不含任何真實 API Key、試算表 ID 或私人密鑰）
SAMPLE_APPS_SCRIPT_WEBHOOK = """// ============================================================================
// VTPulse Official International 2-in-1 Apps Script (zh-TW / en / ja / ko)
// 《For VTPulse use》直播自動補檔 + VTPulse 雙向同步（零 Google Sheets API 申請）
// ============================================================================
// 使用前建議於 Google 試算表「檔案 → 設定 → 時區」確認當地時區，
// 並透過選單圖形介面設定 YT_API_KEY 與 VTP_WEBHOOK_SECRET（存於 PropertiesService，勿將真實金鑰寫死於程式碼）。
var WEBHOOK_SECRET = "";

var OFFICIAL_CORE_HEADERS = ["", "直播名稱/Stream Title", "直播日期/Stream Date", "時間軸/Timestamps"];
var CORE_HEADERS = ["狀態", "直播名稱或網址", "時間軸（選填）", "分類（選填）"];
var RESULT_HEADERS = ["審核狀態", "空降預覽連結", "摘要", "輸出檔案"];
var ALL_HEADERS = CORE_HEADERS.concat(RESULT_HEADERS);

var SYSTEM_SHEET_NAMES = [
  "⚙️ Channels",
  "⚙️ 頻道清單",
  "Template",
  "範本",
  "Highlight Review",
  "精華審核清單",
  "ハイライト確認リスト",
  "하이라이트 검토 목록"
];

var VTP_I18N = {
  "zh-TW": {
    menu_fetch: "📺 直播自動補檔",
    menu_sync: "⚡ VTPulse 同步",
    menu_lang: "🌐 Language / 語言",
    item_set_yt_key: "🔑 設定 YouTube API Key",
    item_add_streamer: "➕ 新增主播分頁（複製範本）",
    item_update_cur: "🔄 更新目前分頁直播",
    item_update_all: "🔄 更新全部主播分頁",
    item_toggle_trigger: "⏰ 切換每 4 小時自動補檔排程",
    item_set_secret: "🔐 設定 Webhook 密鑰",
    item_init_sheet: "✨ 初始化 VTPulse 表頭並摺疊結果欄",
    item_deploy_guide: "📘 3 步部署教學（含時區提醒）",
    lang_auto: "自動偵測 (Auto)",
    prompt_yt_key_title: "設定 YouTube Data API v3 金鑰",
    prompt_yt_key_body: "請輸入您的 YouTube API Key（將安全儲存於 PropertiesService，留空則維持不變）：",
    prompt_secret_title: "設定 VTPulse Webhook 密鑰",
    prompt_secret_body: "請輸入自訂共享密鑰（須與 VTPulse 表格批次中的「密鑰」欄一致）：",
    prompt_streamer_title: "新增主播分頁",
    prompt_streamer_body: "請輸入新分頁名稱（將自動複製 Template / 範本）：",
    saved_ok: "已安全儲存至指令碼屬性（PropertiesService）。",
    err_secret: "Webhook 密鑰驗證失敗，請確認 VTPulse 表格批次中的「密鑰」欄位與 Apps Script 一致。",
    err_no_yt_key: "尚未設定 YT_API_KEY，請先點選「📺 直播自動補檔 → 🔑 設定 YouTube API Key」。",
    err_system_sheet: "此分頁為系統分頁，已自動略過不執行補檔。",
    err_sheet_not_found: "找不到目標工作表。",
    err_lock_busy: "試算表目前正在寫入中，請稍候再試。",
    err_invalid_payload: "無效的 JSON 請求內容。",
    trigger_on: "已開啟每 4 小時自動補檔排程（runUpdateAll）。",
    trigger_off: "已關閉自動補檔排程。",
    deploy_title: "VTPulse 3 步部署教學",
    deploy_body: "1. 先於試算表「檔案 → 設定 → 時區」確認當地時區，並透過選單設定 Webhook 密鑰。\\n2. 點「部署 → 新增部署作業 → 網頁應用程式」（執行身分：我；誰可以存取：所有人）。\\n3. 複製 /exec 網址貼入 VTPulse「表格批次」並點擊「🔌 測試連線」驗證即可！\\n（更新程式碼時請選「管理部署作業 → 編輯 → 新版本 → 部署」）",
    review_sheet_name: "精華審核清單",
    lang_switched: "介面語言已切換為繁體中文，重新整理試算表後套用。"
  },
  "en": {
    menu_fetch: "📺 Live Auto-Fetch",
    menu_sync: "⚡ VTPulse Sync",
    menu_lang: "🌐 Language / 語言",
    item_set_yt_key: "🔑 Set YouTube API Key",
    item_add_streamer: "➕ Add Streamer Tab (Copy Template)",
    item_update_cur: "🔄 Update Current Sheet",
    item_update_all: "🔄 Update All Streamer Sheets",
    item_toggle_trigger: "⏰ Toggle 4-Hour Auto-Fetch Schedule",
    item_set_secret: "🔐 Set Webhook Secret",
    item_init_sheet: "✨ Initialize VTPulse Headers & Hide Results",
    item_deploy_guide: "📘 3-Step Deploy Guide & Timezone Tip",
    lang_auto: "Auto-Detect",
    prompt_yt_key_title: "Set YouTube Data API v3 Key",
    prompt_yt_key_body: "Enter your YouTube API Key (stored safely in PropertiesService):",
    prompt_secret_title: "Set VTPulse Webhook Secret",
    prompt_secret_body: "Enter a custom shared secret (must match the Secret field in VTPulse):",
    prompt_streamer_title: "Add Streamer Sheet",
    prompt_streamer_body: "Enter the new tab name (copies Template automatically):",
    saved_ok: "Saved securely to Script Properties (PropertiesService).",
    err_secret: "Webhook secret verification failed. Please match the Secret field in VTPulse.",
    err_no_yt_key: "YT_API_KEY is not set. Use Live Auto-Fetch -> Set YouTube API Key first.",
    err_system_sheet: "This is a system tab and was skipped automatically.",
    err_sheet_not_found: "Target worksheet not found.",
    err_lock_busy: "Sheet is busy writing; please retry shortly.",
    err_invalid_payload: "Invalid JSON request payload.",
    trigger_on: "4-hour auto-fetch schedule enabled (runUpdateAll).",
    trigger_off: "Auto-fetch schedule disabled.",
    deploy_title: "VTPulse 3-Step Deploy Guide",
    deploy_body: "1. Check File -> Settings -> Time zone for local dates, and set your Webhook Secret via menu.\\n2. Click Deploy -> New deployment -> Web app (Execute as: Me; Who has access: Anyone).\\n3. Paste the /exec URL into VTPulse Sheet Batch and click Test Connection.\\n(After code updates, use Deploy -> Manage deployments -> Edit -> New version -> Deploy.)",
    review_sheet_name: "Highlight Review",
    lang_switched: "Language switched to English. Reload the spreadsheet to refresh menus."
  },
  "ja": {
    menu_fetch: "📺 配信自動取得",
    menu_sync: "⚡ VTPulse 同期",
    menu_lang: "🌐 Language / 言語",
    item_set_yt_key: "🔑 YouTube API キー設定",
    item_add_streamer: "➕ 配信者シート追加（テンプレート複製）",
    item_update_cur: "🔄 現在のシートを更新",
    item_update_all: "🔄 全配信者シートを更新",
    item_toggle_trigger: "⏰ 4時間ごとの自動更新を切替",
    item_set_secret: "🔐 Webhook シークレット設定",
    item_init_sheet: "✨ VTPulse ヘッダー初期化・結果列を隠す",
    item_deploy_guide: "📘 3ステップ導入ガイド（タイムゾーン注意）",
    lang_auto: "自動検出 (Auto)",
    prompt_yt_key_title: "YouTube Data API v3 キー設定",
    prompt_yt_key_body: "YouTube API キーを入力してください（PropertiesService に安全に保存されます）：",
    prompt_secret_title: "VTPulse Webhook シークレット設定",
    prompt_secret_body: "任意の共有シークレットを入力してください（VTPulse のシークレット欄と一致）：",
    prompt_streamer_title: "配信者シート追加",
    prompt_streamer_body: "新しいシート名を入力してください（Template を複製します）：",
    saved_ok: "PropertiesService に安全に保存しました。",
    err_secret: "Webhook シークレットの認証に失敗しました。VTPulse の設定を確認してください。",
    err_no_yt_key: "YT_API_KEY が未設定です。先にメニューから API キーを設定してください。",
    err_system_sheet: "システム用シートのため自動的にスキップしました。",
    err_sheet_not_found: "対象のシートが見つかりません。",
    err_lock_busy: "書き込み処理中のため、少し待ってから再試行してください。",
    err_invalid_payload: "JSON リクエストの形式が不正です。",
    trigger_on: "4時間ごとの自動更新トリガーを有効にしました（runUpdateAll）。",
    trigger_off: "自動更新トリガーを無効にしました。",
    deploy_title: "VTPulse 3ステップ導入ガイド",
    deploy_body: "1. 「ファイル → 設定 → タイムゾーン」を現地時刻に設定し、メニューから Webhook シークレットを設定します。\\n2. 「デプロイ → 新しいデプロイ → ウェブアプリ」（実行：自分、アクセス：全員）で公開します。\\n3. 発行された /exec URL を VTPulse に貼り付け「接続テスト」で確認します。\\n（更新時は「デプロイを管理 → 編集 → 新バージョン → デプロイ」）",
    review_sheet_name: "ハイライト確認リスト",
    lang_switched: "表示言語を日本語に切り替えました。スプレッドシートを再読み込みしてください。"
  },
  "ko": {
    menu_fetch: "📺 방송 자동 수집",
    menu_sync: "⚡ VTPulse 동기화",
    menu_lang: "🌐 Language / 언어",
    item_set_yt_key: "🔑 YouTube API 키 설정",
    item_add_streamer: "➕ 방송인 시트 추가 (템플릿 복사)",
    item_update_cur: "🔄 현재 시트 업데이트",
    item_update_all: "🔄 전체 방송인 시트 업데이트",
    item_toggle_trigger: "⏰ 4시간 자동 수집 스케줄 전환",
    item_set_secret: "🔐 Webhook 시크릿 설정",
    item_init_sheet: "✨ VTPulse 헤더 초기화 및 결과 열 숨기기",
    item_deploy_guide: "📘 3단계 배포 안내 (시간대 확인)",
    lang_auto: "자동 감지 (Auto)",
    prompt_yt_key_title: "YouTube Data API v3 키 설정",
    prompt_yt_key_body: "YouTube API 키를 입력하세요 (PropertiesService에 안전하게 저장됩니다):",
    prompt_secret_title: "VTPulse Webhook 시크릿 설정",
    prompt_secret_body: "공유 시크릿을 입력하세요 (VTPulse 시크릿 칸과 동일해야 합니다):",
    prompt_streamer_title: "방송인 시트 추가",
    prompt_streamer_body: "새 시트 이름을 입력하세요 (Template을 자동 복사합니다):",
    saved_ok: "PropertiesService에 안전하게 저장되었습니다.",
    err_secret: "Webhook 시크릿 인증에 실패했습니다. VTPulse 시크릿 설정을 확인하세요.",
    err_no_yt_key: "YT_API_KEY가 설정되지 않았습니다. 메뉴에서 먼저 API 키를 설정하세요.",
    err_system_sheet: "시스템 시트이므로 자동으로 건너뛰었습니다.",
    err_sheet_not_found: "대상 워크시트를 찾을 수 없습니다.",
    err_lock_busy: "시트가 쓰기 작업 중입니다. 잠시 후 다시 시도하세요.",
    err_invalid_payload: "유효하지 않은 JSON 요청입니다.",
    trigger_on: "4시간 자동 수집 트리거가 활성화되었습니다 (runUpdateAll).",
    trigger_off: "자동 수집 트리거가 비활성화되었습니다.",
    deploy_title: "VTPulse 3단계 배포 안내",
    deploy_body: "1. '파일 -> 설정 -> 시간대'에서 현지 시간대를 확인하고 메뉴에서 Webhook 시크릿을 설정하세요.\\n2. '배포 -> 새 배포 -> 웹 앱' (실행 주체: 나, 액세스 권한: 모든 사용자)으로 배포하세요.\\n3. 생성된 /exec URL을 VTPulse에 붙여넣고 연결 테스트로 확인하세요.\\n(코드 수정 후에는 '배포 관리 -> 수정 -> 새 버전 -> 배포'를 선택하세요.)",
    review_sheet_name: "하이라이트 검토 목록",
    lang_switched: "언어가 한국어로 변경되었습니다. 스프레드시트를 새로고침해 주세요."
  }
};

var HEADER_ALIAS_GROUPS = {
  "狀態": ["狀態", "進度", "status", "state", "ステータス", "状態", "상태"],
  "直播名稱或網址": [
    "直播名稱/stream title", "直播名稱或網址", "直播標題或網址", "影片名稱或網址",
    "直播名稱", "直播標題", "標題", "網址", "連結",
    "stream title", "video title", "title", "url", "link",
    "配信タイトル", "配信名", "방송 제목", "방송명"
  ],
  "直播日期/Stream Date": [
    "直播日期/stream date", "直播日期", "開播日期", "日期",
    "stream date", "stream_date", "date", "配信日", "방송 날짜", "방송일"
  ],
  "時間軸（選填）": [
    "時間軸/timestamps", "時間軸（選填）", "時間軸(選填)", "時間軸", "時間區間", "時間", "時間點",
    "timestamps", "timestamp", "time range", "time_range", "range",
    "タイムスタンプ", "タイムライン", "타임스탬프", "타임라인"
  ],
  "分類（選填）": [
    "分類（選填）", "分類(選填)", "分類", "群組", "主播", "頻道",
    "group", "category", "グループ", "분류", "그룹"
  ],
  "審核狀態": ["審核狀態", "審核", "是否保留", "review", "review_status", "review status", "確認状態", "검토 상태"],
  "空降預覽連結": ["空降預覽連結", "預覽連結", "空降連結", "preview", "preview_link", "jump_url", "プレビューリンク", "바로가기 미리보기"],
  "摘要": ["摘要", "前因爆點", "說明", "summary", "reason", "要約", "요약"],
  "輸出檔案": ["輸出檔案", "檔案路徑", "儲存路徑", "output", "output_file", "output file", "出力ファイル", "출력 파일"]
};

function _normalizeLangCode(raw) {
  var s = String(raw || "").trim().toLowerCase().replace(/_/g, "-");
  if (!s) return "";
  if (s.indexOf("zh") === 0) return "zh-TW";
  if (s.indexOf("ja") === 0) return "ja";
  if (s.indexOf("ko") === 0) return "ko";
  if (s.indexOf("en") === 0) return "en";
  return "";
}

function _detectUiLang(overrideLang) {
  var ov = _normalizeLangCode(overrideLang);
  if (ov) return ov;
  try {
    var savedUser = PropertiesService.getUserProperties().getProperty("VTP_UI_LANG");
    var normU = _normalizeLangCode(savedUser);
    if (normU) return normU;
  } catch (_e1) {}
  try {
    var savedScript = PropertiesService.getScriptProperties().getProperty("VTP_UI_LANG");
    var normS = _normalizeLangCode(savedScript);
    if (normS) return normS;
  } catch (_e2) {}
  try {
    var activeLoc = _normalizeLangCode(Session.getActiveUserLocale());
    if (activeLoc) return activeLoc;
  } catch (_e3) {}
  try {
    var ss = SpreadsheetApp.getActiveSpreadsheet();
    if (ss) {
      var ssLoc = _normalizeLangCode(ss.getSpreadsheetLocale());
      if (ssLoc) return ssLoc;
    }
  } catch (_e4) {}
  return "en";
}

function _tr(key, overrideLang) {
  var lang = _detectUiLang(overrideLang);
  var dict = VTP_I18N[lang] || VTP_I18N["en"];
  return dict[key] || VTP_I18N["en"][key] || key;
}

function _getConfiguredSecret() {
  if (WEBHOOK_SECRET && String(WEBHOOK_SECRET).trim()) {
    return String(WEBHOOK_SECRET).trim();
  }
  try {
    var p = PropertiesService.getScriptProperties().getProperty("VTP_WEBHOOK_SECRET");
    return String(p || "").trim();
  } catch (_e) {
    return "";
  }
}

function _isSystemSheetName(name) {
  var s = String(name || "").replace(/\\ufe0f/g, "").replace(/\\s+/g, " ").trim().toLowerCase();
  if (!s) return true;
  for (var i = 0; i < SYSTEM_SHEET_NAMES.length; i++) {
    var ref = String(SYSTEM_SHEET_NAMES[i]).replace(/\\ufe0f/g, "").replace(/\\s+/g, " ").trim().toLowerCase();
    if (s === ref) return true;
  }
  var noGear = s.replace(/^⚙+\\s*/, "");
  return noGear === "channels" || noGear === "頻道清單";
}

function _isSafeHttpUrl(url) {
  var u = String(url || "").trim();
  if (!u || /[\\x00-\\x1f\\x7f]/.test(u)) return false;
  return /^https?:\\/\\/[^\\s"'<>]+$/i.test(u);
}

function _extractHyperlinkFormulaUrl(formula) {
  var f = String(formula || "").trim();
  if (!f) return "";
  var m = f.match(/^\\s*=\\s*HYPERLINK\\s*\\(\\s*"((?:[^"]|"")*)"/i);
  if (!m) return "";
  var url = m[1].replace(/""/g, '"').trim();
  return _isSafeHttpUrl(url) ? url : "";
}

function _sanitizeCellValue(val) {
  if (val === null || val === undefined) return "";
  if (typeof val !== "string") return val;
  var s = val;
  if (!s) return "";
  var trimmed = s.replace(/^[ \\t\\r\\n]+/, "");
  if (!trimmed) return s;
  var hlMatch = trimmed.match(/^=\\s*HYPERLINK\\s*\\(\\s*"((?:[^"]|"")*)"(?:\\s*[,;]\\s*"((?:[^"]|"")*)")?\\s*\\)$/i);
  if (hlMatch) {
    var rawUrl = hlMatch[1].replace(/""/g, '"').trim();
    if (_isSafeHttpUrl(rawUrl)) {
      var escUrl = rawUrl.replace(/"/g, '""');
      var rawLbl = hlMatch[2] !== undefined ? hlMatch[2].replace(/""/g, '"').replace(/[\\x00-\\x1f\\x7f]/g, "") : rawUrl;
      var escLbl = rawLbl.replace(/"/g, '""');
      return '=HYPERLINK("' + escUrl + '", "' + escLbl + '")';
    }
    return "'" + s;
  }
  var first = trimmed.charAt(0);
  if (s.charAt(0) === "\\t" || s.charAt(0) === "\\r" || s.charAt(0) === "\\n" || first === "=" || first === "+" || first === "-" || first === "@") {
    return "'" + s;
  }
  return s;
}

function _extractCellLink(richCell, formula) {
  if (richCell) {
    var direct = richCell.getLinkUrl();
    if (_isSafeHttpUrl(direct)) return direct.trim();
    var runs = richCell.getRuns();
    for (var j = 0; j < runs.length; j++) {
      var ru = runs[j].getLinkUrl();
      if (_isSafeHttpUrl(ru)) return ru.trim();
    }
  }
  return _extractHyperlinkFormulaUrl(formula);
}

function _splitHeaderParts(headerText) {
  var raw = String(headerText || "").trim();
  if (!raw) return [];
  var segs = raw.split(/[\\/／|｜]/);
  var out = [raw.toLowerCase()];
  for (var i = 0; i < segs.length; i++) {
    var p = String(segs[i] || "").trim().toLowerCase();
    if (p && out.indexOf(p) === -1) out.push(p);
  }
  return out;
}

function _isProtectedSourceHeader(headerText) {
  var parts = _splitHeaderParts(headerText);
  if (parts.length === 0) return false;
  var protectedList = HEADER_ALIAS_GROUPS["直播名稱或網址"];
  for (var p = 0; p < parts.length; p++) {
    for (var i = 0; i < protectedList.length; i++) {
      if (parts[p] === protectedList[i].toLowerCase()) return true;
    }
  }
  return false;
}

function _findHeaderColIndex(headerRow, targetHeader, aliases) {
  var cands = [];
  if (targetHeader) cands.push(String(targetHeader).trim().toLowerCase());
  var grp = HEADER_ALIAS_GROUPS[targetHeader] || [];
  for (var g = 0; g < grp.length; g++) cands.push(String(grp[g]).trim().toLowerCase());
  if (aliases && aliases.length) {
    for (var a = 0; a < aliases.length; a++) cands.push(String(aliases[a]).trim().toLowerCase());
  }
  // A1 留空保護：若目標為狀態欄、第 1 欄（A1）留空且第 2 欄為直播名稱欄，直接對回 A 欄（不往最右邊亂加狀態欄）
  if (cands.indexOf("狀態") !== -1 || cands.indexOf("status") !== -1) {
    if (headerRow.length >= 2 && !String(headerRow[0] || "").trim() && _isProtectedSourceHeader(headerRow[1])) {
      return 1;
    }
  }
  for (var c = 0; c < headerRow.length; c++) {
    var parts = _splitHeaderParts(headerRow[c]);
    if (parts.length === 0) continue;
    for (var p = 0; p < parts.length; p++) {
      for (var k = 0; k < cands.length; k++) {
        if (parts[p] === cands[k]) return c + 1;
      }
    }
  }
  for (var c2 = 0; c2 < headerRow.length; c2++) {
    var h2 = String(headerRow[c2] || "").trim().toLowerCase();
    if (!h2) continue;
    for (var k2 = 0; k2 < cands.length; k2++) {
      if (cands[k2] && h2.indexOf(cands[k2]) !== -1) return c2 + 1;
    }
  }
  return 0;
}

function _detectColumnsMap(headerRow) {
  return {
    status: _findHeaderColIndex(headerRow, "狀態", null),
    title: _findHeaderColIndex(headerRow, "直播名稱或網址", null),
    stream_date: _findHeaderColIndex(headerRow, "直播日期/Stream Date", null),
    time_range: _findHeaderColIndex(headerRow, "時間軸（選填）", null),
    review_status: _findHeaderColIndex(headerRow, "審核狀態", null),
    preview_link: _findHeaderColIndex(headerRow, "空降預覽連結", null),
    summary: _findHeaderColIndex(headerRow, "摘要", null),
    output_file: _findHeaderColIndex(headerRow, "輸出檔案", null)
  };
}

function _extractVideoIdFromUrl(url) {
  var u = String(url || "").trim();
  if (!u) return "";
  var mYt = u.match(/(?:youtube\\.com\\/(?:watch\\?[^#]*v=|live\\/|shorts\\/)|youtu\\.be\\/)([A-Za-z0-9_-]{11})/i);
  if (mYt) return "yt:" + mYt[1].toLowerCase();
  var mTw = u.match(/twitch\\.tv\\/videos\\/(\\d+)/i);
  if (mTw) return "twitch:" + mTw[1];
  return u.replace(/[?&](?:t|time_continue|si)=[^&#]*/gi, "").replace(/\\/+$/, "").toLowerCase();
}

function _normalizeDateStr(raw) {
  var s = String(raw || "").trim();
  if (!s) return "";
  var m = s.match(/^(\\d{4})[\\/\\-.](\\d{1,2})[\\/\\-.](\\d{1,2})/);
  if (m) {
    var mm = ("0" + m[2]).slice(-2);
    var dd = ("0" + m[3]).slice(-2);
    return m[1] + "-" + mm + "-" + dd;
  }
  return s.toLowerCase();
}

function _hideResultColumns(sheet, startCol, numCols) {
  if (numCols <= 0 || startCol <= 1) return;
  try {
    sheet.getRange(1, startCol, 1, numCols).shiftColumnGroupDepth(1);
    sheet.collapseAllColumnGroups();
  } catch (_err) {}
  try {
    sheet.hideColumns(startCol, numCols);
  } catch (_err2) {}
}

function _selectTargetSheet(ss, targetName, targetGid) {
  if (targetName) {
    var byName = ss.getSheetByName(targetName);
    if (byName) return byName;
  }
  if (targetGid) {
    var allByGid = ss.getSheets();
    for (var i = 0; i < allByGid.length; i++) {
      if (String(allByGid[i].getSheetId()) === targetGid) return allByGid[i];
    }
  }
  var active = ss.getActiveSheet();
  if (active && !_isSystemSheetName(active.getName())) return active;
  var sheets = ss.getSheets();
  for (var j = 0; j < sheets.length; j++) {
    if (!_isSystemSheetName(sheets[j].getName())) return sheets[j];
  }
  return active || sheets[0];
}

// ============================================================================
// 單一 onOpen()：整合兩組選單（📺 直播自動補檔 ＋ ⚡ VTPulse 同步）
// ============================================================================
function onOpen() {
  try {
    var ui = SpreadsheetApp.getUi();
    ui.createMenu(_tr("menu_fetch"))
      .addItem(_tr("item_set_yt_key"), "setupYouTubeApiKey")
      .addItem(_tr("item_add_streamer"), "addStreamerSheet")
      .addSeparator()
      .addItem(_tr("item_update_cur"), "updateCurrentSheet")
      .addItem(_tr("item_update_all"), "runUpdateAll")
      .addSeparator()
      .addItem(_tr("item_toggle_trigger"), "toggleAutoFetchTrigger")
      .addToUi();

    var langSub = ui.createMenu(_tr("menu_lang"))
      .addItem(_tr("lang_auto"), "setLangAuto")
      .addItem("繁體中文 (zh-TW)", "setLangZhTW")
      .addItem("English (en)", "setLangEn")
      .addItem("日本語 (ja)", "setLangJa")
      .addItem("한국어 (ko)", "setLangKo");

    ui.createMenu(_tr("menu_sync"))
      .addItem(_tr("item_set_secret"), "setupWebhookSecret")
      .addItem(_tr("item_init_sheet"), "initVTPulseSheet")
      .addItem(_tr("item_deploy_guide"), "showDeployGuide")
      .addSeparator()
      .addSubMenu(langSub)
      .addToUi();
  } catch (_e) {}
}

function _setUiLang(code) {
  var props = PropertiesService.getUserProperties();
  if (!code) {
    props.deleteProperty("VTP_UI_LANG");
    PropertiesService.getScriptProperties().deleteProperty("VTP_UI_LANG");
  } else {
    props.setProperty("VTP_UI_LANG", code);
    PropertiesService.getScriptProperties().setProperty("VTP_UI_LANG", code);
  }
  onOpen();
  try {
    SpreadsheetApp.getActiveSpreadsheet().toast(_tr("lang_switched", code), "VTPulse", 4);
  } catch (_e) {}
}

function setLangAuto() { _setUiLang(""); }
function setLangZhTW() { _setUiLang("zh-TW"); }
function setLangEn() { _setUiLang("en"); }
function setLangJa() { _setUiLang("ja"); }
function setLangKo() { _setUiLang("ko"); }

function setupYouTubeApiKey() {
  var ui = SpreadsheetApp.getUi();
  var res = ui.prompt(_tr("prompt_yt_key_title"), _tr("prompt_yt_key_body"), ui.ButtonSet.OK_CANCEL);
  if (res.getSelectedButton() === ui.Button.OK) {
    var val = String(res.getResponseText() || "").trim();
    if (val) {
      PropertiesService.getScriptProperties().setProperty("YT_API_KEY", val);
      ui.alert(_tr("saved_ok"));
    }
  }
}

function setupWebhookSecret() {
  var ui = SpreadsheetApp.getUi();
  var res = ui.prompt(_tr("prompt_secret_title"), _tr("prompt_secret_body"), ui.ButtonSet.OK_CANCEL);
  if (res.getSelectedButton() === ui.Button.OK) {
    var val = String(res.getResponseText() || "").trim();
    PropertiesService.getScriptProperties().setProperty("VTP_WEBHOOK_SECRET", val);
    ui.alert(_tr("saved_ok"));
  }
}

function showDeployGuide() {
  var ui = SpreadsheetApp.getUi();
  ui.alert(_tr("deploy_title"), _tr("deploy_body"), ui.ButtonSet.OK);
}

function addStreamerSheet() {
  var ui = SpreadsheetApp.getUi();
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  var res = ui.prompt(_tr("prompt_streamer_title"), _tr("prompt_streamer_body"), ui.ButtonSet.OK_CANCEL);
  if (res.getSelectedButton() !== ui.Button.OK) return;
  var name = String(res.getResponseText() || "").trim();
  if (!name) return;
  var tpl = ss.getSheetByName("Template") || ss.getSheetByName("範本");
  var newSheet = tpl ? tpl.copyTo(ss).setName(name) : ss.insertSheet(name);
  ss.setActiveSheet(newSheet);
  if (!tpl) initVTPulseSheet();
}

function _fetchChannelLatestStreams(sheet, channelId, apiKey, tz) {
  if (!channelId || !apiKey) return 0;
  var uploadsId = channelId.indexOf("UC") === 0 ? ("UU" + channelId.slice(2)) : channelId;
  var url = "https://www.googleapis.com/youtube/v3/playlistItems?part=snippet&maxResults=15&playlistId="
    + encodeURIComponent(uploadsId) + "&key=" + encodeURIComponent(apiKey);
  var resp = UrlFetchApp.fetch(url, { muteHttpExceptions: true });
  if (resp.getResponseCode() !== 200) return 0;
  var data = JSON.parse(resp.getContentText());
  var items = data.items || [];
  var lastRow = Math.max(sheet.getLastRow(), 1);
  var lastCol = Math.max(sheet.getLastColumn(), 4);
  var headerRow = sheet.getRange(1, 1, 1, lastCol).getDisplayValues()[0];
  var cols = _detectColumnsMap(headerRow);
  var titleCol = cols.title > 0 ? cols.title : 2;
  var dateCol = cols.stream_date > 0 ? cols.stream_date : 3;
  var timeCol = cols.time_range > 0 ? cols.time_range : 4;
  var existingIds = {};
  if (lastRow > 1) {
    var existingRich = sheet.getRange(2, titleCol, lastRow - 1, 1).getRichTextValues();
    var existingFormulas = sheet.getRange(2, titleCol, lastRow - 1, 1).getFormulas();
    for (var r = 0; r < existingRich.length; r++) {
      var lk = _extractCellLink(existingRich[r][0], existingFormulas[r][0]);
      var vid = _extractVideoIdFromUrl(lk);
      if (vid) existingIds[vid] = true;
    }
  }
  var added = 0;
  for (var i = items.length - 1; i >= 0; i--) {
    var sn = items[i].snippet || {};
    var vidId = (sn.resourceId && sn.resourceId.videoId) ? String(sn.resourceId.videoId) : "";
    if (!vidId || existingIds["yt:" + vidId.toLowerCase()]) continue;
    var vUrl = "https://www.youtube.com/watch?v=" + vidId;
    var vTitle = String(sn.title || vUrl);
    var pubAt = sn.publishedAt ? new Date(sn.publishedAt) : new Date();
    var localDate = Utilities.formatDate(pubAt, tz, "yyyy-MM-dd");
    var nextRow = Math.max(sheet.getLastRow(), 1) + 1;
    var richTitle = SpreadsheetApp.newRichTextValue().setText(vTitle).setLinkUrl(vUrl).build();
    sheet.getRange(nextRow, titleCol).setRichTextValue(richTitle);
    if (dateCol > 0) sheet.getRange(nextRow, dateCol).setValue(localDate);
    if (timeCol > 0) sheet.getRange(nextRow, timeCol).setWrap(true);
    existingIds["yt:" + vidId.toLowerCase()] = true;
    added++;
  }
  return added;
}

function _lookupChannelIdForSheet(ss, sheetName) {
  var cfg = ss.getSheetByName("⚙️ Channels") || ss.getSheetByName("⚙️ 頻道清單");
  if (!cfg || cfg.getLastRow() < 2) return "";
  var vals = cfg.getDataRange().getDisplayValues();
  for (var i = 1; i < vals.length; i++) {
    if (String(vals[i][0] || "").trim() === sheetName) {
      return String(vals[i][1] || "").trim();
    }
  }
  return "";
}

function updateCurrentSheet() {
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  var sheet = ss.getActiveSheet();
  if (_isSystemSheetName(sheet.getName())) {
    ss.toast(_tr("err_system_sheet"), "VTPulse", 4);
    return;
  }
  var apiKey = String(PropertiesService.getScriptProperties().getProperty("YT_API_KEY") || "").trim();
  if (!apiKey) {
    SpreadsheetApp.getUi().alert(_tr("err_no_yt_key"));
    return;
  }
  var tz = ss.getSpreadsheetTimeZone();
  var chId = _lookupChannelIdForSheet(ss, sheet.getName());
  if (chId) _fetchChannelLatestStreams(sheet, chId, apiKey, tz);
}

function runUpdateAll() {
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  var apiKey = String(PropertiesService.getScriptProperties().getProperty("YT_API_KEY") || "").trim();
  if (!apiKey) return;
  var tz = ss.getSpreadsheetTimeZone();
  var sheets = ss.getSheets();
  for (var i = 0; i < sheets.length; i++) {
    var sh = sheets[i];
    if (_isSystemSheetName(sh.getName())) continue;
    var chId = _lookupChannelIdForSheet(ss, sh.getName());
    if (chId) _fetchChannelLatestStreams(sh, chId, apiKey, tz);
  }
}

function toggleAutoFetchTrigger() {
  var triggers = ScriptApp.getProjectTriggers();
  var removed = false;
  for (var i = 0; i < triggers.length; i++) {
    if (triggers[i].getHandlerFunction() === "runUpdateAll") {
      ScriptApp.deleteTrigger(triggers[i]);
      removed = true;
    }
  }
  if (removed) {
    SpreadsheetApp.getActiveSpreadsheet().toast(_tr("trigger_off"), "VTPulse", 4);
  } else {
    ScriptApp.newTrigger("runUpdateAll").timeBased().everyHours(4).create();
    SpreadsheetApp.getActiveSpreadsheet().toast(_tr("trigger_on"), "VTPulse", 4);
  }
}

function initVTPulseSheet() {
  var sheet = SpreadsheetApp.getActiveSpreadsheet().getActiveSheet();
  if (sheet.getLastRow() === 0) {
    var initHeaders = OFFICIAL_CORE_HEADERS.concat(RESULT_HEADERS);
    sheet.getRange(1, 1, 1, initHeaders.length).setValues([initHeaders]);
    sheet.setFrozenRows(1);
    sheet.getRange(2, 4, Math.max(sheet.getMaxRows() - 1, 1), 1).setWrap(true);
    _hideResultColumns(sheet, OFFICIAL_CORE_HEADERS.length + 1, RESULT_HEADERS.length);
    return;
  }
  var lastCol = Math.max(sheet.getLastColumn(), 1);
  var headerRow = sheet.getRange(1, 1, 1, lastCol).getDisplayValues()[0];
  var firstAddedCol = 0;
  var addedCount = 0;
  for (var i = 0; i < RESULT_HEADERS.length; i++) {
    var rh = RESULT_HEADERS[i];
    if (_findHeaderColIndex(headerRow, rh, null) === 0) {
      lastCol += 1;
      sheet.getRange(1, lastCol).setValue(rh);
      headerRow.push(rh);
      if (firstAddedCol === 0) firstAddedCol = lastCol;
      addedCount += 1;
    }
  }
  sheet.setFrozenRows(1);
  var tlCol = _findHeaderColIndex(headerRow, "時間軸（選填）", null);
  if (tlCol > 0 && sheet.getMaxRows() > 1) {
    sheet.getRange(2, tlCol, sheet.getMaxRows() - 1, 1).setWrap(true);
  }
  if (firstAddedCol > 0 && addedCount > 0) {
    _hideResultColumns(sheet, firstAddedCol, addedCount);
  } else {
    var revCol = _findHeaderColIndex(headerRow, "審核狀態", null);
    if (revCol > CORE_HEADERS.length) {
      _hideResultColumns(sheet, revCol, lastCol - revCol + 1);
    }
  }
}

function doGet(e) {
  var params = (e && e.parameter) ? e.parameter : {};
  var reqLang = String(params.lang || "").trim();
  var expectedSecret = _getConfiguredSecret();
  var givenSecret = String(params.secret || params.token || "").trim();
  if (expectedSecret && givenSecret !== expectedSecret) {
    return ContentService.createTextOutput(JSON.stringify({ok: false, error: _tr("err_secret", reqLang)}))
      .setMimeType(ContentService.MimeType.JSON);
  }
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  var targetName = String(params.sheet || "").trim();
  var targetGid = String(params.gid || "").trim();
  var sheet = _selectTargetSheet(ss, targetName, targetGid);
  if (targetName && (!sheet || sheet.getName() !== targetName)) {
    return ContentService.createTextOutput(JSON.stringify({ok: false, error: _tr("err_sheet_not_found", reqLang)}))
      .setMimeType(ContentService.MimeType.JSON);
  }
  var range = sheet.getDataRange();
  var values = range.getDisplayValues();
  var richList = range.getRichTextValues();
  var formulas = range.getFormulas();
  var links = [];
  for (var r = 0; r < values.length; r++) {
    var rowLinks = [];
    for (var c = 0; c < values[r].length; c++) {
      var rc = (richList[r] && richList[r][c]) ? richList[r][c] : null;
      var fm = (formulas[r] && formulas[r][c]) ? formulas[r][c] : "";
      rowLinks.push(_extractCellLink(rc, fm));
    }
    links.push(rowLinks);
  }
  var headerRow = values.length > 0 ? values[0] : [];
  var detectedColumns = _detectColumnsMap(headerRow);
  var srcCol1 = detectedColumns.title;
  var rowMeta = [];
  for (var rm = 0; rm < values.length; rm++) {
    var ci = srcCol1 > 0 ? (srcCol1 - 1) : -1;
    rowMeta.push({
      rowIndex: rm + 1,
      hyperlink: (ci >= 0 && links[rm] && links[rm][ci]) ? links[rm][ci] : "",
      hyperlinkFormula: (ci >= 0 && formulas[rm] && formulas[rm][ci]) ? formulas[rm][ci] : ""
    });
  }
  var availSheets = [];
  var allSheets = ss.getSheets();
  for (var s = 0; s < allSheets.length; s++) {
    var sn = allSheets[s].getName();
    if (!_isSystemSheetName(sn)) {
      availSheets.push({ name: sn, gid: String(allSheets[s].getSheetId()) });
    }
  }
  return ContentService.createTextOutput(JSON.stringify({
    ok: true,
    gid: String(sheet.getSheetId()),
    sheet: sheet.getName(),
    sheets: availSheets,
    detectedColumns: detectedColumns,
    timezone: ss.getSpreadsheetTimeZone(),
    rows: values,
    links: links,
    formulas: formulas,
    rowMeta: rowMeta
  })).setMimeType(ContentService.MimeType.JSON);
}

function doPost(e) {
  var payload = {};
  try {
    payload = JSON.parse(e && e.postData ? e.postData.contents : "{}");
  } catch (_parseErr) {
    return ContentService.createTextOutput(JSON.stringify({ok: false, error: _tr("err_invalid_payload", "")}))
      .setMimeType(ContentService.MimeType.JSON);
  }
  var reqLang = String(payload.lang || "").trim();
  var expectedSecret = _getConfiguredSecret();
  var givenSecret = String(payload.secret || payload.token || "").trim();
  if (expectedSecret && givenSecret !== expectedSecret) {
    return ContentService.createTextOutput(JSON.stringify({ok: false, error: _tr("err_secret", reqLang)}))
      .setMimeType(ContentService.MimeType.JSON);
  }
  var lock = LockService.getScriptLock();
  if (!lock.tryLock(20000)) {
    return ContentService.createTextOutput(JSON.stringify({ok: false, error: _tr("err_lock_busy", reqLang)}))
      .setMimeType(ContentService.MimeType.JSON);
  }
  try {
    var ss = SpreadsheetApp.getActiveSpreadsheet();
    var targetName = String(payload.sheet || "").trim();
    var targetGid = payload.gid !== undefined && payload.gid !== null ? String(payload.gid).trim() : "";
    var sheet = _selectTargetSheet(ss, targetName, targetGid);

    if (payload.mode === "upsert_stream") {
      var streams = payload.streams || [];
      var lastRow = Math.max(sheet.getLastRow(), 1);
      var lastCol = Math.max(sheet.getLastColumn(), 4);
      var headerRow = sheet.getLastRow() >= 1
        ? sheet.getRange(1, 1, 1, lastCol).getDisplayValues()[0]
        : [];
      var cols = _detectColumnsMap(headerRow);
      var titleCol = cols.title > 0 ? cols.title : 2;
      var dateCol = cols.stream_date > 0 ? cols.stream_date : 3;
      var timeCol = cols.time_range > 0 ? cols.time_range : 4;
      var values = lastRow > 1 ? sheet.getRange(2, 1, lastRow - 1, lastCol).getDisplayValues() : [];
      var richVals = lastRow > 1 ? sheet.getRange(2, titleCol, lastRow - 1, 1).getRichTextValues() : [];
      var formulaVals = lastRow > 1 ? sheet.getRange(2, titleCol, lastRow - 1, 1).getFormulas() : [];
      var updatedCnt = 0;
      var insertedCnt = 0;

      for (var si = 0; si < streams.length; si++) {
        var st = streams[si] || {};
        var stUrl = _isSafeHttpUrl(st.url) ? String(st.url).trim() : "";
        var stVid = _extractVideoIdFromUrl(stUrl || st.video_id || st.stream_key || "");
        var stTitle = String(st.title || "").trim();
        var stDate = _normalizeDateStr(st.stream_date || "");
        var stTs = _sanitizeCellValue(String(st.timestamps || st.time_range || "").replace(/\\r\\n/g, "\\n"));
        var matchRowIdx = -1;

        // 比對優先序 1：URL / video_id / stream_key
        if (stVid) {
          for (var r1 = 0; r1 < values.length; r1++) {
            var rowLink = _extractCellLink(richVals[r1] ? richVals[r1][0] : null, formulaVals[r1] ? formulaVals[r1][0] : "");
            var rowTitleTxt = String(values[r1][titleCol - 1] || "");
            if (_extractVideoIdFromUrl(rowLink || rowTitleTxt) === stVid) {
              matchRowIdx = r1;
              break;
            }
          }
        }
        // 比對優先序 2：直播名稱 + 直播日期
        if (matchRowIdx < 0 && stTitle && stDate && dateCol > 0) {
          var normTitle = stTitle.toLowerCase().replace(/\\s+/g, " ");
          for (var r2 = 0; r2 < values.length; r2++) {
            var rt = String(values[r2][titleCol - 1] || "").trim().toLowerCase().replace(/\\s+/g, " ");
            var rd = _normalizeDateStr(values[r2][dateCol - 1] || "");
            if (rt === normTitle && rd === stDate) {
              matchRowIdx = r2;
              break;
            }
          }
        }

        if (matchRowIdx >= 0) {
          // 原位更新：絕不覆蓋 A 欄狀態與下拉驗證、B 欄既有標題與超連結、或使用者自訂欄位
          var targetRowNum = matchRowIdx + 2;
          var tsCell = sheet.getRange(targetRowNum, timeCol);
          tsCell.setValue(stTs).setWrap(true);
          if (st.preview_link && cols.preview_link > 0) {
            sheet.getRange(targetRowNum, cols.preview_link).setValue(_sanitizeCellValue(st.preview_link));
          }
          if (st.summary && cols.summary > 0) {
            sheet.getRange(targetRowNum, cols.summary).setValue(_sanitizeCellValue(st.summary));
          }
          if (st.output_file && cols.output_file > 0) {
            sheet.getRange(targetRowNum, cols.output_file).setValue(_sanitizeCellValue(st.output_file));
          }
          if (st.review_status && cols.review_status > 0) {
            sheet.getRange(targetRowNum, cols.review_status).setValue(_sanitizeCellValue(st.review_status));
          }
          updatedCnt++;
        } else {
          var insertPos = String(payload.insert_position || "bottom").toLowerCase();
          var newRowNum = Math.max(sheet.getLastRow(), 1) + 1;
          if (insertPos === "top") {
            sheet.insertRowBefore(2);
            newRowNum = 2;
          }
          if (stUrl && stTitle) {
            var rtVal = SpreadsheetApp.newRichTextValue().setText(stTitle).setLinkUrl(stUrl).build();
            sheet.getRange(newRowNum, titleCol).setRichTextValue(rtVal);
          } else {
            sheet.getRange(newRowNum, titleCol).setValue(_sanitizeCellValue(stTitle || stUrl));
          }
          if (dateCol > 0 && stDate) {
            sheet.getRange(newRowNum, dateCol).setValue(_sanitizeCellValue(stDate));
          }
          sheet.getRange(newRowNum, timeCol).setValue(stTs).setWrap(true);
          insertedCnt++;
        }
      }
      return ContentService.createTextOutput(JSON.stringify({
        ok: true,
        mode: "upsert_stream",
        updated: updatedCnt,
        inserted: insertedCnt
      })).setMimeType(ContentService.MimeType.JSON);
    }

    if (payload.mode === "update_cells") {
      var updates = payload.updates || [];
      var headerRowNum = Math.max(1, Number(payload.header_row || 1));
      var lastCol2 = Math.max(sheet.getLastColumn(), 1);
      var headerRow2 = sheet.getLastRow() >= headerRowNum
        ? sheet.getRange(headerRowNum, 1, 1, lastCol2).getDisplayValues()[0]
        : [];
      var tlCol2 = _findHeaderColIndex(headerRow2, "時間軸（選填）", null);
      var updatedCount = 0;
      updates.forEach(function(u) {
        var targetRow = Number(u.row || 0);
        if (targetRow <= headerRowNum) return;
        var targetCol = 0;
        if (u.header) {
          if (_isProtectedSourceHeader(u.header)) return;
          targetCol = _findHeaderColIndex(headerRow2, u.header, u.aliases || null);
          if (targetCol === 0) {
            lastCol2 += 1;
            sheet.getRange(headerRowNum, lastCol2).setValue(String(u.header));
            headerRow2.push(String(u.header));
            targetCol = lastCol2;
          }
        } else if (Number(u.col || 0) > 0) {
          targetCol = Number(u.col);
          if (targetCol <= headerRow2.length && _isProtectedSourceHeader(headerRow2[targetCol - 1])) {
            return;
          }
        }
        if (targetRow > 0 && targetCol > 0) {
          var cell = sheet.getRange(targetRow, targetCol);
          cell.setValue(_sanitizeCellValue(u.value));
          if (targetCol === tlCol2 || (u.header && String(u.header).indexOf("時間軸") !== -1)) {
            cell.setWrap(true);
          }
          updatedCount++;
        }
      });
      var reviewRows = payload.review_rows || [];
      var reviewCount = 0;
      if (reviewRows.length > 0) {
        var revSheetName = String(payload.review_sheet_name || _tr("review_sheet_name", reqLang));
        var revSheet = ss.getSheetByName(revSheetName);
        if (!revSheet) {
          revSheet = ss.insertSheet(revSheetName);
          if (payload.review_headers && payload.review_headers.length > 0) {
            revSheet.appendRow(payload.review_headers);
            if (payload.review_headers.length > CORE_HEADERS.length) {
              _hideResultColumns(revSheet, CORE_HEADERS.length + 1, payload.review_headers.length - CORE_HEADERS.length);
            }
          }
        } else if (revSheet.getLastRow() === 0 && payload.review_headers && payload.review_headers.length > 0) {
          revSheet.appendRow(payload.review_headers);
        }
        reviewRows.forEach(function(r) {
          revSheet.appendRow(r.map(_sanitizeCellValue));
          reviewCount++;
        });
      }
      return ContentService.createTextOutput(JSON.stringify({ok: true, updated: updatedCount, review_added: reviewCount}))
        .setMimeType(ContentService.MimeType.JSON);
    }

    var rows = payload.rows || [];
    if (payload.clear_and_write && rows.length > 0) {
      var safeRows = rows.map(function(rowArr) { return rowArr.map(_sanitizeCellValue); });
      sheet.clearContents();
      sheet.getRange(1, 1, safeRows.length, safeRows[0].length).setValues(safeRows);
      if (safeRows[0].length > CORE_HEADERS.length && String(safeRows[0][0]) === CORE_HEADERS[0]) {
        _hideResultColumns(sheet, CORE_HEADERS.length + 1, safeRows[0].length - CORE_HEADERS.length);
      }
    } else {
      rows.forEach(function(r) { sheet.appendRow(r.map(_sanitizeCellValue)); });
    }
    return ContentService.createTextOutput(JSON.stringify({ok: true, count: rows.length}))
      .setMimeType(ContentService.MimeType.JSON);
  } finally {
    lock.releaseLock();
  }
}
"""


@dataclass
class SheetTaskRow:
    """表格中的單筆批次任務或已登記時間軸紀錄"""
    row_index: int  # 原始試算表真實列號（1-based）
    url: str
    time_range: str = ""
    title: str = ""
    mode: str = ""  # "指定時間軸" | "AI找精華" | "已登記精華"
    status: str = "待處理"
    output_file: str = ""
    summary: str = ""
    group: str = ""
    timeline_col_idx: int = 0  # 原始試算表「時間軸」欄號（1-based，供原位精準回寫）
    sheet_gid: str = ""  # 原始 Google 試算表工作表 gid
    dirty: bool = False  # 是否有尚未回寫至線上試算表的本地變更
    review_status: str = ""  # 審核狀態（待審核 / 保留 / 略過）
    stream_date: str = ""  # 直播日期（支援《For VTPulse use》C 欄 直播日期/Stream Date）

    def effective_mode(self) -> str:
        raw_m = (self.mode or "").strip()
        m = raw_m.lower()
        if raw_m == "已登記精華":
            return "已登記精華"
        if any(k in raw_m for k in ("僅拆歌", "只拆歌", "純拆歌", "僅歌曲")):
            return "僅拆歌曲"
        if "不拆歌" in raw_m:
            return "一般精華（不拆歌）"
        if raw_m in ("歌曲 ＋ 雜談精華", "歌曲＋雜談精華"):
            return "歌曲 ＋ 雜談精華"
        if any(k in raw_m for k in ("拆歌", "歌曲", "歌回")):
            return raw_m
        if any(k in m for k in ("ai", "精華", "分析", "auto")):
            return "AI找精華"
        if any(k in m for k in ("直切", "時間軸", "裁切", "純下載", "cut", "clip", "download")):
            return "指定時間軸"
        return "指定時間軸" if (self.time_range or "").strip() else "AI找精華"

    def to_export_row(self, for_google_sheets: bool = False) -> List[str]:
        """輸出與 STANDARD_EXPORT_HEADERS 對齊之 8 欄資料（前 4 欄為核心可見欄，後 4 欄為自動回寫結果欄）。"""
        from i18n import t as _t, tr_text as _tr_text

        rev = (self.review_status or "").strip()
        if not rev and self.mode == "已登記精華":
            rev = _t("sheet.review_pending")
        elif rev:
            rev = _tr_text(rev)
        if for_google_sheets:
            stream_cell = build_stream_hyperlink_formula(self.url, self.title)
            preview_cell = build_preview_hyperlink_formula(self.url, self.time_range)
            safe_preview = (
                preview_cell
                if isinstance(preview_cell, str) and preview_cell.startswith("=HYPERLINK(")
                else _escape_csv_formula_cell(preview_cell)
            )
            return [
                _escape_csv_formula_cell(self.status),
                stream_cell,
                _escape_csv_formula_cell(self.time_range),
                _escape_csv_formula_cell(self.group),
                _escape_csv_formula_cell(rev),
                safe_preview,
                _escape_csv_formula_cell(self.summary),
                _escape_csv_formula_cell(self.output_file),
            ]
        # CSV 本身無儲存格超連結，將標題與網址同格保留，確保人眼可讀且重匯入可完整還原
        clean_t = (self.title or "").strip()
        clean_u = (self.url or "").strip()
        if clean_t and clean_u and clean_u not in clean_t:
            stream_csv = f"{clean_t} {clean_u}"
        else:
            stream_csv = clean_u or clean_t
        start_s = extract_first_start_sec(self.time_range)
        preview_cell = build_timestamp_jump_url(self.url, start_s) if start_s is not None else self.url
        return [
            self.status,
            stream_csv,
            self.time_range,
            self.group,
            rev,
            preview_cell,
            self.summary,
            self.output_file,
        ]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "row_index": self.row_index,
            "url": self.url,
            "time_range": self.time_range,
            "title": self.title,
            "mode": self.mode,
            "status": self.status,
            "output_file": self.output_file,
            "summary": self.summary,
            "group": self.group,
            "timeline_col_idx": self.timeline_col_idx,
            "sheet_gid": self.sheet_gid,
            "dirty": bool(self.dirty),
            "review_status": self.review_status,
            "stream_date": self.stream_date,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "SheetTaskRow":
        return cls(
            row_index=int(d.get("row_index", 0) or 0),
            url=str(d.get("url", "") or ""),
            time_range=str(d.get("time_range", "") or ""),
            title=str(d.get("title", "") or ""),
            mode=str(d.get("mode", "") or ""),
            status=str(d.get("status", "待處理") or "待處理"),
            output_file=str(d.get("output_file", "") or ""),
            summary=str(d.get("summary", "") or ""),
            group=str(d.get("group", "") or ""),
            timeline_col_idx=int(d.get("timeline_col_idx", 0) or 0),
            sheet_gid=str(d.get("sheet_gid", "") or ""),
            dirty=bool(d.get("dirty", False)),
            review_status=str(d.get("review_status", "") or ""),
            stream_date=str(d.get("stream_date", "") or ""),
        )


def _backup_corrupt_json(path: Path, label: str, exc: Exception) -> None:
    import logging
    import shutil

    logger = logging.getLogger("vtpulse")
    logger.warning("[警告] 讀取%s失敗（%s）：%s", label, path.name, exc)
    try:
        if path.is_file():
            corrupt_bak = path.with_suffix(path.suffix + ".corrupt")
            shutil.copy2(path, corrupt_bak)
            logger.warning("[警告] 已將損毀的%s備份至：%s", label, corrupt_bak)
    except Exception:
        pass


def _atomic_write_text(target: Path, content: str) -> None:
    """以同目錄暫存檔＋flush/fsync＋os.replace 原子寫入文字檔，異常時清理殘留 .tmp。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        raise


def save_sheet_state(rows: Sequence[SheetTaskRow], state_path: Path) -> None:
    """將表格批次工作清單完整持久化至本機 JSON（原子寫入），重開程式自動還原不遺失"""
    try:
        payload = {"rows": [r.to_dict() for r in rows]}
        _atomic_write_text(state_path, json.dumps(payload, ensure_ascii=False, indent=2))
    except Exception as exc:
        import logging

        logging.getLogger("vtpulse").warning("[警告] 儲存表格批次狀態失敗（%s）：%s", state_path.name, exc)


def load_sheet_state(state_path: Path) -> List[SheetTaskRow]:
    """從本機 JSON 還原上次的表格批次工作清單"""
    if not state_path.is_file():
        return []
    try:
        data = json.loads(state_path.read_text(encoding="utf-8", errors="ignore"))
        raw_rows = data.get("rows") if isinstance(data, dict) else None
        if not isinstance(raw_rows, list):
            return []
        return [SheetTaskRow.from_dict(item) for item in raw_rows if isinstance(item, dict) and item.get("url")]
    except Exception as exc:
        _backup_corrupt_json(state_path, "表格批次狀態檔", exc)
        return []


def load_sheet_profiles(profiles_path: Path) -> Dict[str, Any]:
    """載入多表單設定檔（每個表單獨立記住來源網址、Webhook、下載模式勾選與上次列進度）"""
    default_data: Dict[str, Any] = {"active_id": "", "profiles": []}
    if not profiles_path.is_file():
        return default_data
    try:
        raw = json.loads(profiles_path.read_text(encoding="utf-8", errors="ignore"))
        if not isinstance(raw, dict):
            return default_data
        profs = raw.get("profiles")
        if not isinstance(profs, list):
            profs = []
        cleaned = []
        for p in profs:
            if isinstance(p, dict) and p.get("id"):
                if "song_split_mode" in p and isinstance(p["song_split_mode"], str):
                    p["song_split_mode"] = to_canonical_zh(p["song_split_mode"].strip())
                cleaned.append(p)
        return {
            "active_id": str(raw.get("active_id") or ""),
            "profiles": cleaned,
        }
    except Exception as exc:
        _backup_corrupt_json(profiles_path, "多表單設定檔", exc)
        return default_data


def save_sheet_profiles(data: Dict[str, Any], profiles_path: Path) -> None:
    """持久化所有表單設定檔至本機 JSON（原子寫入）"""
    try:
        _atomic_write_text(profiles_path, json.dumps(data, ensure_ascii=False, indent=2))
    except Exception as exc:
        import logging

        logging.getLogger("vtpulse").warning("[警告] 儲存多表單設定檔失敗（%s）：%s", profiles_path.name, exc)


def parse_google_sheet_id_gid(sheet_url: str) -> Optional[Tuple[str, str]]:
    raw = (sheet_url or "").strip()
    m_id = _GSHEET_ID_RE.search(raw)
    if not m_id:
        return None
    m_gid = _GSHEET_GID_RE.search(raw)
    return m_id.group(1), (m_gid.group(1) if m_gid else "0")


def build_google_sheet_csv_url(sheet_url: str) -> Optional[str]:
    """將一般 Google 試算表網址轉為公開 CSV 匯出網址"""
    parsed = parse_google_sheet_id_gid(sheet_url)
    if not parsed:
        return None
    sheet_id, gid = parsed
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid={gid}"


def build_google_sheet_xlsx_url(sheet_url: str) -> Optional[str]:
    """將一般 Google 試算表網址轉為公開 XLSX 匯出網址（保留所有文字超連結）"""
    parsed = parse_google_sheet_id_gid(sheet_url)
    if not parsed:
        return None
    sheet_id, gid = parsed
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=xlsx&gid={gid}"


def _normalize_header_name(cell: str) -> str:
    """
    彈性四語表頭識別：
    - 支援斜線／豎線分隔之雙語表頭（以 [/／|｜] 拆段比對）
    - 優先精確比對完整字串與各分段，再以順序優先權進行子字串比對
    """
    raw = (cell or "").strip().lstrip("\ufeff")
    low = raw.lower()
    if not low:
        return ""
    parts = [p.strip().lower() for p in _HEADER_SPLIT_RE.split(raw) if p.strip()]
    cands = [low] + [p for p in parts if p != low]
    for field, aliases in _HEADER_ALIASES.items():
        if any(c in aliases for c in cands):
            return field
    for field, aliases in _HEADER_ALIASES.items():
        if any(a in c for c in cands for a in aliases):
            return field
    return ""


def _detect_header_row_and_columns(grid: Sequence[Sequence[str]]) -> Tuple[int, Dict[str, int]]:
    """
    掃描前 5 列找出表頭列並建立欄位對應字典（0-based）。
    內建《For VTPulse use》A1 留空容錯：若第 1 欄（A1）表頭為空且右側含有直播名稱／來源欄（例如 B1），
    自動將 A 欄識別為隱含狀態欄，不截斷表頭偵測、不偏移 B/C/D 索引。
    """
    for r_idx in range(min(5, len(grid))):
        row = grid[r_idx]
        mapped = [_normalize_header_name(str(c or "")) for c in row]
        hit_cnt = sum(1 for m in mapped if m)
        if hit_cnt >= 2 or any(m in ("stream_source", "url", "title", "time_range") for m in mapped):
            col_map: Dict[str, int] = {}
            for ci, m in enumerate(mapped):
                if m and m not in col_map:
                    col_map[m] = ci
            if (
                "status" not in col_map
                and len(row) >= 2
                and not str(row[0] or "").strip()
                and any(m in ("stream_source", "title", "url") for m in mapped[1:])
            ):
                col_map["status"] = 0
            return r_idx, col_map
    return -1, {"url": 0, "time_range": 1, "title": 2}


def normalize_stream_date_str(raw_date: str) -> str:
    """
    將直播日期標準化為 YYYY-MM-DD（供顯示、對列與防重複比對）：
    - 支援 YYYY/M/D、YYYY-M-D、YYYY.M.D、ISO 時間戳與 Excel 日期序號（例如 46386）。
    """
    s = str(raw_date or "").strip()
    if not s:
        return ""
    if re.fullmatch(r"\d{5}(?:\.\d+)?", s):
        try:
            serial = int(float(s))
            if 25000 <= serial <= 80000:
                dt = datetime(1899, 12, 30) + timedelta(days=serial)
                return dt.strftime("%Y-%m-%d")
        except Exception:
            pass
    m_ymd = re.match(r"^(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})(?:[T\s].*)?$", s)
    if m_ymd:
        y, mo, d = int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    return s


def extract_canonical_stream_id(url: str) -> str:
    """抽取可供同場防重複比對的正規化影片識別碼（YouTube video_id / Twitch VOD id / 乾淨 URL）。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    m_yt = re.search(
        r"(?:youtube\.com/(?:watch\?[^#]*v=|live/|shorts/)|youtu\.be/)([A-Za-z0-9_-]{11})",
        raw,
        re.IGNORECASE,
    )
    if m_yt:
        return f"yt:{m_yt.group(1).lower()}"
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", raw):
        return f"yt:{raw.lower()}"
    m_tw = re.search(r"twitch\.tv/videos/(\d+)", raw, re.IGNORECASE)
    if m_tw:
        return f"twitch:{m_tw.group(1)}"
    clean = strip_timestamp_params_from_url(raw)
    try:
        sp = urllib.parse.urlsplit(clean)
        if sp.scheme.lower() in ("http", "https") and sp.hostname:
            q_pairs = [
                (k, v)
                for k, v in urllib.parse.parse_qsl(sp.query, keep_blank_values=True)
                if k.lower() not in ("si", "feature", "pp", "t", "time_continue")
            ]
            q_pairs.sort()
            norm_path = (sp.path or "").rstrip("/")
            return urllib.parse.urlunsplit(
                (sp.scheme.lower(), sp.hostname.lower(), norm_path, urllib.parse.urlencode(q_pairs), "")
            )
    except ValueError:
        pass
    return raw.rstrip("/").lower()


def format_stream_timestamps_multiline(entries: Sequence[Any]) -> str:
    """將一場直播的多筆時間軸／精華條目合併為單一多行換行（\\n）字串並去除重複空行。"""
    lines: List[str] = []
    seen: set[str] = set()
    for item in entries:
        if isinstance(item, str):
            raw_lines = item.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        elif isinstance(item, dict):
            rng = str(item.get("range") or item.get("time_range") or "").strip()
            ttl = str(item.get("title") or "").strip()
            txt = f"{rng} {ttl}".strip() if rng else ttl
            raw_lines = txt.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        else:
            st = getattr(item, "start_time", None)
            en = getattr(item, "end_time", None)
            ttl = str(getattr(item, "title", "") or "").strip()
            if st is not None and en is not None:
                rng = f"{_format_hms_clock(int(float(st)))}-{_format_hms_clock(int(float(en)))}"
                txt = f"{rng} {ttl}".strip()
                raw_lines = [txt]
            else:
                raw_lines = str(item or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
        for ln in raw_lines:
            cleaned = ln.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                lines.append(cleaned)
    return "\n".join(lines)


def find_matching_stream_row_index(
    existing_rows: Sequence[SheetTaskRow],
    *,
    url: str = "",
    title: str = "",
    stream_date: str = "",
    stream_key: str = "",
) -> Optional[int]:
    """
    同場防重複比對優先序（回傳 existing_rows 中的 0-based 索引，找不到回傳 None）：
    ① 標準化影片 URL / YouTube video_id / stream_key
    ② 直播名稱（忽略大小寫與連續空白）＋ 直播日期（標準化 YYYY-MM-DD）
    """
    target_ids: set[str] = set()
    for cand in (url, stream_key):
        cid = extract_canonical_stream_id(cand)
        if cid:
            target_ids.add(cid)

    if target_ids:
        for idx, row in enumerate(existing_rows):
            if (row.mode or "").strip() == "已登記精華":
                continue
            rid = extract_canonical_stream_id(row.url)
            if rid and rid in target_ids:
                return idx

    norm_title = re.sub(r"\s+", " ", str(title or "").strip()).lower()
    norm_date = normalize_stream_date_str(stream_date).lower()
    if norm_title and norm_date:
        for idx, row in enumerate(existing_rows):
            if (row.mode or "").strip() == "已登記精華":
                continue
            rt = re.sub(r"\s+", " ", str(row.title or "").strip()).lower()
            rd = normalize_stream_date_str(row.stream_date).lower()
            if rt and rd and rt == norm_title and rd == norm_date:
                return idx
    return None


def _col_letters_to_idx(col_letters: str) -> int:
    idx = 0
    for ch in col_letters.upper():
        if "A" <= ch <= "Z":
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _cell_ref_to_rc(ref: str) -> Tuple[int, int]:
    """將 Excel 儲存格座標如 'B12' 轉為 (row_0based, col_0based)"""
    letters = "".join(ch for ch in ref if ch.isalpha())
    digits = "".join(ch for ch in ref if ch.isdigit())
    r = max(0, int(digits) - 1) if digits else 0
    c = _col_letters_to_idx(letters) if letters else 0
    return r, c


def _extract_url_and_title_from_cell(
    cell_text: str,
    cell_link: str = "",
    cell_formula: str = "",
) -> Tuple[str, str]:
    """
    依優先序從單一儲存格抽取合法 http(s) 網址與顯示標題：
    1. 儲存格內嵌超連結（link_grid / RichText / XLSX <hyperlink>）
    2. 公式超連結（=HYPERLINK("url","text")，支援 , 與 ; 分隔）
    3. 顯示文字中夾帶的裸 http(s):// 網址
    僅接受 http:// 與 https://；嚴格拒絕 javascript: / file: / data: 等非 HTTP 協定。
    """
    raw_txt = str(cell_text or "").strip()
    url_val = ""
    formula_title = ""

    # 1. 內嵌超連結優先
    lk_safe = _sanitize_http_url(cell_link)
    if lk_safe:
        url_val = strip_timestamp_params_from_url(lk_safe)

    # 2. 公式超連結（先看 formula_grid，再看 cell_text 本身是否為 =HYPERLINK(...)）
    if not url_val and cell_formula:
        f_url, f_txt = _parse_hyperlink_formula(cell_formula)
        if f_url:
            url_val = strip_timestamp_params_from_url(f_url)
            formula_title = f_txt
    if not url_val and raw_txt:
        t_url, t_txt = _parse_hyperlink_formula(raw_txt)
        if t_url:
            url_val = strip_timestamp_params_from_url(t_url)
            formula_title = t_txt

    # 3. 顯示文字內的裸網址
    bare_match_str = ""
    if not url_val and raw_txt:
        m_u = _HTTP_URL_RE.search(raw_txt)
        if m_u:
            cand = _sanitize_http_url(m_u.group(0))
            if cand:
                url_val = strip_timestamp_params_from_url(cand)
                bare_match_str = m_u.group(0)

    # 計算顯示標題（排除純公式與純裸網址）
    title_val = ""
    if raw_txt and not raw_txt.lstrip().upper().startswith("=HYPERLINK("):
        if bare_match_str:
            cleaned = raw_txt.replace(bare_match_str, "").strip(" \t-|｜：:")
            title_val = cleaned
        elif _sanitize_http_url(raw_txt):
            title_val = ""
        else:
            title_val = raw_txt
    elif formula_title and not _sanitize_http_url(formula_title):
        title_val = formula_title

    return url_val, title_val


def _parse_grid_to_rows(
    grid: Sequence[Sequence[str]],
    link_grid: Optional[Sequence[Sequence[str]]] = None,
    sheet_gid: str = "",
    formula_grid: Optional[Sequence[Sequence[str]]] = None,
    row_meta: Optional[Sequence[Dict[str, Any]]] = None,
) -> List[SheetTaskRow]:
    """
    將二維字串表格（與選配的儲存格超連結表 link_grid、公式表 formula_grid、row_meta）解析為 SheetTaskRow 清單。
    自動相容：
    - 新版核心 4 欄範本（狀態｜直播名稱或網址｜時間軸（選填）｜分類（選填）），無模式欄時自動依時間軸推導模式
    - 舊版獨立「網址」欄與「直播名稱／標題」欄與「模式」欄（優先採用合法「網址」欄，留空則退回取標題欄超連結）
    - 表頭位於前 5 列任一列（即使前面有空欄或說明列）
    """
    if not grid:
        return []

    # 掃描前 5 列找出最佳表頭列（支援 A1 留空、雙語斜線表頭、單語四語、任意欄序與自訂欄位）
    header_row_idx, col_map = _detect_header_row_and_columns(grid)
    start_r = 0 if header_row_idx < 0 else (header_row_idx + 1)

    timeline_col_1based = (col_map["time_range"] + 1) if "time_range" in col_map else 0

    out: List[SheetTaskRow] = []
    for r_idx in range(start_r, len(grid)):
        row = grid[r_idx]
        if not any(str(c or "").strip() for c in row):
            continue
        link_row = link_grid[r_idx] if (link_grid is not None and r_idx < len(link_grid)) else []
        formula_row = formula_grid[r_idx] if (formula_grid is not None and r_idx < len(formula_grid)) else []
        meta_item = row_meta[r_idx] if (row_meta is not None and r_idx < len(row_meta) and isinstance(row_meta[r_idx], dict)) else {}

        def _get(key: str) -> str:
            ci = col_map.get(key)
            if ci is None or ci >= len(row):
                return ""
            return str(row[ci] or "").strip()

        def _get_link(ci: int) -> str:
            if 0 <= ci < len(link_row):
                return str(link_row[ci] or "").strip()
            return ""

        def _get_formula(ci: int) -> str:
            if 0 <= ci < len(formula_row):
                return str(formula_row[ci] or "").strip()
            return ""

        url_val = ""
        title_val = _get("title")

        # 優先順序 1：若舊表含獨立「網址」欄，優先取其合法 http(s) 網址
        if "url" in col_map:
            u_ci = col_map["url"]
            u_from_col, t_from_col = _extract_url_and_title_from_cell(
                _get("url"),
                _get_link(u_ci),
                _get_formula(u_ci),
            )
            if u_from_col:
                url_val = u_from_col
                if not title_val and t_from_col:
                    title_val = t_from_col

        # 優先順序 2：新版「直播名稱或網址」欄（同時保留顯示文字為標題、超連結為網址）
        if "stream_source" in col_map:
            s_ci = col_map["stream_source"]
            meta_hl = str(meta_item.get("hyperlink") or "").strip()
            meta_fm = str(meta_item.get("hyperlinkFormula") or "").strip()
            eff_link = _get_link(s_ci) or meta_hl
            eff_formula = _get_formula(s_ci) or meta_fm
            s_url, s_title = _extract_url_and_title_from_cell(
                _get("stream_source"),
                eff_link,
                eff_formula,
            )
            if not url_val and s_url:
                url_val = s_url
            if not title_val and s_title:
                title_val = s_title

        # 優先順序 3：舊表若「網址」欄為空，退回從「直播名稱／標題」欄抽取超連結或公式
        if not url_val and "title" in col_map:
            t_ci = col_map["title"]
            meta_hl = str(meta_item.get("hyperlink") or "").strip()
            meta_fm = str(meta_item.get("hyperlinkFormula") or "").strip()
            t_url, t_txt = _extract_url_and_title_from_cell(
                _get("title"),
                _get_link(t_ci) or meta_hl,
                _get_formula(t_ci) or meta_fm,
            )
            if t_url:
                url_val = t_url
            if not title_val and t_txt:
                title_val = t_txt

        # 優先順序 4：仍無網址時，從「空降預覽連結」或整列其他欄位抽取合法 http(s) 網址
        if not url_val and "preview_link" in col_map:
            p_ci = col_map["preview_link"]
            p_url, _ = _extract_url_and_title_from_cell(
                _get("preview_link"),
                _get_link(p_ci),
                _get_formula(p_ci),
            )
            if p_url:
                url_val = p_url

        if not url_val:
            meta_hl = str(meta_item.get("hyperlink") or "").strip()
            meta_fm = str(meta_item.get("hyperlinkFormula") or "").strip()
            if meta_hl or meta_fm:
                m_url, m_txt = _extract_url_and_title_from_cell("", meta_hl, meta_fm)
                if m_url:
                    url_val = m_url
                    if not title_val and m_txt:
                        title_val = m_txt

        if not url_val:
            max_c = max(len(row), len(link_row), len(formula_row))
            for ci in range(max_c):
                c_txt = str(row[ci] or "").strip() if ci < len(row) else ""
                c_url, c_title = _extract_url_and_title_from_cell(c_txt, _get_link(ci), _get_formula(ci))
                if c_url:
                    url_val = c_url
                    if not title_val and c_title:
                        title_val = c_title
                    break

        if not url_val or url_val.startswith("#"):
            continue

        raw_grp = _get("group")
        # 避免誤將日期欄位內容（如 12/04、2026-12-04 或 Excel 日期序號）當作分類
        if raw_grp and (
            re.fullmatch(r"\d{5}(?:\.0+)?", raw_grp)
            or re.fullmatch(r"(?:\d{2,4}[/\-.])?\d{1,2}[/\-.]\d{1,2}", raw_grp)
        ):
            raw_grp = ""

        raw_tl = _get("time_range").replace("\r\n", "\n").replace("\r", "\n")
        raw_date = normalize_stream_date_str(_get("stream_date"))

        item = SheetTaskRow(
            row_index=r_idx + 1,  # 保留原始試算表真實 1-based 列號
            url=url_val,
            time_range=raw_tl,
            title=title_val,
            mode=_get("mode"),
            status=_get("status") or "待處理",
            output_file=_get("output_file"),
            summary=_get("summary"),
            group=raw_grp,
            timeline_col_idx=timeline_col_1based,
            sheet_gid=sheet_gid,
            review_status=_get("review_status"),
            stream_date=raw_date,
        )
        if not item.mode:
            item.mode = item.effective_mode()
        out.append(item)
    return out


def _read_csv_text(raw_bytes: bytes) -> str:
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw_bytes.decode("utf-16").replace("\x00", "")
        except UnicodeDecodeError:
            pass
    for enc in ("utf-8-sig", "utf-8", "cp950", "big5", "gbk"):
        try:
            return raw_bytes.decode(enc).replace("\x00", "")
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="ignore").replace("\x00", "")


def load_rows_from_csv_bytes(raw_bytes: bytes, sheet_gid: str = "") -> List[SheetTaskRow]:
    text = _read_csv_text(raw_bytes)
    sample = text[:2048]
    delimiter = "\t" if ("\t" in sample and sample.count("\t") > sample.count(",")) else ","
    try:
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        rows = list(reader)
    except csv.Error:
        rows = [line.split(delimiter) for line in text.splitlines() if line.strip()]
    return _parse_grid_to_rows(rows, sheet_gid=sheet_gid)


_XLSX_MAX_MEMBER_BYTES = 20 * 1024 * 1024  # 20 MB per XML entry
_XLSX_MAX_TOTAL_BYTES = 50 * 1024 * 1024   # 50 MB total uncompressed
_XLSX_MAX_RATIO = 200.0


def _check_safe_local_xlsx_path(p: Path) -> None:
    """防範符號連結（Symlink）與 Windows NTFS 接合點（Reparse Point）。"""
    if p.is_symlink():
        raise ValueError(tr_log("基於安全考量，拒絕讀取符號連結或接合點指向的試算表檔案。"))
    try:
        st = os.lstat(str(p))
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
            raise ValueError(tr_log("基於安全考量，拒絕讀取符號連結或接合點指向的試算表檔案。"))
    except OSError:
        pass


def _safe_read_zip_member(zf: zipfile.ZipFile, member_name: str, total_budget: List[int]) -> bytes:
    """防範 Zip Slip、Zip Symlink 與 Zip Bomb，安全讀取指定 ZIP 成員。"""
    norm = member_name.replace("\\", "/")
    if norm.startswith("/") or ".." in norm.split("/") or (len(norm) >= 2 and norm[1] == ":"):
        raise ValueError(tr_log("偵測到異常的 XLSX 壓縮路徑（Zip Slip），已中止讀取。"))
    info = zf.getinfo(member_name)
    # 檢查 UNIX symlink mode (0120000)
    if ((info.external_attr >> 16) & 0o170000) == 0o120000:
        raise ValueError(tr_log("偵測到 XLSX 內含符號連結成員，已中止讀取。"))
    if info.file_size > _XLSX_MAX_MEMBER_BYTES:
        raise ValueError(tr_log("XLSX 內部 XML 檔案過大，已中止讀取以防範 Zip Bomb。"))
    if info.compress_size > 0 and (info.file_size / float(info.compress_size)) > _XLSX_MAX_RATIO and info.file_size > 1024 * 1024:
        raise ValueError(tr_log("XLSX 壓縮倍率異常，已中止讀取以防範 Zip Bomb。"))
    if total_budget[0] + info.file_size > _XLSX_MAX_TOTAL_BYTES:
        raise ValueError(tr_log("XLSX 總解壓大小超出安全上限，已中止讀取。"))
    with zf.open(info, "r") as fp:
        data = fp.read(_XLSX_MAX_MEMBER_BYTES + 1)
    if len(data) > _XLSX_MAX_MEMBER_BYTES:
        raise ValueError(tr_log("XLSX 內部 XML 檔案過大，已中止讀取以防範 Zip Bomb。"))
    total_budget[0] += len(data)
    if total_budget[0] > _XLSX_MAX_TOTAL_BYTES:
        raise ValueError(tr_log("XLSX 總解壓大小超出安全上限，已中止讀取。"))
    return data


def _read_xlsx_with_links(source: Path | bytes) -> Tuple[List[List[str]], List[List[str]]]:
    """
    零依賴讀取 .xlsx 第一個工作表，同時完整抽取文字、公式超連結 (=HYPERLINK) 與每個儲存格的外部超連結（Hyperlink）。
    內建防範 Zip Slip、Zip Bomb、Symlink 與 NTFS 接合點，並嚴格過濾非 http(s) 超連結。
    保留原始真實列號（空白列維持空 list，以利回寫時列號 100% 對齊原表）。
    """
    ns = {
        "s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    }
    if not isinstance(source, (bytes, bytearray)):
        _check_safe_local_xlsx_path(Path(source))
    zf_src: Any = io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source
    total_budget = [0]
    with zipfile.ZipFile(zf_src, "r") as zf:
        # 預檢所有成員路徑防 Zip Slip
        for zi in zf.infolist():
            nm = zi.filename.replace("\\", "/")
            if nm.startswith("/") or ".." in nm.split("/") or (len(nm) >= 2 and nm[1] == ":"):
                raise ValueError(tr_log("偵測到異常的 XLSX 壓縮路徑（Zip Slip），已中止讀取。"))
            if ((zi.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError(tr_log("偵測到 XLSX 內含符號連結成員，已中止讀取。"))

        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root_ss = ET.fromstring(_safe_read_zip_member(zf, "xl/sharedStrings.xml", total_budget))
            for si in root_ss.findall("s:si", ns):
                parts = [t.text or "" for t in si.findall(".//s:t", ns)]
                shared_strings.append("".join(parts))

        sheet_name = ""
        if "xl/workbook.xml" in zf.namelist() and "xl/_rels/workbook.xml.rels" in zf.namelist():
            try:
                wb_root = ET.fromstring(_safe_read_zip_member(zf, "xl/workbook.xml", total_budget))
                wb_rels = ET.fromstring(_safe_read_zip_member(zf, "xl/_rels/workbook.xml.rels", total_budget))
                wb_rid_to_target: Dict[str, str] = {}
                for rel in wb_rels:
                    rid = rel.attrib.get("Id", "")
                    tgt = rel.attrib.get("Target", "").replace("\\", "/").lstrip("/")
                    if rid and tgt:
                        if not tgt.startswith("xl/"):
                            tgt = "xl/" + tgt
                        wb_rid_to_target[rid] = tgt
                r_id_wb_attr = f"{{{ns['r']}}}id"
                first_existing = ""
                for sh_el in wb_root.findall(".//s:sheets/s:sheet", ns):
                    s_title = sh_el.attrib.get("name", "")
                    s_rid = sh_el.attrib.get(r_id_wb_attr, "")
                    s_path = wb_rid_to_target.get(s_rid, "")
                    if s_path and s_path in zf.namelist():
                        if not first_existing:
                            first_existing = s_path
                        if not is_system_sheet_name(s_title):
                            sheet_name = s_path
                            break
                if not sheet_name:
                    sheet_name = first_existing
            except Exception:
                sheet_name = ""

        if not sheet_name or sheet_name not in zf.namelist():
            sheet_name = "xl/worksheets/sheet1.xml"
            if sheet_name not in zf.namelist():
                cands = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
                if not cands:
                    return [], []
                sheet_name = cands[0]

        # 讀取超連結關聯檔 (_rels/sheetX.xml.rels)
        rel_map: Dict[str, str] = {}
        rels_path = f"xl/worksheets/_rels/{Path(sheet_name).name}.rels"
        if rels_path in zf.namelist():
            root_rels = ET.fromstring(_safe_read_zip_member(zf, rels_path, total_budget))
            for rel in root_rels:
                rid = rel.attrib.get("Id", "")
                tgt = _sanitize_http_url(rel.attrib.get("Target", ""))
                if rid and tgt:
                    rel_map[rid] = tgt

        root_sh = ET.fromstring(_safe_read_zip_member(zf, sheet_name, total_budget))

        # 解析 <hyperlinks><hyperlink ref="B2" r:id="rId40"/></hyperlinks>
        cell_links: Dict[Tuple[int, int], str] = {}
        r_id_attr = f"{{{ns['r']}}}id"
        for hl in root_sh.findall(".//s:hyperlinks/s:hyperlink", ns):
            ref = hl.attrib.get("ref", "")
            rid = hl.attrib.get(r_id_attr, "")
            tgt = rel_map.get(rid, "")
            if ref and tgt:
                first_ref = ref.split(":")[0]
                rc = _cell_ref_to_rc(first_ref)
                cell_links[rc] = tgt

        rows_by_idx: Dict[int, Dict[int, str]] = {}
        max_row = 0
        max_col = 0
        for row_el in root_sh.findall(".//s:sheetData/s:row", ns):
            r_num = int(row_el.attrib.get("r", "0") or 0)
            r_idx = (r_num - 1) if r_num > 0 else max_row
            max_row = max(max_row, r_idx + 1)
            row_vals = rows_by_idx.setdefault(r_idx, {})
            for c_el in row_el.findall("s:c", ns):
                ref = c_el.attrib.get("r", "")
                if ref:
                    _, col_idx = _cell_ref_to_rc(ref)
                else:
                    col_idx = len(row_vals)
                max_col = max(max_col, col_idx + 1)

                c_type = c_el.attrib.get("t", "")
                v_el = c_el.find("s:v", ns)
                f_el = c_el.find("s:f", ns)
                if c_type == "inlineStr":
                    is_el = c_el.find("s:is", ns)
                    val = "".join(t.text or "" for t in is_el.findall(".//s:t", ns)) if is_el is not None else ""
                elif v_el is not None and v_el.text is not None:
                    if c_type == "s":
                        try:
                            val = shared_strings[int(v_el.text)]
                        except Exception:
                            val = v_el.text
                    else:
                        val = v_el.text
                else:
                    val = ""

                # 若儲存格含 =HYPERLINK(...) 公式，抽取合法 http(s) 連結與顯示文字
                if f_el is not None and f_el.text:
                    f_raw = f_el.text.strip()
                    if not f_raw.startswith("="):
                        f_raw = "=" + f_raw
                    hl_url, hl_text = _parse_hyperlink_formula(f_raw)
                    if hl_url and (r_idx, col_idx) not in cell_links:
                        cell_links[(r_idx, col_idx)] = hl_url
                    if not val and hl_text:
                        val = hl_text

                row_vals[col_idx] = val

        for (r_i, c_i) in cell_links.keys():
            max_row = max(max_row, r_i + 1)
            max_col = max(max_col, c_i + 1)

        text_grid: List[List[str]] = []
        link_grid: List[List[str]] = []
        for r_i in range(max_row):
            rv = rows_by_idx.get(r_i, {})
            text_grid.append([rv.get(c_i, "") for c_i in range(max_col)])
            link_grid.append([cell_links.get((r_i, c_i), "") for c_i in range(max_col)])
        return text_grid, link_grid


def load_rows_from_file(file_path: Path) -> List[SheetTaskRow]:
    """從本機 .csv / .tsv / .xlsx / .txt 載入批次清單（.xlsx 自動抽取隱藏超連結）"""
    p = Path(file_path)
    if not p.is_file():
        raise FileNotFoundError(tr_log(f"找不到表格檔案：{p}"))
    if p.suffix.lower() == ".xlsx":
        text_grid, link_grid = _read_xlsx_with_links(p)
        return _parse_grid_to_rows(text_grid, link_grid=link_grid)
    return load_rows_from_csv_bytes(p.read_bytes())


class _PublicSheetAuthError(RuntimeError):
    """內部專用：標記公開試算表匯出因私人權限（401/403 或登入頁）失敗，供自動降級改走 Apps Script Webhook。"""


def _mask_url_secret(text: str) -> str:
    """遮罩字串或 URL 中的 secret= 查詢參數值與 Apps Script 部署 ID（含 Google Workspace /a/<domain>/macros/s/...）。"""
    s = str(text or "")
    if not s:
        return ""
    s = re.sub(r"(?i)([?&](?:secret|key|api_key|token|auth|password)=)([^&\s'\"<>]+)", r"\1***", s)
    s = re.sub(
        r"(https?://script\.google(?:usercontent)?\.com/(?:a/(?:macros/[^/\s\"'<>]+|[^/\s\"'<>]+/macros)/|a/macros/|macros/)s/)([^/\s\"'<>]+)",
        r"\1***",
        s,
        flags=re.IGNORECASE,
    )
    return s


def _mask_sheet_secret(text: str, secret: str = "") -> str:
    """額外遮罩傳入的共享密鑰字串與敏感查詢參數。"""
    s = _mask_url_secret(text)
    sec = str(secret or "").strip()
    if sec and len(sec) >= 3:
        s = s.replace(sec, "***")
    return s


def test_sheet_connection(
    *,
    sheet_url: str = "",
    webhook_url: str = "",
    webhook_secret: str = "",
    sheet_name: str = "",
    local_only: Optional[bool] = None,
    timeout_sec: float = 12.0,
    lang: str = "",
) -> Dict[str, Any]:
    """
    純唯讀輕量測試 Google 試算表／Apps Script Webhook 連線（僅走 doGet 或公開匯出，絕不修改試算表資料），
    嚴格遵守僅本機模式並遮罩共享密鑰與敏感查詢參數。
    回傳 {"ok", "category", "row_count", "elapsed_ms", "message"}。
    """
    eff_local_only = (
        bool(local_only)
        if local_only is not None
        else False
    ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")
    if eff_local_only:
        return {
            "ok": False,
            "category": "local_only_blocked",
            "row_count": 0,
            "elapsed_ms": 0,
            "message": t("sheet.test_local_only_blocked"),
        }

    s_url = str(sheet_url or "").strip()
    w_url = str(webhook_url or "").strip()
    sec = str(webhook_secret or "").strip()
    s_name = str(sheet_name or "").strip()

    if not w_url and not s_url:
        return {
            "ok": False,
            "category": "invalid_url",
            "row_count": 0,
            "elapsed_ms": 0,
            "message": t("sheet.test_invalid_url"),
        }

    t0 = time.monotonic()
    try:
        if w_url:
            if not is_apps_script_webhook_url(w_url):
                return {
                    "ok": False,
                    "category": "invalid_url",
                    "row_count": 0,
                    "elapsed_ms": 0,
                    "message": t("sheet.test_invalid_url"),
                }
            gid = ""
            if s_url:
                parsed_gid = parse_google_sheet_id_gid(s_url)
                if parsed_gid:
                    gid = parsed_gid[1]
            rows = load_rows_from_apps_script_webhook(
                w_url,
                webhook_secret=sec,
                sheet_name=s_name,
                gid=gid,
                timeout_sec=timeout_sec,
                lang=lang,
            )
        elif is_apps_script_webhook_url(s_url):
            rows = load_rows_from_apps_script_webhook(
                s_url,
                webhook_secret=sec,
                sheet_name=s_name,
                timeout_sec=timeout_sec,
                lang=lang,
            )
        elif parse_google_sheet_id_gid(s_url):
            rows = load_rows_from_google_sheet(
                s_url,
                timeout_sec=timeout_sec,
                webhook_secret=sec,
                lang=lang,
            )
        else:
            return {
                "ok": False,
                "category": "invalid_url",
                "row_count": 0,
                "elapsed_ms": 0,
                "message": t("sheet.test_invalid_url"),
            }

        elapsed_ms = int(round((time.monotonic() - t0) * 1000))
        return {
            "ok": True,
            "category": "ok",
            "row_count": len(rows),
            "elapsed_ms": elapsed_ms,
            "message": t("sheet.test_ok", rows=len(rows), ms=elapsed_ms),
        }
    except Exception as exc:
        elapsed_ms = int(round((time.monotonic() - t0) * 1000))
        safe_msg = _mask_sheet_secret(str(exc), sec)
        low = safe_msg.lower()

        if any(m in low for m in ("密鑰", "secret", "invalid secret", "wrong secret", "unauthorized")):
            cat = "secret_error"
            msg = t("sheet.test_secret_error")
        elif any(
            m in low
            for m in (
                "找不到工作表",
                "找不到目標工作表",
                "找不到頁籤",
                "sheet not found",
                "worksheet not found",
                "no sheet named",
                "tab not found",
            )
        ):
            cat = "sheet_not_found"
            msg = t("sheet.test_sheet_not_found")
        elif isinstance(exc, _PublicSheetAuthError) or any(
            m in low
            for m in (
                "http 401",
                "http 403",
                "權限不足",
                "登入頁",
                "accounts.google.com",
                "誰可以存取",
                "401",
                "403",
            )
        ):
            cat = "auth_error"
            msg = t("sheet.test_auth_error")
        elif isinstance(exc, ValueError) or any(
            m in low for m in ("無效的 apps script", "無法解析試算表網址")
        ):
            cat = "invalid_url"
            msg = t("sheet.test_invalid_url")
        elif isinstance(exc, (TimeoutError, socket.timeout, ssl.SSLError, urllib.error.URLError)) or any(
            m in low for m in ("timed out", "timeout", "無法連線", "getaddrinfo", "ssl", "connection")
        ):
            cat = "network_error"
            msg = t("sheet.test_network_error", detail=safe_msg[:160])
        else:
            cat = "unknown_error"
            msg = t("sheet.test_unknown_error", detail=safe_msg[:160])

        return {
            "ok": False,
            "category": cat,
            "row_count": 0,
            "elapsed_ms": elapsed_ms,
            "message": _mask_sheet_secret(msg, sec),
        }


def is_apps_script_webhook_url(url: str) -> bool:
    """判斷是否為 HTTPS Google Apps Script 網頁應用程式網址（相容 /macros/s/.../exec、/a/macros/.../exec 與 /a/<domain>/macros/s/.../exec）。"""
    u = (url or "").strip()
    if not u:
        return False
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if "@" in (parsed.netloc or ""):
        return False
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").rstrip("/")
    has_macro_path = (
        ("/macros/s/" in path)
        or ("/a/macros/" in path)
        or bool(re.search(r"/a/[^/]+/macros/s/", path))
    )
    return host in ("script.google.com", "script.googleusercontent.com") and has_macro_path and path.endswith(("/exec", "/dev"))


def parse_apps_script_response_json(raw_text: str, sheet_gid: str = "") -> Dict[str, Any]:
    """
    解析 Apps Script doGet 回傳的完整 UTF-8 JSON，回傳：
    {"rows": List[SheetTaskRow], "sheets": List[Dict[str, str]], "detected_columns": Dict[str, int], "sheet": str, "gid": str}
    完整相容新版回傳之 `sheets`（可用分頁清單）與 `detectedColumns`，以及舊版二維陣列與物件格式。
    """
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            tr_log("Apps Script 回傳的內容不是有效的 JSON 格式；請確認已將最新腳本部署為網頁應用程式並包含 doGet(e) 函式。")
        ) from exc

    raw_rows: Any = None
    raw_links: Any = None
    raw_formulas: Any = None
    raw_row_meta: Any = None
    raw_sheets: List[Dict[str, str]] = []
    detected_cols: Dict[str, int] = {}
    sheet_name_out = ""
    eff_gid = str(sheet_gid or "")

    if isinstance(data, dict):
        if data.get("ok") is False:
            err_msg = str(data.get("error") or "權限或密鑰驗證失敗").strip()
            if "密鑰" in err_msg or "secret" in err_msg.lower() or "シークレット" in err_msg or "시크릿" in err_msg:
                raise RuntimeError(tr_log(f"私人試算表讀取遭拒：{err_msg}"))
            raise RuntimeError(tr_log(f"Apps Script 回報錯誤：{err_msg}"))
        raw_rows = data.get("rows")
        raw_links = data.get("links")
        raw_formulas = data.get("formulas")
        raw_row_meta = data.get("rowMeta")
        sheet_name_out = str(data.get("sheet") or "").strip()
        if data.get("gid") is not None and str(data.get("gid")).strip():
            eff_gid = str(data.get("gid")).strip()
        if isinstance(data.get("sheets"), list):
            for sh_it in data["sheets"]:
                if isinstance(sh_it, str) and not is_system_sheet_name(sh_it):
                    raw_sheets.append({"name": sh_it, "gid": ""})
                elif isinstance(sh_it, dict):
                    nm = str(sh_it.get("name") or "").strip()
                    if nm and not is_system_sheet_name(nm):
                        raw_sheets.append({"name": nm, "gid": str(sh_it.get("gid") or "")})
        if isinstance(data.get("detectedColumns"), dict):
            for k, v in data["detectedColumns"].items():
                try:
                    detected_cols[str(k)] = int(v or 0)
                except (TypeError, ValueError):
                    pass
    elif isinstance(data, list):
        raw_rows = data
    else:
        raise RuntimeError(tr_log("Apps Script 回傳的 JSON 格式不符（須為二維陣列或含 rows 陣列之物件）。"))

    if not isinstance(raw_rows, list):
        raise RuntimeError(tr_log("Apps Script 回傳資料缺少 rows 陣列。"))

    # 相容物件列陣列（每列為 dict 且含 hyperlink / hyperlinkFormula）
    if raw_rows and all(isinstance(r, dict) for r in raw_rows):
        headers: List[str] = []
        for rd in raw_rows:
            for k in rd.keys():
                if k not in ("hyperlink", "hyperlinkFormula", "rowIndex") and k not in headers:
                    headers.append(str(k))
        text_grid = [headers] + [["" if rd.get(h) is None else str(rd.get(h)) for h in headers] for rd in raw_rows]
        meta_list: List[Dict[str, Any]] = [{}] + [
            {
                "hyperlink": str(rd.get("hyperlink") or ""),
                "hyperlinkFormula": str(rd.get("hyperlinkFormula") or ""),
            }
            for rd in raw_rows
        ]
        parsed_rows = _parse_grid_to_rows(text_grid, row_meta=meta_list, sheet_gid=eff_gid)
        return {
            "rows": parsed_rows,
            "sheets": raw_sheets,
            "detected_columns": detected_cols,
            "sheet": sheet_name_out,
            "gid": eff_gid,
        }

    text_grid = [
        ["" if cell is None else str(cell) for cell in r]
        for r in raw_rows
        if isinstance(r, list)
    ]
    link_grid: Optional[List[List[str]]] = None
    if isinstance(raw_links, list) and len(raw_links) == len(text_grid):
        link_grid = [
            ["" if cell is None else str(cell) for cell in r]
            for r in raw_links
            if isinstance(r, list)
        ]
        if len(link_grid) != len(text_grid):
            link_grid = None

    formula_grid: Optional[List[List[str]]] = None
    if isinstance(raw_formulas, list) and len(raw_formulas) == len(text_grid):
        formula_grid = [
            ["" if cell is None else str(cell) for cell in r]
            for r in raw_formulas
            if isinstance(r, list)
        ]
        if len(formula_grid) != len(text_grid):
            formula_grid = None

    row_meta: Optional[List[Dict[str, Any]]] = None
    if isinstance(raw_row_meta, list) and len(raw_row_meta) == len(text_grid):
        row_meta = [item if isinstance(item, dict) else {} for item in raw_row_meta]

    parsed_rows = _parse_grid_to_rows(
        text_grid,
        link_grid=link_grid,
        formula_grid=formula_grid,
        row_meta=row_meta,
        sheet_gid=eff_gid,
    )
    return {
        "rows": parsed_rows,
        "sheets": raw_sheets,
        "detected_columns": detected_cols,
        "sheet": sheet_name_out,
        "gid": eff_gid,
    }


def parse_apps_script_rows_json(raw_text: str, sheet_gid: str = "") -> List[SheetTaskRow]:
    """
    解析 Apps Script doGet 回傳的 UTF-8 JSON 資料列，並轉為與 CSV／XLSX 一致的 SheetTaskRow 清單。
    """
    return list(parse_apps_script_response_json(raw_text, sheet_gid=sheet_gid)["rows"])


def load_rows_from_apps_script_webhook(
    webhook_url: str,
    webhook_secret: str = "",
    sheet_name: str = "",
    gid: str = "",
    timeout_sec: float = 20.0,
    log: Optional[Callable[[str], None]] = None,
    lang: str = "",
) -> List[SheetTaskRow]:
    """透過 Google Apps Script Webhook（doGet）與共享密鑰線上讀取私人 Google 試算表。"""
    import os
    if os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1":
        raise RuntimeError(tr_log("🔒 目前已啟用「僅本機模式」，已攔截遠端 Apps Script 私人試算表讀取。"))
    base_url = (webhook_url or "").strip()
    if not is_apps_script_webhook_url(base_url):
        raise ValueError(tr_log("無效的 Apps Script 網頁應用程式網址（須為 https://script.google.com/macros/s/.../exec 或 /a/macros/.../exec）。"))

    sp = urllib.parse.urlsplit(base_url)
    q_pairs = [(k, v) for k, v in urllib.parse.parse_qsl(sp.query, keep_blank_values=True) if k not in ("secret",)]
    sec = (webhook_secret or "").strip()
    if sec:
        q_pairs.append(("secret", sec))
    if (sheet_name or "").strip() and not any(k == "sheet" for k, _ in q_pairs):
        q_pairs.append(("sheet", sheet_name.strip()))
    if (gid or "").strip() and not any(k == "gid" for k, _ in q_pairs):
        q_pairs.append(("gid", gid.strip()))
    eff_lang = (lang or "").strip() or get_language()
    if eff_lang and not any(k == "lang" for k, _ in q_pairs):
        q_pairs.append(("lang", eff_lang))
    req_url = urllib.parse.urlunsplit((sp.scheme, sp.netloc, sp.path, urllib.parse.urlencode(q_pairs), ""))

    req = urllib.request.Request(req_url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        err_snippet = ""
        try:
            err_snippet = _mask_sheet_secret(exc.read()[:180].decode("utf-8", errors="ignore").replace("\n", " ").strip(), sec)
        except Exception:
            pass
        safe_reason = _mask_sheet_secret(str(exc.reason), sec)
        if log:
            log(tr_log(f"[試算表讀取] 通道：Apps Script Webhook｜HTTP {exc.code}｜摘要：{err_snippet or safe_reason}"))
        if exc.code in (401, 403):
            raise RuntimeError(
                tr_log(f"無法透過 Apps Script Webhook 讀取私人試算表（HTTP {exc.code} 權限不足）。\n"
                "請確認 Apps Script 部署設定須為「執行身分：我」、「誰可以存取：所有人」，且修改程式碼後須選擇「新版本」重新部署（網址結尾須為 /exec）。")
            ) from exc
        raise RuntimeError(tr_log(f"透過 Apps Script Webhook 讀取私人試算表失敗（HTTP {exc.code}）：{safe_reason}")) from exc
    except Exception as exc:
        safe_exc = _mask_sheet_secret(str(exc), sec)
        if log:
            log(tr_log(f"[試算表讀取] 通道：Apps Script Webhook｜連線異常｜摘要：{safe_exc}"))
        raise RuntimeError(tr_log(f"無法連線讀取 Apps Script 私人試算表：{safe_exc}")) from exc

    text = raw.decode("utf-8", errors="replace").strip()
    low_head = text[:800].lower()
    if "<html" in low_head or "<!doctype html" in low_head:
        snippet = text[:160].replace("\n", " ").strip()
        if log:
            log(tr_log(f"[試算表讀取] 通道：Apps Script Webhook｜HTTP 200（非 JSON 網頁）｜摘要：{snippet}"))
        if "doget" in low_head or "script function not found" in low_head or "找不到指令碼函式" in text[:800]:
            raise RuntimeError(
                tr_log("此 Apps Script 尚未部署 doGet(e) 讀取函式！\n"
                "請點擊「📋 複製回寫腳本」取得含 doGet(e) 的新版範本，貼回 Apps Script 並點「部署 → 管理部署作業 → 建立新版本」後再試。")
            )
        if "accounts.google.com" in low_head:
            raise RuntimeError(
                tr_log("Apps Script 網頁應用程式尚未開放存取權限（被導向 Google 登入頁）。\n"
                "請確認 Apps Script 部署設定須為「執行身分：我」、「誰可以存取：所有人」，且修改程式碼後須選擇「新版本」重新部署。")
            )
        raise RuntimeError(tr_log("Apps Script 回傳了非 JSON 網頁內容，請確認部署網址結尾為 /exec 並已選擇「新版本」重新部署最新腳本。"))

    return parse_apps_script_rows_json(text, sheet_gid=gid)


def load_rows_from_google_sheet(
    sheet_url: str,
    timeout_sec: float = 20.0,
    webhook_secret: str = "",
    webhook_url: str = "",
    log: Optional[Callable[[str], None]] = None,
    lang: str = "",
) -> List[SheetTaskRow]:
    """
    線上讀取 Google 試算表：
    - 若來源貼上的是 Apps Script 網頁應用程式網址（/macros/s/.../exec 或 /a/macros/.../exec），
      直接走 doGet 端點並夾帶 webhook_secret，無需公開試算表即可讀取私人表單。
    - 若來源為標準 Google 試算表網址（docs.google.com/spreadsheets/...）：
      先嘗試公開匯出（優先 xlsx 保留超連結，失敗退回 csv）；若遇 HTTP 401/403 或登入頁且有提供有效的
      Apps Script webhook_url，自動降級改走 Apps Script doGet（自動帶入原試算表 gid 與密鑰）。
    """
    import os
    if os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1":
        raise RuntimeError(tr_log("🔒 目前已啟用「僅本機模式」，已攔截遠端 Google 試算表讀取。"))
    clean_sheet_url = (sheet_url or "").strip()
    clean_webhook_url = (webhook_url or "").strip()
    if is_apps_script_webhook_url(clean_sheet_url):
        if log:
            log(tr_log("[試算表讀取] 通道：Apps Script Webhook（doGet 私人表單讀取）"))
        return load_rows_from_apps_script_webhook(
            clean_sheet_url,
            webhook_secret=webhook_secret,
            timeout_sec=timeout_sec,
            log=log,
            lang=lang,
        )
    parsed = parse_google_sheet_id_gid(clean_sheet_url)
    if not parsed:
        raise ValueError(
            tr_log("無法解析試算表網址，請貼上公開 Google 試算表（docs.google.com/spreadsheets/d/...）"
            "或 Apps Script 私人讀取網址（script.google.com/macros/s/.../exec）。")
        )
    _sheet_id, gid = parsed
    xlsx_url = build_google_sheet_xlsx_url(clean_sheet_url)
    csv_url = build_google_sheet_csv_url(clean_sheet_url)

    def _fetch(u: str) -> bytes:
        req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            err_snippet = ""
            try:
                err_snippet = _mask_sheet_secret(exc.read()[:140].decode("utf-8", errors="ignore").replace("\n", " ").strip(), webhook_secret)
            except Exception:
                pass
            safe_reason = _mask_sheet_secret(str(exc.reason), webhook_secret)
            if log:
                log(tr_log(f"[試算表讀取] 通道：公開試算表匯出｜HTTP {exc.code}｜摘要：{err_snippet or safe_reason}"))
            if exc.code in (401, 403):
                raise _PublicSheetAuthError(
                    f"無法讀取此 Google 試算表（權限不足 {exc.code}）。請在 Google 試算表右上角「共用」設為「知道連結的使用者皆可檢視」，"
                    "或於下方填入 Apps Script Webhook 網址與密鑰以維持私人權限讀取。"
                ) from exc
            raise RuntimeError(tr_log(f"讀取 Google 試算表失敗（HTTP {exc.code}）：{safe_reason}")) from exc
        except Exception as exc:
            safe_exc = _mask_sheet_secret(str(exc), webhook_secret)
            if log:
                log(tr_log(f"[試算表讀取] 通道：公開試算表匯出｜連線異常｜摘要：{safe_exc}"))
            raise RuntimeError(tr_log(f"無法連線讀取 Google 試算表：{safe_exc}")) from exc

        head_txt = raw[:400].decode("utf-8", errors="ignore").lower()
        if "<html" in head_txt and "accounts.google.com" in head_txt:
            if log:
                log(tr_log("[試算表讀取] 通道：公開試算表匯出｜HTTP 200（導向 Google 登入頁）｜摘要：私人權限試算表"))
            raise _PublicSheetAuthError(
                "此 Google 試算表目前為私人權限；請改為「知道連結的使用者皆可檢視」，"
                "或於下方填入 Apps Script Webhook 網址與密鑰以維持私人權限讀取。"
            )
        return raw

    try:
        if xlsx_url:
            try:
                raw_xlsx = _fetch(xlsx_url)
                if raw_xlsx[:2] == b"PK":  # 標準 ZIP/XLSX 標頭
                    text_grid, link_grid = _read_xlsx_with_links(raw_xlsx)
                    rows = _parse_grid_to_rows(text_grid, link_grid=link_grid, sheet_gid=gid)
                    if rows:
                        return rows
            except _PublicSheetAuthError:
                raise
            except RuntimeError:
                raise
            except Exception:
                pass

        if csv_url:
            raw_csv = _fetch(csv_url)
            return load_rows_from_csv_bytes(raw_csv, sheet_gid=gid)
        return []
    except _PublicSheetAuthError:
        if is_apps_script_webhook_url(clean_webhook_url):
            if log:
                log(
                    tr_log(f"[試算表讀取] 公開試算表匯出遭私人權限拒絕，自動改走 Apps Script Webhook（doGet，gid={gid or '預設'}）讀取...")
                )
            return load_rows_from_apps_script_webhook(
                clean_webhook_url,
                webhook_secret=webhook_secret,
                gid=gid,
                timeout_sec=timeout_sec,
                log=log,
                lang=lang,
            )
        raise


def _escape_csv_formula_cell(value: Any) -> Any:
    """防範試算表公式注入（CSV / Formula Injection）：對危險前綴字元前置單引號跳脫。"""
    if not isinstance(value, str) or not value:
        return value
    stripped = value.lstrip(" \t\r\n")
    if value[0] in ("\t", "\r", "\n") or (stripped and stripped[0] in ("=", "+", "-", "@")):
        return "'" + value
    return value


def export_rows_to_csv(rows: Sequence[SheetTaskRow], out_path: Path) -> Path:
    """將批次結果與 AI 登記的時間軸輸出為 UTF-8-SIG CSV（Windows Excel 直接雙擊開啟絕不亂碼，且內建防公式注入）"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(STANDARD_EXPORT_HEADERS)
        for r in rows:
            writer.writerow([_escape_csv_formula_cell(cell) for cell in r.to_export_row()])
    return out_path


def _idx_to_col_letters(col_idx_0based: int) -> str:
    n = col_idx_0based + 1
    out = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(ord("A") + rem) + out
    return out


def _xml_escape(text: str, *, preserve_newlines: bool = False) -> str:
    raw = str(text or "")
    if preserve_newlines:
        raw = raw.replace("\r\n", "\n").replace("\r", "\n")
        s = "".join(ch for ch in raw if ch == "\n" or (ord(ch) >= 32 and ord(ch) != 127))
    else:
        s = _strip_control_chars(raw)
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """檢查 Symlink / NTFS 重解析點後，以同目錄暫存檔＋flush/fsync＋os.replace 原子寫入二進位檔。"""
    p = Path(target)
    if p.exists() or p.is_symlink():
        _check_safe_local_xlsx_path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.parent.exists():
        _check_safe_local_xlsx_path(p.parent)
    tmp_path = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, p)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        raise


_XLSX_STYLES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<fonts count="2">'
    '<font><sz val="11"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><name val="Calibri"/></font>'
    "</fonts>"
    '<fills count="2">'
    '<fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill>'
    "</fills>"
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="3">'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1">'
    '<alignment horizontal="left" vertical="center"/>'
    "</xf>"
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1">'
    '<alignment vertical="top" wrapText="1"/>'
    "</xf>"
    "</cellXfs>"
    "</styleSheet>"
)


def _write_xlsx_grid_atomic(
    out_path: Path,
    grid: Sequence[Sequence[str]],
    *,
    cell_links: Optional[Dict[Tuple[int, int], str]] = None,
    wrap_cols: Sequence[int] = (),
    col_widths: Optional[Dict[int, float]] = None,
    hidden_col_range: Optional[Tuple[int, int]] = None,
    sheet_name: str = "Stream List",
) -> Path:
    """
    純標準庫、零新增套件之安全原子 XLSX 寫出器：
    - 支援任意欄數、保留自訂欄位與所有儲存格超連結
    - 支援指定欄位套用 wrapText="1"（樣式索引 s="2"）
    - 支援凍結第 1 列（ySplit="1"）與隱藏／摺疊結果欄群組
    - 內建 Symlink／NTFS 重解析點檢查與原子寫入
    """
    wrap_set = set(int(c) for c in wrap_cols)
    links_map = cell_links or {}
    rels_entries: List[Tuple[str, str]] = []
    hyperlinks_xml: List[str] = []
    sheet_rows_xml: List[str] = []

    max_cols = max((len(r) for r in grid), default=0)
    if links_map:
        max_cols = max(max_cols, max(c for (_r, c) in links_map.keys()) + 1)

    def _inline_cell_xml(ref: str, val: str, style_idx: int = 0) -> str:
        safe_v = _xml_escape(val, preserve_newlines=True)
        s_attr = f' s="{style_idx}"' if style_idx > 0 else ""
        return f'<c r="{ref}"{s_attr} t="inlineStr"><is><t xml:space="preserve">{safe_v}</t></is></c>'

    for r_idx, row_vals in enumerate(grid):
        row_num = r_idx + 1
        cells_xml: List[str] = []
        for ci in range(max_cols):
            val = str(row_vals[ci]) if ci < len(row_vals) and row_vals[ci] is not None else ""
            col_let = _idx_to_col_letters(ci)
            ref = f"{col_let}{row_num}"
            st_idx = 1 if r_idx == 0 else (2 if ci in wrap_set else 0)
            cells_xml.append(_inline_cell_xml(ref, val, style_idx=st_idx))
            lk = _sanitize_http_url(links_map.get((r_idx, ci), ""))
            if lk:
                rid = f"rId{len(rels_entries) + 1}"
                rels_entries.append((rid, lk))
                hyperlinks_xml.append(f'<hyperlink ref="{ref}" r:id="{rid}"/>')
        sheet_rows_xml.append(f'<row r="{row_num}">{"".join(cells_xml)}</row>')

    widths_map = col_widths or {}
    col_defs: List[str] = []
    h_start, h_end = hidden_col_range if hidden_col_range is not None else (0, -1)
    ci_cur = 0
    while ci_cur < max_cols:
        col_1b = ci_cur + 1
        if h_start > 0 and h_start <= col_1b <= h_end:
            w_val = widths_map.get(col_1b, 24)
            col_defs.append(
                f'<col min="{h_start}" max="{h_end}" width="{w_val}" customWidth="1" hidden="1" outlineLevel="1" collapsed="1"/>'
            )
            ci_cur = h_end
            continue
        w_val = widths_map.get(col_1b, 22)
        style_attr = ' style="2"' if ci_cur in wrap_set else ""
        col_defs.append(f'<col min="{col_1b}" max="{col_1b}" width="{w_val}" customWidth="1"{style_attr}/>')
        ci_cur += 1

    cols_xml = f"<cols>{''.join(col_defs)}</cols>" if col_defs else ""
    hl_block = f"<hyperlinks>{''.join(hyperlinks_xml)}</hyperlinks>" if hyperlinks_xml else ""
    safe_sheet_name = _xml_escape(str(sheet_name or "Stream List")[:31]) or "Stream List"
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
        '<sheetFormatPr defaultRowHeight="20" outlineLevelCol="1"/>'
        f"{cols_xml}"
        f"<sheetData>{''.join(sheet_rows_xml)}</sheetData>"
        f"{hl_block}"
        "</worksheet>"
    )
    sheet_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(
            f'<Relationship Id="{rid}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
            f'Target="{_xml_escape(url)}" TargetMode="External"/>'
            for rid, url in rels_entries
        )
        + "</Relationships>"
    )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        "</Types>"
    )
    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{safe_sheet_name}" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        "</Relationships>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml)
        zf.writestr("_rels/.rels", root_rels_xml)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml)
        zf.writestr("xl/styles.xml", _XLSX_STYLES_XML)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
        if rels_entries:
            zf.writestr("xl/worksheets/_rels/sheet1.xml.rels", sheet_rels_xml)

    _atomic_write_bytes(out_path, buf.getvalue())
    return out_path


def export_rows_to_xlsx(
    rows: Sequence[SheetTaskRow],
    out_path: Path,
    *,
    hide_result_cols: bool = True,
) -> Path:
    """
    零依賴輸出標準 4 核心欄 .xlsx 試算表（向下相容既有匯出結構）：
    - 核心 4 欄（狀態｜直播名稱或網址｜時間軸（選填）｜分類（選填））放最前面，預設可見；
    - 後方 4 欄結果欄（審核狀態｜空降預覽連結｜摘要｜輸出檔案）於 <col> 設定 hidden="1" outlineLevel="1"；
    - 時間軸欄自動啟用 wrapText="1"，直播名稱儲存格內嵌合法 http(s) 超連結，並採原子寫入。
    """
    grid: List[List[str]] = [list(STANDARD_EXPORT_HEADERS)]
    cell_links: Dict[Tuple[int, int], str] = {}
    for r_i, r in enumerate(rows, start=1):
        safe_u = _sanitize_http_url(r.url)
        clean_t = (r.title or "").strip()
        stream_disp = clean_t if (clean_t and safe_u) else (safe_u or clean_t)
        if safe_u:
            cell_links[(r_i, 1)] = safe_u
        start_s = extract_first_start_sec(r.time_range)
        preview_url = (
            _sanitize_http_url(build_timestamp_jump_url(safe_u, start_s))
            if (safe_u and start_s is not None)
            else safe_u
        )
        if preview_url:
            cell_links[(r_i, 5)] = preview_url
        rev = (r.review_status or "").strip()
        grid.append([
            str(_escape_csv_formula_cell(r.status) or ""),
            str(_escape_csv_formula_cell(stream_disp) or ""),
            str(_escape_csv_formula_cell(r.time_range) or ""),
            str(_escape_csv_formula_cell(r.group) or ""),
            str(_escape_csv_formula_cell(rev) or ""),
            str(_escape_csv_formula_cell(preview_url) or ""),
            str(_escape_csv_formula_cell(r.summary) or ""),
            str(_escape_csv_formula_cell(r.output_file) or ""),
        ])

    return _write_xlsx_grid_atomic(
        out_path,
        grid,
        cell_links=cell_links,
        wrap_cols=(2,),
        col_widths={1: 14, 2: 42, 3: 32, 4: 16, 5: 24, 6: 24, 7: 24, 8: 24},
        hidden_col_range=(5, 8) if hide_result_cols else None,
        sheet_name="批次清單",
    )


def export_official_template_xlsx(
    out_path: Path,
    rows: Optional[Sequence[SheetTaskRow]] = None,
    *,
    hide_result_cols: bool = True,
    sheet_name: str = "Stream List",
) -> Path:
    """
    純標準庫匯出與官方國際通用範本《For VTPulse use》精準對齊之本機 .xlsx 範本：
    - A1 刻意留空（保留給狀態下拉膠囊）
    - B1 = 直播名稱/Stream Title（含外部超連結）
    - C1 = 直播日期/Stream Date
    - D1 = 時間軸/Timestamps（套用 wrapText="1"，支援一場一列多行換行 \\n 時間軸）
    - E1:H1 = 結果欄（審核狀態／空降預覽連結／摘要／輸出檔案），預設 hidden="1" outlineLevel="1" collapsed="1"
    - 凍結第 1 列（freezePanes），遵守防 Symlink／NTFS 重解析點與原子寫入。
    """
    eff_rows = list(rows) if rows is not None else _build_sample_rows()
    grid: List[List[str]] = [list(OFFICIAL_TEMPLATE_HEADERS)]
    cell_links: Dict[Tuple[int, int], str] = {}
    for r_i, r in enumerate(eff_rows, start=1):
        safe_u = _sanitize_http_url(r.url)
        clean_t = (r.title or "").strip()
        stream_disp = clean_t if (clean_t and safe_u) else (safe_u or clean_t)
        if safe_u:
            cell_links[(r_i, 1)] = safe_u
        start_s = extract_first_start_sec(r.time_range)
        preview_url = (
            _sanitize_http_url(build_timestamp_jump_url(safe_u, start_s))
            if (safe_u and start_s is not None)
            else safe_u
        )
        if preview_url:
            cell_links[(r_i, 5)] = preview_url
        rev = (r.review_status or "").strip()
        date_val = normalize_stream_date_str(r.stream_date)
        ts_val = str(r.time_range or "").replace("\r\n", "\n").replace("\r", "\n")
        grid.append([
            str(_escape_csv_formula_cell(r.status) or ""),
            str(_escape_csv_formula_cell(stream_disp) or ""),
            str(_escape_csv_formula_cell(date_val) or ""),
            str(_escape_csv_formula_cell(ts_val) or ""),
            str(_escape_csv_formula_cell(rev) or ""),
            str(_escape_csv_formula_cell(preview_url) or ""),
            str(_escape_csv_formula_cell(r.summary) or ""),
            str(_escape_csv_formula_cell(r.output_file) or ""),
        ])

    return _write_xlsx_grid_atomic(
        out_path,
        grid,
        cell_links=cell_links,
        wrap_cols=(3,),
        col_widths={1: 14, 2: 44, 3: 18, 4: 46, 5: 24, 6: 24, 7: 24, 8: 24},
        hidden_col_range=(5, 8) if hide_result_cols else None,
        sheet_name=sheet_name,
    )


def upsert_streams_to_local_xlsx(
    xlsx_path: Path,
    streams: Sequence[Any],
    *,
    hide_result_cols: bool = True,
) -> Dict[str, int]:
    """
    無損原位更新本機 .xlsx（支援《For VTPulse use》、改語言、換欄序與穿插自訂欄）：
    - 同場防重複比對優先序：① URL / video_id / stream_key → ② 直播名稱＋直播日期 → ③ 新增一列
    - 一場一列，將多筆時間軸合併為多行換行（\\n）字串寫入時間軸欄並啟用 wrapText="1"
    - 原位更新絕不覆蓋或清空 A 欄既有狀態、B 欄既有標題與超連結，以及使用者自行新增的自訂欄位（如「剪輯師」、「備註」）。
    """
    p = Path(xlsx_path)
    if not p.is_file():
        raise FileNotFoundError(tr_log(f"找不到表格檔案：{p}"))

    text_grid, link_grid = _read_xlsx_with_links(p)
    if not text_grid:
        text_grid = [list(OFFICIAL_TEMPLATE_HEADERS)]
        link_grid = [[""] * len(OFFICIAL_TEMPLATE_HEADERS)]

    hdr_idx, col_map = _detect_header_row_and_columns(text_grid)
    if hdr_idx < 0:
        hdr_idx = 0
        col_map = {"status": 0, "stream_source": 1, "stream_date": 2, "time_range": 3}

    max_cols = max((len(r) for r in text_grid), default=4)
    grid: List[List[str]] = [
        [str(r[c]) if c < len(r) else "" for c in range(max_cols)]
        for r in text_grid
    ]
    cell_links: Dict[Tuple[int, int], str] = {}
    for r_i, l_row in enumerate(link_grid):
        for c_i, lk in enumerate(l_row):
            safe_lk = _sanitize_http_url(lk)
            if safe_lk:
                cell_links[(r_i, c_i)] = safe_lk

    title_ci = col_map.get("stream_source", col_map.get("title", col_map.get("url", 1)))
    date_ci = col_map.get("stream_date")
    time_ci = col_map.get("time_range")
    if time_ci is None:
        time_ci = max_cols
        max_cols += 1
        for r_i, r_vals in enumerate(grid):
            r_vals.append("時間軸/Timestamps" if r_i == hdr_idx else "")
        col_map["time_range"] = time_ci

    existing_rows = _parse_grid_to_rows(text_grid, link_grid=link_grid)
    updated_cnt = 0
    inserted_cnt = 0

    for item in streams:
        if isinstance(item, SheetTaskRow):
            st_url = _sanitize_http_url(item.url)
            st_title = str(item.title or "").strip()
            st_date = normalize_stream_date_str(item.stream_date)
            st_key = ""
            st_ts = format_stream_timestamps_multiline([item.time_range]) if item.time_range else ""
        elif isinstance(item, dict):
            st_url = _sanitize_http_url(str(item.get("url") or ""))
            st_title = str(item.get("title") or "").strip()
            st_date = normalize_stream_date_str(str(item.get("stream_date") or ""))
            st_key = str(item.get("stream_key") or item.get("video_id") or "").strip()
            raw_ts = item.get("timestamps", item.get("time_range", ""))
            if isinstance(raw_ts, (list, tuple)):
                st_ts = format_stream_timestamps_multiline(raw_ts)
            else:
                st_ts = format_stream_timestamps_multiline([str(raw_ts or "")])
        else:
            continue

        match_idx = find_matching_stream_row_index(
            existing_rows,
            url=st_url,
            title=st_title,
            stream_date=st_date,
            stream_key=st_key,
        )
        safe_ts = str(_escape_csv_formula_cell(st_ts) or "")
        if match_idx is not None:
            grid_r_idx = max(hdr_idx + 1, existing_rows[match_idx].row_index - 1)
            while len(grid) <= grid_r_idx:
                grid.append([""] * max_cols)
            grid[grid_r_idx][time_ci] = safe_ts
            existing_rows[match_idx].time_range = st_ts
            updated_cnt += 1
        else:
            new_row = [""] * max_cols
            new_grid_idx = len(grid)
            disp_t = st_title if (st_title and st_url) else (st_url or st_title)
            new_row[title_ci] = str(_escape_csv_formula_cell(disp_t) or "")
            if st_url:
                cell_links[(new_grid_idx, title_ci)] = st_url
            if date_ci is not None and st_date:
                new_row[date_ci] = str(_escape_csv_formula_cell(st_date) or "")
            new_row[time_ci] = safe_ts
            grid.append(new_row)
            existing_rows.append(
                SheetTaskRow(
                    row_index=new_grid_idx + 1,
                    url=st_url,
                    title=st_title,
                    stream_date=st_date,
                    time_range=st_ts,
                )
            )
            inserted_cnt += 1

    # 僅在尾端確實為結果欄群組（例如 E:H 審核狀態..輸出檔案）時套用隱藏群組
    hidden_range: Optional[Tuple[int, int]] = None
    if hide_result_cols and hdr_idx < len(grid):
        rev_ci = col_map.get("review_status")
        if rev_ci is not None and rev_ci >= 4:
            trailing_all_results = all(
                _normalize_header_name(grid[hdr_idx][c]) in ("review_status", "preview_link", "summary", "output_file")
                for c in range(rev_ci, max_cols)
            )
            if trailing_all_results:
                hidden_range = (rev_ci + 1, max_cols)

    widths: Dict[int, float] = {}
    for c_i in range(max_cols):
        if c_i == title_ci:
            widths[c_i + 1] = 44
        elif c_i == time_ci:
            widths[c_i + 1] = 46
        elif date_ci is not None and c_i == date_ci:
            widths[c_i + 1] = 18
        elif c_i == col_map.get("status"):
            widths[c_i + 1] = 14
        else:
            widths[c_i + 1] = 22

    _write_xlsx_grid_atomic(
        p,
        grid,
        cell_links=cell_links,
        wrap_cols=(time_ci,),
        col_widths=widths,
        hidden_col_range=hidden_range,
        sheet_name="Stream List",
    )
    return {"updated": updated_cnt, "inserted": inserted_cnt, "total": updated_cnt + inserted_cnt}


def _build_sample_rows() -> List[SheetTaskRow]:
    return [
        SheetTaskRow(
            row_index=2,
            status="待處理",
            group="雜談精華",
            stream_date="2026-12-30",
            url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            time_range="00:00:30-00:01:00 開場精華\n00:02:15-00:03:00 爆笑段落",
            title="2026/12/30 雜談直播（有填時間軸→自動指定時間軸）",
            summary="有填時間軸時，自動判定為指定時間軸並依區間下載裁切",
        ),
        SheetTaskRow(
            row_index=3,
            status="待處理",
            group="歌回",
            stream_date="2026-12-31",
            url="https://www.youtube.com/watch?v=jNQXAC9IVRw",
            time_range="",
            title="2026/12/31 歌回直播（時間軸留空→自動 AI 找精華）",
            summary="時間軸留空時，自動判定為 AI 找精華並將時間軸與摘要回寫至後方結果欄",
        ),
    ]


def create_sample_sheet_csv(out_path: Path) -> Path:
    """產生一份精簡 4 核心欄優先、結果欄後置之標準 CSV 範例表格。"""
    return export_rows_to_csv(_build_sample_rows(), out_path)


def create_sample_sheet_xlsx(out_path: Path) -> Path:
    """產生與官方範本《For VTPulse use》精準對齊（A1 留空、B1:D1 雙語表頭、D 欄自動換行、結果欄預設隱藏）之本機 .xlsx 範本。"""
    return export_official_template_xlsx(out_path, _build_sample_rows(), hide_result_cols=True)


def build_webhook_upsert_payload(
    streams: Sequence[Any],
    *,
    sheet_name: str = "",
    gid: str = "",
    secret: str = "",
    lang: str = "",
    insert_position: str = "bottom",
) -> Tuple[Dict[str, Any], str]:
    """
    組裝送往 Google Apps Script doPost 的一場一列智慧寫入（mode="upsert_stream"）JSON payload：
    - 同場防重複依 URL / video_id / stream_key → 直播名稱＋日期比對，原位僅更新時間軸欄（自動換行）與選配結果欄
    - 絕不覆蓋 A 欄既有狀態與下拉驗證、B 欄既有標題與超連結，以及使用者自行新增的自訂欄位。
    """
    out_streams: List[Dict[str, Any]] = []
    for item in streams:
        if isinstance(item, SheetTaskRow):
            if item.mode == "已登記精華":
                continue
            safe_u = _sanitize_http_url(item.url)
            ts_multi = format_stream_timestamps_multiline([item.time_range]) if item.time_range else ""
            preview_f = build_preview_hyperlink_formula(safe_u, ts_multi) if (safe_u and ts_multi) else ""
            entry: Dict[str, Any] = {
                "url": safe_u,
                "video_id": extract_canonical_stream_id(safe_u),
                "title": str(_escape_csv_formula_cell(item.title) or ""),
                "stream_date": normalize_stream_date_str(item.stream_date),
                "timestamps": str(_escape_csv_formula_cell(ts_multi) or ""),
            }
            if preview_f:
                entry["preview_link"] = preview_f
            if (item.summary or "").strip():
                entry["summary"] = str(_escape_csv_formula_cell(item.summary) or "")
            if (item.output_file or "").strip():
                entry["output_file"] = str(_escape_csv_formula_cell(item.output_file) or "")
            if (item.review_status or "").strip():
                entry["review_status"] = str(_escape_csv_formula_cell(item.review_status) or "")
            out_streams.append(entry)
        elif isinstance(item, dict):
            safe_u = _sanitize_http_url(str(item.get("url") or ""))
            raw_ts = item.get("timestamps", item.get("time_range", ""))
            ts_multi = (
                format_stream_timestamps_multiline(raw_ts)
                if isinstance(raw_ts, (list, tuple))
                else format_stream_timestamps_multiline([str(raw_ts or "")])
            )
            entry = {
                "url": safe_u,
                "video_id": str(item.get("video_id") or extract_canonical_stream_id(safe_u)),
                "stream_key": str(item.get("stream_key") or ""),
                "title": str(_escape_csv_formula_cell(str(item.get("title") or "")) or ""),
                "stream_date": normalize_stream_date_str(str(item.get("stream_date") or "")),
                "timestamps": str(_escape_csv_formula_cell(ts_multi) or ""),
            }
            for opt_k in ("preview_link", "summary", "output_file", "review_status"):
                v = str(item.get(opt_k) or "").strip()
                if v:
                    if opt_k == "preview_link" and v.startswith("=HYPERLINK("):
                        entry[opt_k] = v
                    else:
                        entry[opt_k] = str(_escape_csv_formula_cell(v) or "")
            out_streams.append(entry)

    eff_lang = (lang or "").strip() or get_language()
    pos = "top" if str(insert_position or "").strip().lower() == "top" else "bottom"
    payload: Dict[str, Any] = {
        "mode": "upsert_stream",
        "sheet": (sheet_name or "").strip(),
        "gid": (gid or "").strip(),
        "lang": eff_lang,
        "insert_position": pos,
        "streams": out_streams,
    }
    sec = (secret or "").strip()
    if sec:
        payload["secret"] = sec
    desc = f"已以一場一列智慧對列寫入 {len(out_streams)} 場直播時間軸至線上試算表"
    return payload, desc


def push_streams_upsert_to_webhook(
    webhook_url: str,
    streams: Sequence[Any],
    *,
    sheet_name: str = "",
    gid: str = "",
    webhook_secret: str = "",
    lang: str = "",
    insert_position: str = "bottom",
    timeout_sec: float = 15.0,
) -> Tuple[bool, str]:
    """透過 Google Apps Script Webhook（mode="upsert_stream"）將一場一列多行時間軸安全同步回個人試算表。"""
    if os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1":
        return False, tr_log("🔒 目前已啟用「僅本機模式」，已攔截遠端 Webhook 回寫。")
    url = (webhook_url or "").strip()
    if not url:
        return False, tr_log("未設定回寫 Webhook 網址。")
    if not is_apps_script_webhook_url(url):
        return (
            False,
            tr_log("無效的 Apps Script 回寫網址（僅允許 HTTPS 的 https://script.google.com/macros/s/.../exec 或 /a/macros/.../exec）。"),
        )
    sec = (webhook_secret or "").strip()
    payload, action_desc = build_webhook_upsert_payload(
        streams,
        sheet_name=sheet_name,
        gid=gid,
        secret=sec,
        lang=lang,
        insert_position=insert_position,
    )
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            txt = resp.read().decode("utf-8", errors="ignore")
            try:
                parsed_resp = json.loads(txt)
                if isinstance(parsed_resp, dict) and parsed_resp.get("ok") is False:
                    safe_err = _mask_sheet_secret(str(parsed_resp.get("error") or txt[:80]), sec)
                    return False, f"回寫遭拒：{safe_err}"
            except Exception:
                pass
            return True, f"{action_desc}（回應：{_mask_sheet_secret(txt[:80], sec)}）"
    except urllib.error.HTTPError as exc:
        return False, f"回寫線上試算表失敗（HTTP {exc.code}）：{_mask_sheet_secret(str(exc.reason), sec)}"
    except Exception as exc:
        return False, f"回寫線上試算表失敗：{_mask_sheet_secret(str(exc), sec)}"


def build_webhook_update_payload(
    rows: Sequence[SheetTaskRow],
    *,
    clear_and_write: bool = False,
) -> Tuple[Dict[str, Any], str]:
    """
    組裝送往 Google Apps Script doPost 的回寫 JSON payload（純函式，便於離線測試驗證）：
    - 原位更新（update_cells）僅更新「狀態」、「時間軸（選填）」與後方結果欄（審核狀態／空降預覽連結／摘要／輸出檔案），
      採表頭名稱動態定位，絕不寫入或覆蓋「直播名稱或網址」儲存格及其超連結；
    - 同時保留 timeline_col_idx 作為舊版 Apps Script 向下相容欄位。
    """
    from i18n import tr_text as _tr_text

    cell_updates: List[Dict[str, Any]] = []
    for r in rows:
        if r.mode == "已登記精華" or r.row_index <= 1:
            continue
        if (r.time_range or "").strip():
            cell_updates.append({
                "row": r.row_index,
                "col": max(0, int(r.timeline_col_idx or 0)),
                "header": "時間軸（選填）",
                "aliases": list(_HEADER_ALIASES["time_range"]),
                "value": _escape_csv_formula_cell(r.time_range),
            })
        if (r.status or "").strip():
            cell_updates.append({
                "row": r.row_index,
                "col": 0,
                "header": "狀態",
                "aliases": list(_HEADER_ALIASES["status"]),
                "value": _escape_csv_formula_cell(r.status),
            })
        rev = (r.review_status or "").strip()
        if rev:
            cell_updates.append({
                "row": r.row_index,
                "col": 0,
                "header": "審核狀態",
                "aliases": list(_HEADER_ALIASES["review_status"]),
                "value": _escape_csv_formula_cell(_tr_text(rev)),
            })
        preview_formula = build_preview_hyperlink_formula(r.url, r.time_range)
        if preview_formula:
            safe_preview = (
                preview_formula
                if preview_formula.startswith("=HYPERLINK(")
                else _escape_csv_formula_cell(preview_formula)
            )
            cell_updates.append({
                "row": r.row_index,
                "col": 0,
                "header": "空降預覽連結",
                "aliases": list(_HEADER_ALIASES["preview_link"]),
                "value": safe_preview,
            })
        if (r.summary or "").strip():
            cell_updates.append({
                "row": r.row_index,
                "col": 0,
                "header": "摘要",
                "aliases": list(_HEADER_ALIASES["summary"]),
                "value": _escape_csv_formula_cell(r.summary),
            })
        if (r.output_file or "").strip():
            cell_updates.append({
                "row": r.row_index,
                "col": 0,
                "header": "輸出檔案",
                "aliases": list(_HEADER_ALIASES["output_file"]),
                "value": _escape_csv_formula_cell(r.output_file),
            })

    review_export_rows = [
        r.to_export_row(for_google_sheets=True)
        for r in rows
        if r.mode == "已登記精華"
    ]
    if cell_updates:
        gid = next((r.sheet_gid for r in rows if r.sheet_gid), "")
        payload: Dict[str, Any] = {
            "mode": "update_cells",
            "gid": gid,
            "updates": cell_updates,
        }
        if review_export_rows:
            payload["review_sheet_name"] = "精華審核清單"
            payload["review_headers"] = STANDARD_EXPORT_HEADERS
            payload["review_rows"] = review_export_rows
            action_desc = f"已原位精準回寫 {len(cell_updates)} 格結果與時間軸，並附加 {len(review_export_rows)} 筆空降預覽審核列至「精華審核清單」"
        else:
            action_desc = f"已原位精準回寫 {len(cell_updates)} 格結果與時間軸至原試算表"
        return payload, action_desc

    payload = {
        "clear_and_write": bool(clear_and_write),
        "rows": (
            [STANDARD_EXPORT_HEADERS] + [r.to_export_row(for_google_sheets=True) for r in rows]
            if clear_and_write
            else [r.to_export_row(for_google_sheets=True) for r in rows]
        ),
    }
    action_desc = f"已回寫 {len(rows)} 列（含空降預覽連結與審核欄）至線上試算表"
    return payload, action_desc


def push_rows_to_webhook(
    webhook_url: str,
    rows: Sequence[SheetTaskRow],
    clear_and_write: bool = False,
    timeout_sec: float = 15.0,
    webhook_secret: str = "",
    lang: str = "",
) -> Tuple[bool, str]:
    """
    將登記結果透過 Google Apps Script Webhook 回寫至線上 Google 試算表：
    - 若列資料帶有原始 row_index (>1)，自動採「原位精準回寫 (update_cells)」，
      依表頭名稱動態寫回狀態、時間軸與後方結果欄，完全不破壞原表「直播名稱或網址」超連結與格式！
    - 否則採整表寫出／附加模式。
    """
    import os
    if os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1":
        return False, tr_log("🔒 目前已啟用「僅本機模式」，已攔截遠端 Webhook 回寫。")
    url = (webhook_url or "").strip()
    if not url:
        return False, tr_log("未設定回寫 Webhook 網址。")
    if not is_apps_script_webhook_url(url):
        return (
            False,
            tr_log("無效的 Apps Script 回寫網址（僅允許 HTTPS 的 https://script.google.com/macros/s/.../exec 或 /a/macros/.../exec）。"),
        )

    payload, action_desc = build_webhook_update_payload(rows, clear_and_write=clear_and_write)

    sec = (webhook_secret or "").strip()
    if sec:
        payload["secret"] = sec
    eff_lang = (lang or "").strip() or get_language()
    if eff_lang:
        payload["lang"] = eff_lang
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            txt = resp.read().decode("utf-8", errors="ignore")
            try:
                parsed_resp = json.loads(txt)
                if isinstance(parsed_resp, dict) and parsed_resp.get("ok") is False:
                    safe_err = _mask_sheet_secret(str(parsed_resp.get("error") or txt[:80]), sec)
                    return False, f"回寫遭拒：{safe_err}"
            except Exception:
                pass
            return True, f"{action_desc}（回應：{_mask_sheet_secret(txt[:80], sec)}）"
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return (
                False,
                f"回寫失敗（HTTP {exc.code} 權限不足）：請回到 Apps Script →「部署 → 管理部署作業」確認：\n"
                "1.「誰可以存取」必須選【所有人】（不可選「只有我自己」或「任何擁有 Google 帳戶的使用者」）\n"
                "2. 貼上的網址結尾必須是 /exec（不可是 /dev）",
            )
        return False, f"回寫線上試算表失敗（HTTP {exc.code}）：{_mask_sheet_secret(str(exc.reason), sec)}"
    except Exception as exc:
        return False, f"回寫線上試算表失敗：{_mask_sheet_secret(str(exc), sec)}"

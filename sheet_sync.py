"""本機 Excel (.xlsx) / CSV 表格與 Google 試算表批次讀取（含儲存格超連結抽取）、下載任務解析與原位時間軸回寫模組"""

from __future__ import annotations

import csv
from i18n import t, to_canonical_zh, tr_log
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
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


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

# 彈性中英文表頭別名對照
_HEADER_ALIASES: Dict[str, Tuple[str, ...]] = {
    "url": ("網址", "連結", "直播網址", "影片網址", "來源網址", "url", "link", "video_url", "vod_url"),
    "time_range": ("時間軸", "時間", "時間點", "範圍", "區間", "起訖時間", "起迄時間", "time", "range", "time_range", "timestamp", "timestamps"),
    "title": ("直播名稱", "影片名稱", "片名", "標題", "檔名", "精華標題", "名稱", "自訂檔名", "title", "name", "filename"),
    "mode": ("模式", "類型", "動作", "mode", "type", "action"),
    "status": ("狀態", "進度", "status", "state"),
    "review_status": ("審核狀態", "審核", "是否保留", "決定", "review", "review_status"),
    "preview_link": ("空降預覽連結", "預覽連結", "空降連結", "preview", "preview_link", "jump_url"),
    "output_file": ("輸出檔案", "檔案路徑", "儲存路徑", "路徑", "output", "file", "output_file"),
    "summary": ("摘要", "備註", "前因爆點", "說明", "summary", "note", "notes", "reason"),
    "group": ("分類", "群組", "主播", "頻道", "group", "category", "uploader"),
}

STANDARD_EXPORT_HEADERS: List[str] = [
    "審核狀態",
    "狀態",
    "模式",
    "分類",
    "網址",
    "時間軸",
    "標題",
    "空降預覽連結",
    "摘要",
    "輸出檔案",
]

_REVIEW_APPROVED_VALUES = {"保留", "keep", "ok", "通過", "確認", "yes", "y", "true", "1", "核准"}
_REVIEW_SKIPPED_VALUES = {"略過", "跳過", "忽略", "刪除", "skip", "no", "n", "false", "0", "drop", "reject"}
_HYPERLINK_FORMULA_URL_RE = re.compile(r'=\s*HYPERLINK\s*\(\s*"([^"]+)"', re.IGNORECASE)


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
    """產生 Google 試算表可點擊之 =HYPERLINK("空降網址", "▶ HH:MM:SS 前往預覽") 公式。"""
    start_sec = extract_first_start_sec(time_range)
    if start_sec is None:
        return (video_url or "").strip()
    jump_url = build_timestamp_jump_url(video_url, start_sec)
    if not jump_url:
        return ""
    safe_url = jump_url.replace('"', '""')
    from i18n import t as _t
    label = f"▶ {_format_hms_clock(start_sec)} {_t('sheet.jump_preview_lbl')}"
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

# 支援「doGet 密鑰讀取私人試算表」與「doPost 原位精準回寫／整表寫出」雙向同步
SAMPLE_APPS_SCRIPT_WEBHOOK = """// 貼到 Google 試算表 → 擴充功能 → Apps Script → 部署為「網頁應用程式」（存取權：所有人）
// 強烈建議設定自訂密鑰（須與 VTPulse 表格批次中的「密鑰」一致），即可在不公開試算表權限下安全讀取與回寫
var WEBHOOK_SECRET = "";

function doGet(e) {
  var params = (e && e.parameter) ? e.parameter : {};
  if (WEBHOOK_SECRET && String(params.secret || "") !== WEBHOOK_SECRET) {
    return ContentService.createTextOutput(JSON.stringify({ok: false, error: "Webhook 密鑰驗證失敗，請確認 VTPulse 表格批次中的「密鑰」欄位與 Apps Script 一致。"}))
      .setMimeType(ContentService.MimeType.JSON);
  }
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  var sheet = ss.getActiveSheet();
  var targetName = String(params.sheet || "").trim();
  var targetGid = String(params.gid || "").trim();
  if (targetName) {
    var byName = ss.getSheetByName(targetName);
    if (byName) sheet = byName;
  } else if (targetGid) {
    var sheets = ss.getSheets();
    for (var i = 0; i < sheets.length; i++) {
      if (String(sheets[i].getSheetId()) === targetGid) {
        sheet = sheets[i];
        break;
      }
    }
  }
  var range = sheet.getDataRange();
  var values = range.getDisplayValues();
  var richList = range.getRichTextValues();
  var links = richList.map(function(row) {
    return row.map(function(cell) {
      if (!cell) return "";
      var u = cell.getLinkUrl();
      if (u) return u;
      var runs = cell.getRuns();
      for (var j = 0; j < runs.length; j++) {
        var ru = runs[j].getLinkUrl();
        if (ru) return ru;
      }
      return "";
    });
  });
  return ContentService.createTextOutput(JSON.stringify({
    ok: true,
    gid: String(sheet.getSheetId()),
    sheet: sheet.getName(),
    rows: values,
    links: links
  })).setMimeType(ContentService.MimeType.JSON);
}

function doPost(e) {
  var payload = JSON.parse(e.postData.contents);
  if (WEBHOOK_SECRET && String(payload.secret || "") !== WEBHOOK_SECRET) {
    return ContentService.createTextOutput(JSON.stringify({ok: false, error: "Webhook 密鑰驗證失敗"}))
      .setMimeType(ContentService.MimeType.JSON);
  }
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  var targetGid = payload.gid !== undefined && payload.gid !== null ? String(payload.gid) : "";
  var sheet = ss.getActiveSheet();
  if (targetGid) {
    var sheets = ss.getSheets();
    for (var i = 0; i < sheets.length; i++) {
      if (String(sheets[i].getSheetId()) === targetGid) {
        sheet = sheets[i];
        break;
      }
    }
  }
  if (payload.mode === "update_cells") {
    var updates = payload.updates || [];
    updates.forEach(function(u) {
      if (u.row > 0 && u.col > 0) {
        sheet.getRange(u.row, u.col).setValue(u.value);
      }
    });
    var reviewRows = payload.review_rows || [];
    var reviewCount = 0;
    if (reviewRows.length > 0) {
      var revSheetName = String(payload.review_sheet_name || "精華審核清單");
      var revSheet = ss.getSheetByName(revSheetName);
      if (!revSheet) {
        revSheet = ss.insertSheet(revSheetName);
        if (payload.review_headers && payload.review_headers.length > 0) {
          revSheet.appendRow(payload.review_headers);
        }
      } else if (revSheet.getLastRow() === 0 && payload.review_headers && payload.review_headers.length > 0) {
        revSheet.appendRow(payload.review_headers);
      }
      reviewRows.forEach(function(r) {
        revSheet.appendRow(r);
        reviewCount++;
      });
    }
    return ContentService.createTextOutput(JSON.stringify({ok: true, updated: updates.length, review_added: reviewCount}))
      .setMimeType(ContentService.MimeType.JSON);
  }
  var rows = payload.rows || [];
  if (payload.clear_and_write && rows.length > 0) {
    sheet.clearContents();
    sheet.getRange(1, 1, rows.length, rows[0].length).setValues(rows);
  } else {
    rows.forEach(function(r) { sheet.appendRow(r); });
  }
  return ContentService.createTextOutput(JSON.stringify({ok: true, count: rows.length}))
    .setMimeType(ContentService.MimeType.JSON);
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

    def effective_mode(self) -> str:
        m = (self.mode or "").strip().lower()
        if any(k in m for k in ("ai", "精華", "分析", "auto")):
            return "AI找精華"
        if any(k in m for k in ("直切", "時間軸", "裁切", "純下載", "cut", "clip", "download")):
            return "指定時間軸"
        return "指定時間軸" if (self.time_range or "").strip() else "AI找精華"

    def to_export_row(self, for_google_sheets: bool = False) -> List[str]:
        from i18n import t as _t, tr_text as _tr_text

        rev = (self.review_status or "").strip()
        if not rev and self.mode == "已登記精華":
            rev = _t("sheet.review_pending")
        elif rev:
            rev = _tr_text(rev)
        if for_google_sheets:
            preview_cell = build_preview_hyperlink_formula(self.url, self.time_range)
            safe_preview = (
                preview_cell
                if isinstance(preview_cell, str) and preview_cell.startswith("=HYPERLINK(")
                else _escape_csv_formula_cell(preview_cell)
            )
            return [
                _escape_csv_formula_cell(rev),
                _escape_csv_formula_cell(self.status),
                _escape_csv_formula_cell(self.mode or self.effective_mode()),
                _escape_csv_formula_cell(self.group),
                _escape_csv_formula_cell(self.url),
                _escape_csv_formula_cell(self.time_range),
                _escape_csv_formula_cell(self.title),
                safe_preview,
                _escape_csv_formula_cell(self.summary),
                _escape_csv_formula_cell(self.output_file),
            ]
        start_s = extract_first_start_sec(self.time_range)
        preview_cell = build_timestamp_jump_url(self.url, start_s) if start_s is not None else self.url
        return [
            rev,
            self.status,
            self.mode or self.effective_mode(),
            self.group,
            self.url,
            self.time_range,
            self.title,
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
    low = (cell or "").strip().lstrip("\ufeff").lower()
    if not low:
        return ""
    for field, aliases in _HEADER_ALIASES.items():
        if low in aliases:
            return field
    for field, aliases in _HEADER_ALIASES.items():
        if any(a in low for a in aliases):
            return field
    return ""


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


def _parse_grid_to_rows(
    grid: Sequence[Sequence[str]],
    link_grid: Optional[Sequence[Sequence[str]]] = None,
    sheet_gid: str = "",
) -> List[SheetTaskRow]:
    """
    將二維字串表格（與選配的儲存格超連結表 link_grid）解析為 SheetTaskRow 清單。
    自動相容：
    - 獨立「網址」欄
    - 沒有「網址」欄，但「直播名稱／標題」儲存格內嵌超連結（Google Sheets / Excel Ctrl+K）
    - 表頭位於前 5 列任一列（即使前面有空欄或說明列）
    """
    if not grid:
        return []

    # 掃描前 5 列找出最佳表頭列（記錄真實 0-based 列號）
    header_row_idx = -1
    col_map: Dict[str, int] = {}
    for r_idx in range(min(5, len(grid))):
        mapped = [_normalize_header_name(str(c or "")) for c in grid[r_idx]]
        hit_cnt = sum(1 for m in mapped if m)
        if hit_cnt >= 2 or any(m in ("url", "title", "time_range") for m in mapped):
            header_row_idx = r_idx
            for ci, m in enumerate(mapped):
                if m and m not in col_map:
                    col_map[m] = ci
            break

    if header_row_idx < 0:
        col_map = {"url": 0, "time_range": 1, "title": 2}
        start_r = 0
    else:
        start_r = header_row_idx + 1

    timeline_col_1based = (col_map["time_range"] + 1) if "time_range" in col_map else 0

    out: List[SheetTaskRow] = []
    for r_idx in range(start_r, len(grid)):
        row = grid[r_idx]
        if not any(str(c or "").strip() for c in row):
            continue
        link_row = link_grid[r_idx] if (link_grid is not None and r_idx < len(link_grid)) else []

        def _get(key: str) -> str:
            ci = col_map.get(key)
            if ci is None or ci >= len(row):
                return ""
            return str(row[ci] or "").strip()

        def _get_link(ci: int) -> str:
            if ci < len(link_row):
                return str(link_row[ci] or "").strip()
            return ""

        url_val = _get("url")
        title_val = _get("title")
        if url_val:
            m_hl = _HYPERLINK_FORMULA_URL_RE.search(url_val)
            if m_hl:
                url_val = strip_timestamp_params_from_url(m_hl.group(1))
            elif url_val.lower().startswith(("http://", "https://")):
                url_val = strip_timestamp_params_from_url(url_val)

        # 若無獨立網址欄或該欄為空，自動從「空降預覽連結」、「標題欄超連結」或「整列任一超連結／http文字」抽取並還原原網址
        if not url_val:
            if "preview_link" in col_map:
                p_ci = col_map["preview_link"]
                p_link = _get_link(p_ci)
                if p_link and p_link.lower().startswith(("http://", "https://")):
                    url_val = strip_timestamp_params_from_url(p_link)
                else:
                    p_txt = _get("preview_link")
                    m_hl = _HYPERLINK_FORMULA_URL_RE.search(p_txt)
                    if m_hl:
                        url_val = strip_timestamp_params_from_url(m_hl.group(1))
                    else:
                        m_u = _HTTP_URL_RE.search(p_txt)
                        if m_u:
                            url_val = strip_timestamp_params_from_url(m_u.group(0))
            if not url_val and "title" in col_map:
                t_link = _get_link(col_map["title"])
                if t_link:
                    url_val = strip_timestamp_params_from_url(t_link)
            if not url_val:
                for ci in range(max(len(row), len(link_row))):
                    lk = _get_link(ci)
                    if lk and lk.lower().startswith(("http://", "https://")):
                        url_val = strip_timestamp_params_from_url(lk)
                        if not title_val and ci < len(row):
                            title_val = str(row[ci] or "").strip()
                        break
                    if ci < len(row):
                        cell_s = str(row[ci] or "")
                        m_hl = _HYPERLINK_FORMULA_URL_RE.search(cell_s)
                        if m_hl:
                            url_val = strip_timestamp_params_from_url(m_hl.group(1))
                            break
                        m_u = _HTTP_URL_RE.search(cell_s)
                        if m_u:
                            url_val = strip_timestamp_params_from_url(m_u.group(0))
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

        item = SheetTaskRow(
            row_index=r_idx + 1,  # 保留原始試算表真實 1-based 列號
            url=url_val,
            time_range=_get("time_range"),
            title=title_val,
            mode=_get("mode"),
            status=_get("status") or "待處理",
            output_file=_get("output_file"),
            summary=_get("summary"),
            group=raw_grp,
            timeline_col_idx=timeline_col_1based,
            sheet_gid=sheet_gid,
            review_status=_get("review_status"),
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


def _read_xlsx_with_links(source: Path | bytes) -> Tuple[List[List[str]], List[List[str]]]:
    """
    零依賴讀取 .xlsx 第一個工作表，同時完整抽取文字與每個儲存格的外部超連結（Hyperlink）。
    保留原始真實列號（空白列維持空 list，以利回寫時列號 100% 對齊原表）。
    """
    ns = {
        "s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    }
    zf_src: Any = io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source
    with zipfile.ZipFile(zf_src, "r") as zf:
        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root_ss = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root_ss.findall("s:si", ns):
                parts = [t.text or "" for t in si.findall(".//s:t", ns)]
                shared_strings.append("".join(parts))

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
            root_rels = ET.fromstring(zf.read(rels_path))
            for rel in root_rels:
                rid = rel.attrib.get("Id", "")
                tgt = rel.attrib.get("Target", "")
                if rid and tgt:
                    rel_map[rid] = tgt

        root_sh = ET.fromstring(zf.read(sheet_name))

        # 解析 <hyperlinks><hyperlink ref="B2" r:id="rId40"/></hyperlinks>
        cell_links: Dict[Tuple[int, int], str] = {}
        r_id_attr = f"{{{ns['r']}}}id"
        for hl in root_sh.findall(".//s:hyperlinks/s:hyperlink", ns):
            ref = hl.attrib.get("ref", "")
            rid = hl.attrib.get(r_id_attr, "")
            tgt = rel_map.get(rid, "")
            if ref and tgt:
                # 支援單格 'B2' 或範圍 'B2:B2'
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
    """遮罩字串或 URL 中的 secret= 查詢參數值，避免錯誤日誌或例外訊息外洩密鑰。"""
    s = str(text or "")
    if not s:
        return ""
    s = re.sub(r"(?i)([?&](?:secret|key|api_key|token|auth|password)=)([^&\s'\"<>]+)", r"\1***", s)
    s = re.sub(
        r"(https?://script\.google(?:usercontent)?\.com/(?:a/)?macros/s/)([^/\s\"'<>]+)",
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
            )
        elif is_apps_script_webhook_url(s_url):
            rows = load_rows_from_apps_script_webhook(
                s_url,
                webhook_secret=sec,
                sheet_name=s_name,
                timeout_sec=timeout_sec,
            )
        elif parse_google_sheet_id_gid(s_url):
            rows = load_rows_from_google_sheet(
                s_url,
                timeout_sec=timeout_sec,
                webhook_secret=sec,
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
    """判斷是否為 HTTPS Google Apps Script 網頁應用程式網址（相容 /macros/s/.../exec 與 /a/macros/.../exec）。"""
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
    has_macro_path = ("/macros/s/" in path) or ("/a/macros/" in path)
    return host in ("script.google.com", "script.googleusercontent.com") and has_macro_path and path.endswith(("/exec", "/dev"))


def parse_apps_script_rows_json(raw_text: str, sheet_gid: str = "") -> List[SheetTaskRow]:
    """
    解析 Apps Script doGet 回傳的 UTF-8 JSON 資料列，並轉為與 CSV／XLSX 一致的 SheetTaskRow 清單。
    支援兩種格式：
    1. 物件格式：{"ok": true, "gid": "...", "rows": [[...], ...], "links": [[...], ...]}
    2. 純二維陣列格式：[[標題列...], [資料列1...], ...]
    """
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            tr_log("Apps Script 回傳的內容不是有效的 JSON 格式；請確認已將最新腳本部署為網頁應用程式並包含 doGet(e) 函式。")
        ) from exc

    raw_rows: Any = None
    raw_links: Any = None
    eff_gid = str(sheet_gid or "")

    if isinstance(data, dict):
        if data.get("ok") is False:
            err_msg = str(data.get("error") or "權限或密鑰驗證失敗").strip()
            if "密鑰" in err_msg or "secret" in err_msg.lower():
                raise RuntimeError(tr_log(f"私人試算表讀取遭拒：{err_msg}"))
            raise RuntimeError(tr_log(f"Apps Script 回報錯誤：{err_msg}"))
        raw_rows = data.get("rows")
        raw_links = data.get("links")
        if data.get("gid") is not None and str(data.get("gid")).strip():
            eff_gid = str(data.get("gid")).strip()
    elif isinstance(data, list):
        raw_rows = data
    else:
        raise RuntimeError(tr_log("Apps Script 回傳的 JSON 格式不符（須為二維陣列或含 rows 陣列之物件）。"))

    if not isinstance(raw_rows, list):
        raise RuntimeError(tr_log("Apps Script 回傳資料缺少 rows 陣列。"))

    text_grid: List[List[str]] = [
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

    return _parse_grid_to_rows(text_grid, link_grid=link_grid, sheet_gid=eff_gid)


def load_rows_from_apps_script_webhook(
    webhook_url: str,
    webhook_secret: str = "",
    sheet_name: str = "",
    gid: str = "",
    timeout_sec: float = 20.0,
    log: Optional[Callable[[str], None]] = None,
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


def create_sample_sheet_csv(out_path: Path) -> Path:
    """產生一份標準範例表格，示範『指定時間軸直接切』與『留空由 AI 自動找精華』兩種寫法"""
    samples = [
        SheetTaskRow(
            row_index=2,
            status="待處理",
            mode="指定時間軸",
            group="雜談精華",
            url="https://www.youtube.com/watch?v=範例網址1",
            time_range="0030-0100, 0215-0300",
            title="範例_指定多段直接切",
            summary="有填時間軸時，會直接依時間軸批次下載裁切並登記檔名",
        ),
        SheetTaskRow(
            row_index=3,
            status="待處理",
            mode="AI找精華",
            group="歌回",
            url="https://www.youtube.com/watch?v=範例網址2",
            time_range="",
            title="",
            summary="時間軸留空時，會自動跑 AI 找精華並把每支時間軸與摘要登記回表格",
        ),
    ]
    return export_rows_to_csv(samples, out_path)


def push_rows_to_webhook(
    webhook_url: str,
    rows: Sequence[SheetTaskRow],
    clear_and_write: bool = False,
    timeout_sec: float = 15.0,
    webhook_secret: str = "",
) -> Tuple[bool, str]:
    """
    將登記結果透過 Google Apps Script Webhook 回寫至線上 Google 試算表：
    - 若列資料帶有原始 (row_index, timeline_col_idx)，自動採「原位精準回寫 (update_cells)」，
      直接寫回原表的對應「時間軸」儲存格（如 D2、D3），完全不破壞原表超連結與格式！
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

    cell_updates = [
        {"row": r.row_index, "col": r.timeline_col_idx, "value": _escape_csv_formula_cell(r.time_range)}
        for r in rows
        if r.mode != "已登記精華" and r.row_index > 0 and r.timeline_col_idx > 0 and (r.time_range or "").strip()
    ]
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
            action_desc = f"已原位精準回寫 {len(cell_updates)} 格時間軸，並附加 {len(review_export_rows)} 筆空降預覽審核列至「精華審核清單」"
        else:
            action_desc = f"已原位精準回寫 {len(cell_updates)} 格時間軸至原試算表"
    else:
        payload = {
            "clear_and_write": bool(clear_and_write),
            "rows": (
                [STANDARD_EXPORT_HEADERS] + [r.to_export_row(for_google_sheets=True) for r in rows]
                if clear_and_write
                else [r.to_export_row(for_google_sheets=True) for r in rows]
            ),
        }
        action_desc = f"已回寫 {len(rows)} 列（含空降預覽連結與審核欄）至線上試算表"

    sec = (webhook_secret or "").strip()
    if sec:
        payload["secret"] = sec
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

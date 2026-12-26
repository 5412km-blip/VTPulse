"""progress_utils.py - 共用進度行判定、百分比解析與 yt-dlp 尾段去洗版工具（Python 3.9+ 相容）。"""

from __future__ import annotations

import re
from typing import List, Optional

# 明確屬於里程碑、警告或錯誤的行：絕不過濾掉，確保日誌保留關鍵診斷與完成摘要
_KEEP_LINE_MARKERS = (
    "error:",
    "warning:",
    "traceback",
    "exception",
    "fatal:",
    "successfully installed",
    "requirement already satisfied",
    "resolved ",
    "prepared ",
    "installed ",
    "uninstalled ",
    "building wheel",
    "downloading metadata",
    "[merger]",
    "[extractaudio]",
    "[fixup",
    "[metadata]",
    "[embedthumbnail]",
    "[download] destination:",
    "[download] has already been downloaded",
    "[download] resuming download",
    "downloaded_path=",
    "[完成]",
    "[錯誤]",
    "[失敗]",
    "[警告]",
)

# 1) tqdm / HuggingFace / audio-separator 進度棒（例：42%|████      | 12.3M/29.1M [00:05<00:07, 2.34MB/s]）
_TQDM_BAR_RE = re.compile(r"\b\d{1,3}%\|[^|]*\|")
_TQDM_RATE_RE = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:it/s|s/it|[kKmMgGtT]?i?B/s)\b).*(?:\[\d{2}:\d{2}|ETA|\d{1,3}%)"
    r"|(?:\[\d{2}:\d{2}<\d{2}:\d{2},\s*\d+(?:\.\d+)?\s*(?:it/s|s/it|[kKmMgGtT]?i?B/s)\])",
    re.IGNORECASE,
)

# 2) pip / uv 下載進度棒（含 ━ / █ / 區塊字元或 X/Y MB eta 0:00:05）
_BAR_GLYPHS_RE = re.compile(r"[━█▓▒░▏▎▍▌▋▊▉]{3,}")
_PIP_SIZE_PROGRESS_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*/\s*\d+(?:\.\d+)?\s*(?:kB|KB|MB|GB|KiB|MiB|GiB)\b.*(?:\b(?:kB|KB|MB|GB|KiB|MiB|GiB)/s\b|\beta\b|\d{1,3}%)",
    re.IGNORECASE,
)
_UV_DL_PCT_RE = re.compile(
    r"^\s*(?:Downloading|Fetching|Installing)\b.*\b\d{1,3}(?:\.\d+)?%\s*$",
    re.IGNORECASE,
)

# 3) yt-dlp 高頻 [download] 百分比／ETA／碎片進度行
_YTDLP_PROGRESS_RE = re.compile(
    r"^\[download\]\s+(?:\d{1,3}(?:\.\d+)?%\s+of\b|\d+(?:\.\d+)?\s*[KMGTP]?i?B\s+at\b|Got error:.*Retrying|Sleeping\s+\d)",
    re.IGNORECASE,
)

# 4) FFmpeg / whisper.cpp 單行影格與進度洗版
_FFMPEG_STAT_RE = re.compile(r"^(?:frame=\s*\d+\s+fps=|size=\s*\d+kB\s+time=)", re.IGNORECASE)
_WHISPER_PROG_RE = re.compile(r"whisper_full:\s*progress\s*=\s*\d{1,3}%", re.IGNORECASE)

# 百分比與容量比提取器
_PCT_RE = re.compile(r"(?<!\d)(\d{1,3}(?:\.\d+)?)\s*%")
_SIZE_RATIO_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*(kB|KB|MB|GB|KiB|MiB|GiB)\b",
    re.IGNORECASE,
)


def is_transient_progress_line(line: str) -> bool:
    """判定單行輸出是否為高頻瞬時進度洗版行（應只導向 progress_cb，不灌爆日誌框）。"""
    s = str(line or "").strip()
    if not s:
        return False
    low = s.lower()
    for marker in _KEEP_LINE_MARKERS:
        if marker in low:
            return False
    if _YTDLP_PROGRESS_RE.search(s):
        return True
    if _TQDM_BAR_RE.search(s):
        return True
    if _BAR_GLYPHS_RE.search(s):
        return True
    if _PIP_SIZE_PROGRESS_RE.search(s):
        return True
    if _TQDM_RATE_RE.search(s):
        return True
    if _UV_DL_PCT_RE.search(s):
        return True
    if _FFMPEG_STAT_RE.search(s):
        return True
    if _WHISPER_PROG_RE.search(s):
        return True
    return False


def extract_progress_percent(line: str) -> Optional[float]:
    """從進度行解析 0.0~100.0 百分比（優先解析明確 `%`，其次以 `已下載/總大小` 換算）。"""
    s = str(line or "").strip()
    if not s:
        return None
    m_pct = _PCT_RE.search(s)
    if m_pct:
        try:
            val = float(m_pct.group(1))
            if 0.0 <= val <= 100.0:
                return val
        except ValueError:
            pass
    m_sz = _SIZE_RATIO_RE.search(s)
    if m_sz:
        try:
            done_v = float(m_sz.group(1))
            total_v = float(m_sz.group(2))
            if total_v > 0.0 and done_v >= 0.0:
                return min(100.0, max(0.0, (done_v / total_v) * 100.0))
        except ValueError:
            pass
    return None


def filter_ytdlp_tail_lines(raw_output: str, *, returncode: int = 0, max_lines: int = 10) -> str:
    """
    過濾 yt-dlp 結束尾段輸出：
    - `returncode == 0`（成功結束）：濾除純 `[download] ... % ... ETA` 等瞬時進度洗版行，僅保留里程碑與摘要。
    - `returncode != 0`（失敗／異常）：完整保留原始尾段以便除錯。
    """
    lines = [ln for ln in str(raw_output or "").strip().splitlines() if ln.strip()]
    if not lines:
        return ""
    if int(returncode) == 0:
        kept: List[str] = [ln for ln in lines if not is_transient_progress_line(ln)]
        return "\n".join(kept[-max(1, int(max_lines)):])
    return "\n".join(lines[-max(1, int(max_lines)):])

"""models.py - VTPulse 核心資料模型、常數與分類／詞庫共用規則"""

from __future__ import annotations

import difflib
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple

from bot import (
    extract_urls_from_text,
    extract_video_id,
    sanitize_download_title,
)
from duplicate_guard import (
    _canonical_stem_key,
    _extract_range_prefix,
    _normalize_range_prefix,
)

@dataclass
class HighlightClip:
    """Gemini 判斷後的精華候選片段"""
    is_highlight: bool
    start_time: float
    end_time: float
    title: str
    reason: str
    peak_sec: int
    setup: str = ""
    punchline: str = ""
    selected: bool = True
    source_clip_path: Optional[Path] = None
    original_index: Optional[int] = None
    manual_trimmed: bool = False
    ai_orig_start: Optional[float] = None
    ai_orig_end: Optional[float] = None
    streamers: List[str] = field(default_factory=list)
    clip_type: str = "talk"  # "talk"（一般精華／雜談）| "song"（歌回歌曲）
    keyword_anchor: Optional[float] = None
    keyword_text: str = ""

_SONG_TAG_PREFIXES = ("[歌曲]", "[Song]", "[歌]", "[노래]")


def _resolve_clip_ui_lang(ui_language: Optional[str] = None) -> str:
    code = str(ui_language or "").strip().lower()
    if not code:
        try:
            from i18n import get_language

            code = str(get_language() or "").strip().lower()
        except Exception:
            code = "zh-tw"
    if code.startswith("en"):
        return "en"
    if code.startswith("ja"):
        return "ja"
    if code.startswith("ko"):
        return "ko"
    return "zh-TW"


def localized_song_tag(ui_language: Optional[str] = None) -> str:
    lang = _resolve_clip_ui_lang(ui_language)
    return {"en": "[Song]", "ja": "[歌]", "ko": "[노래]"}.get(lang, "[歌曲]")


def localized_ai_skipped_tag(ui_language: Optional[str] = None) -> str:
    lang = _resolve_clip_ui_lang(ui_language)
    return {"en": "[AI Skipped]", "ja": "[AI除外]", "ko": "[AI 제외]"}.get(lang, "[AI略過]")


def format_clip_export_title(clip: HighlightClip, ui_language: Optional[str] = None) -> str:
    """依片段類型與介面語系組合匯出標題（歌曲自動加上對應語系標籤，避免重複疊加）"""
    lang = _resolve_clip_ui_lang(ui_language)
    unnamed = {"en": "Untitled Clip", "ja": "無題クリップ", "ko": "제목 없는 클립"}.get(lang, "未命名片段")
    raw = str(clip.title or "").strip() or unnamed
    if getattr(clip, "clip_type", "talk") == "song":
        if not any(raw.startswith(pfx) for pfx in _SONG_TAG_PREFIXES):
            return f"{localized_song_tag(lang)} {raw}"
    return raw


def format_song_display_title(clip: HighlightClip, ui_language: Optional[str] = None) -> str:
    """組合主畫面樹狀清單顯示的歌曲標題（依目前介面語系附帶 🎵 與標籤前綴）"""
    raw = str(clip.title or "").strip()
    if any(raw.startswith(pfx) for pfx in _SONG_TAG_PREFIXES):
        return f"🎵 {raw}"
    return f"🎵 {localized_song_tag(ui_language)} {raw}"


def format_clip_summary(clip: Any, ui_language: Optional[str] = None) -> str:
    """依目前介面語系格式化候選精華清單的爆點摘要欄（避免非繁中語系混入繁中前綴）"""
    lang = _resolve_clip_ui_lang(ui_language)
    is_song = getattr(clip, "clip_type", "talk") == "song"
    reason = str(getattr(clip, "reason", "") or "").strip()
    if is_song:
        default_song_sum = {
            "en": "Karaoke song clip",
            "ja": "歌枠ソング切り抜き",
            "ko": "노래방 곡 클립",
        }.get(lang, "歌回歌曲切片")
        return reason or default_song_sum
    setup = str(getattr(clip, "setup", "") or "").strip()
    punchline = str(getattr(clip, "punchline", "") or "").strip()
    if setup or punchline:
        if lang == "en":
            return f"Setup: {setup} | Punchline: {punchline}"
        if lang == "ja":
            return f"前振り：{setup} | オチ：{punchline}"
        if lang == "ko":
            return f"빌드업: {setup} | 포인트: {punchline}"
        return f"前因：{setup} | 爆點：{punchline}"
    return reason


def format_clip_comment_localized(clip: Any, ui_language: Optional[str] = None) -> str:
    """依目前介面語系組合寫入 MP4 註解／表格摘要的前因、爆點與理由字串"""
    lang = _resolve_clip_ui_lang(ui_language)
    setup = str(getattr(clip, "setup", "") or "").strip()
    punchline = str(getattr(clip, "punchline", "") or "").strip()
    reason = str(getattr(clip, "reason", "") or "").strip()
    parts: List[str] = []
    if lang == "en":
        if setup:
            parts.append(f"Setup: {setup}")
        if punchline:
            parts.append(f"Punchline: {punchline}")
        if reason and reason not in " ".join(parts):
            parts.append(f"Reason: {reason}")
        return " | ".join(parts)
    if lang == "ja":
        if setup:
            parts.append(f"前振り：{setup}")
        if punchline:
            parts.append(f"オチ：{punchline}")
        if reason and reason not in " ".join(parts):
            parts.append(f"理由：{reason}")
        return "｜".join(parts)
    if lang == "ko":
        if setup:
            parts.append(f"빌드업: {setup}")
        if punchline:
            parts.append(f"포인트: {punchline}")
        if reason and reason not in " ".join(parts):
            parts.append(f"이유: {reason}")
        return " | ".join(parts)
    if setup:
        parts.append(f"前因：{setup}")
    if punchline:
        parts.append(f"爆點：{punchline}")
    if reason and reason not in " ".join(parts):
        parts.append(f"理由：{reason}")
    return "｜".join(parts)


_COMMENT_SETUP_PREFIXES = ("前因：", "前因:", "Setup:", "setup:", "前振り：", "前振り:", "빌드업:", "빌드업：")
_COMMENT_PUNCH_PREFIXES = ("爆點：", "爆點:", "Punchline:", "punchline:", "オチ：", "オチ:", "포인트:", "포인트：")
_COMMENT_REASON_PREFIXES = ("理由：", "理由:", "Reason:", "reason:", "이유:", "이유：")


def parse_clip_comment_fields(comment: str) -> Tuple[str, str, str]:
    """將四語格式化的前因／爆點／理由註解還原為 (setup, punchline, reason)。"""
    setup, punchline, reason = "", "", ""
    raw = str(comment or "").strip()
    if not raw:
        return setup, punchline, reason
    for part in re.split(r"[｜|]", raw):
        p = part.strip()
        if not p:
            continue
        matched = False
        for pfx in _COMMENT_SETUP_PREFIXES:
            if p.startswith(pfx):
                setup = p[len(pfx):].strip()
                matched = True
                break
        if matched:
            continue
        for pfx in _COMMENT_PUNCH_PREFIXES:
            if p.startswith(pfx):
                punchline = p[len(pfx):].strip()
                matched = True
                break
        if matched:
            continue
        for pfx in _COMMENT_REASON_PREFIXES:
            if p.startswith(pfx):
                reason = p[len(pfx):].strip()
                matched = True
                break
        if not matched and not reason:
            reason = p
    return setup, punchline, reason

def clip_to_draft_dict(c: HighlightClip) -> dict[str, Any]:
    """將 HighlightClip 序列化為 JSON 草稿字典"""
    return {
        "is_highlight": bool(c.is_highlight),
        "start_time": float(c.start_time),
        "end_time": float(c.end_time),
        "title": str(c.title or ""),
        "reason": str(c.reason or ""),
        "peak_sec": int(c.peak_sec),
        "setup": str(c.setup or ""),
        "punchline": str(c.punchline or ""),
        "selected": bool(c.selected),
        "source_clip_path": str(c.source_clip_path) if c.source_clip_path else "",
        "original_index": c.original_index,
        "manual_trimmed": bool(c.manual_trimmed),
        "ai_orig_start": c.ai_orig_start,
        "ai_orig_end": c.ai_orig_end,
        "streamers": list(c.streamers or []),
        "clip_type": str(getattr(c, "clip_type", "talk") or "talk"),
        "keyword_anchor": getattr(c, "keyword_anchor", None),
        "keyword_text": str(getattr(c, "keyword_text", "") or ""),
    }

def clip_from_draft_dict(d: dict[str, Any]) -> Optional[HighlightClip]:
    """從 JSON 草稿字典還原 HighlightClip"""
    if not isinstance(d, dict):
        return None
    try:
        src_p_raw = str(d.get("source_clip_path") or "").strip()
        src_p = Path(src_p_raw) if (src_p_raw and Path(src_p_raw).is_file()) else None
        raw_type = str(d.get("clip_type") or "talk").strip().lower()
        return HighlightClip(
            is_highlight=bool(d.get("is_highlight", True)),
            start_time=float(d.get("start_time", 0.0)),
            end_time=float(d.get("end_time", 30.0)),
            title=str(d.get("title") or "未命名片段"),
            reason=str(d.get("reason") or ""),
            peak_sec=int(d.get("peak_sec", 0)),
            setup=str(d.get("setup") or ""),
            punchline=str(d.get("punchline") or ""),
            selected=bool(d.get("selected", True)),
            source_clip_path=src_p,
            original_index=int(d["original_index"]) if d.get("original_index") is not None else None,
            manual_trimmed=bool(d.get("manual_trimmed", False)),
            ai_orig_start=float(d["ai_orig_start"]) if d.get("ai_orig_start") is not None else None,
            ai_orig_end=float(d["ai_orig_end"]) if d.get("ai_orig_end") is not None else None,
            streamers=[str(x).strip() for x in (d.get("streamers") or []) if str(x).strip()],
            clip_type="song" if raw_type == "song" else "talk",
            keyword_anchor=float(d["keyword_anchor"]) if d.get("keyword_anchor") is not None else None,
            keyword_text=str(d.get("keyword_text") or ""),
        )
    except Exception:
        return None

BATCH_PRESET_AUTO = "自動依標題偵測"

BATCH_PRESET_CURRENT = "依主畫面設定"

SONG_SPLIT_MODES = ("一般精華（不拆歌）", "歌曲 ＋ 雜談精華", "僅拆歌曲")

YT_LOGIN_LABEL_TO_BROWSER = {
    "chrome（專屬登入，免裝其他瀏覽器）": "cdp_chrome",
    "edge（專屬登入，Windows 內建）": "cdp_edge",
    "firefox（共用現有登入）": "firefox",
    "不使用（僅公開／不公開）": "",
}

YT_LOGIN_BROWSER_TO_LABEL = {v: k for k, v in YT_LOGIN_LABEL_TO_BROWSER.items()}

YT_LOGIN_BROWSER_TO_LABEL["chrome"] = "chrome（專屬登入，免裝其他瀏覽器）"

YT_LOGIN_BROWSER_TO_LABEL["edge"] = "edge（專屬登入，Windows 內建）"

_GAME_TITLE_KEYWORDS = (
    "遊戲", "實況", "通關", "初見", "試玩", "聯動", "連動", "大賽", "比賽",
    "apex", "valorant", "瓦羅蘭", "特戰", "lol", "英雄聯盟", "minecraft", "麥塊",
    "恐怖", "驚悚", "fps", "麻將", "雀魂", "艾爾登", "法環", "魔物獵人", "寶可夢",
    "瑪利歐", "惡靈古堡", "steam", "黑神話", "帕魯", "絕區零", "原神", "星穹鐵道",
    "鳴潮", "gta", "dbd", "黎明死線", "among us", "太空狼人", "糖豆人",
)

_TALK_TITLE_KEYWORDS = (
    "雜談", "歌回", "唱歌", "清唱", "聊天", "閒聊", "晚安", "早安", "紀念",
    "慶生", "生日", "週年", "周年", "初配信", "棉花糖", "q&a", "qa", "開箱",
    "繪圖", "畫畫", "作業", "asmr", "飲酒", "喝酒", "微醺", "回歸", "談心",
    "讀信", "企劃", "發表", "告知",
)

def detect_preset_by_title(title: str) -> str:
    """依直播標題關鍵字自動推薦最適合的情境預設"""
    low = title.lower()
    game_hits = sum(1 for kw in _GAME_TITLE_KEYWORDS if kw in low)
    talk_hits = sum(1 for kw in _TALK_TITLE_KEYWORDS if kw in low)
    if game_hits > talk_hits:
        return "遊戲 / 反應（快節奏）"
    return "雜談 / 歌回（長鋪陳）"

@dataclass
class BatchJob:
    """多網址批次排程佇列中的單一任務"""
    url: str
    status: str = "待處理"
    preset: str = BATCH_PRESET_AUTO
    song_mode: str = BATCH_PRESET_CURRENT
    title: str = ""
    clip_count: int = 0
    note: str = ""

@dataclass
class GenericDownloadTask:
    """分頁 2 全平台純下載動態佇列中的單一任務（支援拖曳排序、插隊與重試）"""
    task_id: str
    url: str
    target_url: str
    quality: str
    out_dir: Path
    display_name: str = ""
    start_sec: Optional[int] = None
    end_sec: Optional[int] = None
    segments: Optional[List[tuple[Optional[int], Optional[int]]]] = None
    video_duration_sec: Optional[int] = None
    allow_playlist: bool = False
    custom_name: str = ""
    status: str = "排隊中"  # 排隊中 | 下載中 | 失敗 | 已停止
    note: str = ""
    browser: Optional[str] = None
    background_direct: bool = False
    waiting_live_slot: bool = False
    referer: str = ""
    user_agent: str = ""

def parse_urls_from_text(raw: str) -> List[str]:
    """從多行文字或 App 分享文案（抖音／小紅書／B站／IG／Threads／X 等）自動擷取不重複網址清單"""
    return extract_urls_from_text(raw)

def _resolve_portable_dir(raw_path: str, fallback_subdir: str) -> str:
    """跨電腦路徑防呆：若 config.json 紀錄的磁碟機（如 D:\\）在目前電腦不存在，自動退回程式目錄下預設資料夾"""
    default_dir = str((Path(__file__).resolve().parent / fallback_subdir).resolve())
    s = (raw_path or "").strip()
    if not s:
        return default_dir
    try:
        p = Path(s)
        anchor = p.anchor
        if anchor and not Path(anchor).exists():
            return default_dir
        return s
    except Exception:
        return default_dir

def resolve_clip_subfolder(
    base_output_dir: Path,
    vod_folder_name: str = "",
    video_path: Optional[Path] = None,
    vod_title: str = "",
) -> Path:
    """
    將精華切片自動收納進「base_output_dir / <直播名稱資料夾>」，
    若不同網址同名則沿用下載階段已加上的 MMDD_ 前綴；若 base_output_dir 已是同名資料夾則不重複建立。
    """
    raw_name = vod_folder_name.strip() or vod_title.strip() or (video_path.stem if video_path else "")
    safe_name = sanitize_download_title(raw_name) if raw_name else ""
    if not safe_name:
        return base_output_dir
    if base_output_dir.name == safe_name:
        return base_output_dir
    return base_output_dir / safe_name

def make_batch_output_dir(
    base_output_dir: Path,
    url: str,
    index: int,
    vod_title: str = "",
    use_subdir: bool = True,
    vod_folder_name: str = "",
) -> Path:
    """為批次佇列中的每支直播決定精華切片輸出資料夾（與單支模式統一以直播名稱收納）"""
    if not use_subdir:
        return base_output_dir
    fallback_name = vod_folder_name.strip() or vod_title.strip() or extract_video_id(url) or f"job_{index:02d}"
    return resolve_clip_subfolder(base_output_dir, vod_folder_name=fallback_name)

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"

API_KEY_LOCAL_PATH = Path(__file__).resolve().parent / ".gemini_api_key"

TRANSCRIPT_CACHE_PATH = Path(__file__).resolve().parent / "cache" / "transcript_cache.json"

DOWNLOAD_HISTORY_PATH = Path(__file__).resolve().parent / "cache" / "download_history.json"

DOWNLOAD_HISTORY_MAX_PER_TAB = 200

TRANSCRIPT_CACHE_MAX_ENTRIES = 200

PRESETS = {
    "雜談 / 歌回（長鋪陳）": {
        "multiplier": 2.0,
        "top_k": 10,
        "merge_gap": 60,
        "before_sec": 180,
        "after_sec": 45,
        "padding": 3.0,
    },
    "遊戲 / 反應（快節奏）": {
        "multiplier": 2.8,
        "top_k": 10,
        "merge_gap": 30,
        "before_sec": 90,
        "after_sec": 30,
        "padding": 2.0,
    },
    "大台高流速（嚴格突波）": {
        "multiplier": 3.2,
        "top_k": 10,
        "merge_gap": 45,
        "before_sec": 150,
        "after_sec": 40,
        "padding": 3.0,
    },
}

DEFAULT_VOD_GROUPS: List[dict[str, str]] = [
    {"name": "主播", "color": "", "keywords": ""},
    {"name": "雜談精華", "color": "", "keywords": "雜談, 聊天, 閒聊, 談話, zatsudan"},
    {"name": "歌回", "color": "", "keywords": "歌回, 唱歌, 歌枠, singing, karaoke"},
    {"name": "遊戲實況", "color": "", "keywords": "遊戲, 實況, 通關, 試玩, apex, valorant, lol, minecraft"},
]

GLOSSARY_SCOPE_DAILY = "daily"

GLOSSARY_SCOPE_STREAMER = "streamer"

GLOSSARY_SCOPE_GAME = "game"

GLOSSARY_SCOPE_TOPIC = "topic"

GLOSSARY_SCOPE_MANUAL = "manual"

GLOSSARY_SCOPE_LABEL_TO_KEY: dict[str, str] = {
    "🌐 日常／通用詞庫（總是載入）": GLOSSARY_SCOPE_DAILY,
    "👤 個人主播名詞庫（依主播／AI 判斷載入）": GLOSSARY_SCOPE_STREAMER,
    "🎮 遊戲名詞庫（依遊戲／AI 判斷載入）": GLOSSARY_SCOPE_GAME,
    "🏷️ 企劃／主題詞庫（依主題／AI 判斷載入）": GLOSSARY_SCOPE_TOPIC,
    "📌 手動強制載入（忽略 AI 篩選）": GLOSSARY_SCOPE_MANUAL,
}

GLOSSARY_SCOPE_KEY_TO_LABEL: dict[str, str] = {
    v: k for k, v in GLOSSARY_SCOPE_LABEL_TO_KEY.items()
}

GLOSSARY_SCOPE_SHORT_LABEL: dict[str, str] = {
    GLOSSARY_SCOPE_DAILY: "🌐 日常",
    GLOSSARY_SCOPE_STREAMER: "👤 主播",
    GLOSSARY_SCOPE_GAME: "🎮 遊戲",
    GLOSSARY_SCOPE_TOPIC: "🏷️ 主題",
    GLOSSARY_SCOPE_MANUAL: "📌 強制",
}

DEFAULT_WHISPER_GLOSSARY_GROUPS: List[dict[str, Any]] = [
    {"name": "日常通用詞庫", "color": "", "enabled": True, "scope": GLOSSARY_SCOPE_DAILY, "match_hint": "", "terms": "SC, 歌回, 雜談, 連動, 降落, 精華"},
    {"name": "個人主播名詞庫", "color": "", "enabled": True, "scope": GLOSSARY_SCOPE_STREAMER, "match_hint": "", "terms": ""},
    {"name": "遊戲名詞庫", "color": "", "enabled": True, "scope": GLOSSARY_SCOPE_GAME, "match_hint": "", "terms": ""},
]

def resolve_glossary_scope(group: dict[str, Any], all_groups: Sequence[dict[str, Any]]) -> str:
    """解析詞庫資料夾的作用域；若本身未明確指定，嘗試往上繼承母資料夾作用域，否則預設為 daily"""
    sc = str(group.get("scope", "")).strip()
    if sc in GLOSSARY_SCOPE_KEY_TO_LABEL:
        return sc
    parent = str(group.get("parent", "")).strip()
    if parent:
        by_key = {format_vod_group_key(g): g for g in all_groups if g.get("name")}
        cur = parent
        visited: set[str] = set()
        while cur and cur not in visited:
            visited.add(cur)
            pg = by_key.get(cur)
            if pg is None:
                break
            psc = str(pg.get("scope", "")).strip()
            if psc in GLOSSARY_SCOPE_KEY_TO_LABEL:
                return psc
            cur = str(pg.get("parent", "")).strip()
    return GLOSSARY_SCOPE_DAILY

def _rule_match_glossary_group(
    group: dict[str, Any],
    context_text: str,
) -> bool:
    """本機規則比對：檢查資料夾名稱、父層名稱或 match_hint 是否命中影片情境文字"""
    ctx_low = (context_text or "").strip().lower()
    if not ctx_low:
        return False
    candidates: List[str] = []
    name = str(group.get("name", "")).strip()
    if name:
        candidates.append(name)
    hint = str(group.get("match_hint", "")).strip()
    if hint:
        s = hint.replace("，", ",").replace("、", ",").replace(";", ",").replace("；", ",")
        candidates.extend(tok.strip() for tok in s.split(",") if tok.strip())
    # 排除過於泛用的容器名稱，避免誤觸
    generic_skip = {"個人主播名詞庫", "主播名詞庫", "遊戲名詞庫", "日常通用詞庫", "日常詞庫", "vtuber 人名", "遊戲與實況術語"}
    for tok in candidates:
        t_low = tok.lower()
        if len(t_low) < 2 or t_low in generic_skip:
            continue
        if t_low in ctx_low:
            return True
    return False

_BUILTIN_GENERIC_GROUP_NAMES = {"雜談精華", "歌回", "遊戲實況"}

VOD_GROUP_SEP = " / "

AUTO_GROUP_PRIORITY_LABEL_TO_KEY: dict[str, str] = {
    "主播／頻道名優先 → 標題自訂資料夾 → 內建通用分類（預設）": "uploader_first",
    "標題自訂資料夾優先 → 主播／頻道名 → 內建通用分類": "title_first",
    "嚴格依分類資料夾順序（排前面的資料夾優先，同時比對頻道名與標題）": "list_order",
}

AUTO_GROUP_PRIORITY_KEY_TO_LABEL: dict[str, str] = {
    v: k for k, v in AUTO_GROUP_PRIORITY_LABEL_TO_KEY.items()
}

AUTO_GROUP_PRIORITY_HINTS: dict[str, str] = {
    "uploader_first": "例：灰妲頻道的「灰妲 3D 企鵝化」→ 先比對頻道名命中「灰妲」（若有子資料夾「灰妲 / 3D」則自動細分至「灰妲 / 3D」）。",
    "title_first": "例：灰妲頻道的「日語歌回」→ 先比對標題命中自訂資料夾／子資料夾（如「歌回 / 日語歌回」或「3D」）；未命中才看頻道名。",
    "list_order": "例：完全依照分類資料夾清單由上往下比對；把「3D」或「歌回 / 日語歌回」排在「灰妲」前面即優先命中，反之亦然。",
}

def format_vod_group_key(group: dict[str, Any]) -> str:
    """回傳群組唯一完整路徑鍵值：頂層為 '名稱'，多層子群組為 '上層 / ... / 名稱'"""
    name = str(group.get("name", "")).strip()
    parent = str(group.get("parent", "")).strip()
    if parent and name:
        return f"{parent}{VOD_GROUP_SEP}{name}"
    return name

def split_vod_group_key(key: str) -> tuple[str, str]:
    """將多層群組鍵值拆為 (parent_path, leaf_name)；頂層群組回傳 ('', key)"""
    s = (key or "").strip()
    if VOD_GROUP_SEP in s:
        p, n = s.rsplit(VOD_GROUP_SEP, 1)
        return p.strip(), n.strip()
    return "", s

def vod_group_matches_filter(group_key: str, filter_key: str) -> bool:
    """判斷某直播的群組鍵值是否符合篩選條件（選母資料夾時自動包含旗下所有層級子資料夾）"""
    gk = (group_key or "").strip()
    fk = (filter_key or "").strip()
    if not gk or not fk:
        return False
    return gk == fk or gk.startswith(fk + VOD_GROUP_SEP)

def extract_streamer_from_group_key(group_key: str, streamer_root: str = "") -> str:
    """從多層群組路徑中辨識主播名稱（例：streamer_root='主播' 且路徑為 '主播 / 冰霧 / 快打旋風6' → '冰霧'）"""
    gk = (group_key or "").strip()
    if not gk:
        return ""
    root = (streamer_root or "").strip()
    if root:
        prefix = root + VOD_GROUP_SEP
        if gk.startswith(prefix):
            rest = gk[len(prefix):]
            return rest.split(VOD_GROUP_SEP, 1)[0].strip()
    top = gk.split(VOD_GROUP_SEP, 1)[0].strip()
    return top

def resolve_vod_group_color(group_key: str, groups: Sequence[dict[str, Any]]) -> str:
    """
    解析資料夾最終顯示顏色：
    - 若本身有設定顏色，回傳自身顏色。
    - 若本身未設色（空字串），往上遞迴跟隨母資料夾顏色。
    - 若一路到頂層都未設色，回傳空字串（透明顯色，跟隨畫面背景）。
    """
    gk = (group_key or "").strip()
    if not gk:
        return ""
    by_key = {format_vod_group_key(g): g for g in groups if g.get("name")}
    cur = gk
    visited: set[str] = set()
    while cur and cur not in visited:
        visited.add(cur)
        g = by_key.get(cur)
        if g is None:
            parent_path, _ = split_vod_group_key(cur)
            cur = parent_path
            continue
        c = str(g.get("color", "")).strip()
        if c:
            return c
        cur = str(g.get("parent", "")).strip()
    return ""

VOD_GROUP_PALETTE: List[tuple[str, str]] = [
    ("薄荷綠", "#d8f3dc"),
    ("櫻花粉", "#fde2e4"),
    ("天空藍", "#dbeafe"),
    ("奶油黃", "#fef3c7"),
    ("薰衣草", "#ede9fe"),
    ("蜜桃橘", "#ffedd5"),
    ("水青色", "#cffafe"),
    ("銀灰色", "#e5e7eb"),
]

def _pick_contrast_fg(hex_color: str) -> str:
    """依群組背景色亮度自動回傳清晰可讀的前景字色（黑字或白字）"""
    h = (hex_color or "").strip().lstrip("#")
    if len(h) != 6:
        return "#111827"
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        lum = 0.299 * r + 0.587 * g + 0.114 * b
        return "#111827" if lum >= 140 else "#ffffff"
    except ValueError:
        return "#111827"

def normalize_tag_for_similarity(text: str) -> str:
    """標準化標籤／主播名稱供相似度比對：NFKC、忽略大小寫、全半形空白與裝飾符號"""
    s = unicodedata.normalize("NFKC", str(text or "")).strip().lower()
    if not s:
        return ""
    s = re.sub(r"[\s_\-~·・•/\\|@#\$%\^&\*\+\=\(\)\[\]\{\}【】「」『』《》〈〉（）!！?？,，、。.:：;；'\"`★☆♪♫]+", "", s)
    return s


_TAG_NUMERIC_SUFFIX_RE = re.compile(r"^(.+?)(\d+)$")
_LATIN_WORD_RE = re.compile(r"[a-z]{4,}")


def _differs_only_by_version_number(a: str, b: str) -> bool:
    """判斷兩正規化標籤是否僅差尾碼數字（如「快打旋風」vs「快打旋風6」），避免不同代數被誤併。"""
    if a == b:
        return False
    ma = _TAG_NUMERIC_SUFFIX_RE.match(a)
    mb = _TAG_NUMERIC_SUFFIX_RE.match(b)
    base_a, num_a = (ma.group(1), ma.group(2)) if ma else (a, "")
    base_b, num_b = (mb.group(1), mb.group(2)) if mb else (b, "")
    return bool(base_a) and base_a == base_b and num_a != num_b


def find_similar_tag(
    candidate: str,
    existing_tags: Sequence[str],
    threshold: float = 0.85,
) -> Optional[Tuple[str, float]]:
    """掃描現有標籤／群組清單，找出高相似度既有項目（防範版本號與中文短詞誤併）。"""
    cand_raw = str(candidate or "").strip()
    cand_norm = normalize_tag_for_similarity(cand_raw)
    if not cand_norm:
        return None
    cand_latin_words = set(_LATIN_WORD_RE.findall(unicodedata.normalize("NFKC", cand_raw).lower()))
    best_tag: Optional[str] = None
    best_score = 0.0
    for raw in existing_tags:
        ex_raw = str(raw or "").strip()
        if not ex_raw:
            continue
        ex_norm = normalize_tag_for_similarity(ex_raw)
        if not ex_norm:
            continue
        if cand_norm == ex_norm:
            return ex_raw, 1.0
        # 僅差版本／代數數字（例如「快打旋風」vs「快打旋風6」）視為不同分類，絕不誤併
        if _differs_only_by_version_number(cand_norm, ex_norm):
            continue
        ratio = difflib.SequenceMatcher(None, cand_norm, ex_norm).ratio()
        score = ratio
        # 僅針對英文／拉丁完整單詞（長度 >= 4，例如「Gawr Gura」與「Gura」）才允許子詞歸併；
        # 避免中文／短標籤（如「歌回」vs「日語歌回」、「3D」vs「3D披露」）被子字串誤吞。
        ex_latin_words = set(_LATIN_WORD_RE.findall(unicodedata.normalize("NFKC", ex_raw).lower()))
        if cand_latin_words and ex_latin_words:
            if cand_latin_words.issubset(ex_latin_words) or ex_latin_words.issubset(cand_latin_words):
                score = max(ratio, 0.9)
        if score >= threshold and score > best_score:
            best_score = score
            best_tag = ex_raw
    if best_tag is not None:
        return best_tag, best_score
    return None


@dataclass
class LocalVodEntry:
    """本機直播庫中的單一場直播紀錄（整合 downloads/ 原片與 clips/ 已切精華，以及同場多段側錄／區間）"""
    folder_name: str
    title: str
    video_path: Optional[Path]
    chat_path: Optional[Path]
    clip_dir: Path
    clip_files: List[Path]
    mtime: float
    size_bytes: int = 0
    uploader: str = ""
    is_external: bool = False
    note: str = ""
    subtitle_path: Optional[Path] = None
    info_path: Optional[Path] = None
    stream_key: str = ""
    source_url: str = ""
    segments: List[dict[str, Any]] = field(default_factory=list)

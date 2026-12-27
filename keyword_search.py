"""跨影片內容（字幕／逐字稿）、觀眾留言（彈幕）與既有切片的快速關鍵字搜尋引擎"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from dataclasses import dataclass
from i18n import tr_log
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


try:
    import rust_core as _rust_core  # type: ignore[import-not-found]
except Exception:
    _rust_core = None


DEFAULT_SEARCH_INDEX_DB = Path(__file__).resolve().parent / "search_index.db"
_DB_LOCK = threading.Lock()
_HAS_FTS5_TRIGRAM: Optional[bool] = None


def _check_fts5_trigram(conn: sqlite3.Connection) -> bool:
    global _HAS_FTS5_TRIGRAM
    if _HAS_FTS5_TRIGRAM is not None:
        return _HAS_FTS5_TRIGRAM
    try:
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS _fts_probe USING fts5(x, tokenize='trigram')")
        conn.execute("DROP TABLE IF EXISTS _fts_probe")
        _HAS_FTS5_TRIGRAM = True
    except Exception:
        _HAS_FTS5_TRIGRAM = False
    return _HAS_FTS5_TRIGRAM


def _open_search_db(db_path: Optional[Path] = None) -> sqlite3.Connection:
    target_db = db_path or DEFAULT_SEARCH_INDEX_DB
    target_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target_db), timeout=15.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS indexed_files ("
        "file_path TEXT PRIMARY KEY, mtime REAL, size INTEGER, source_type TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS entries ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "file_path TEXT NOT NULL, source_type TEXT NOT NULL, "
        "time_sec REAL NOT NULL, author TEXT NOT NULL, text TEXT NOT NULL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entries_file ON entries(file_path)")
    if _check_fts5_trigram(conn):
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5("
            "author, text, content='entries', content_rowid='id', tokenize='trigram')"
        )
    return conn


def prune_missing_indexed_files(
    db_path: Optional[Path] = None,
    deleted_paths: Optional[Sequence[Path]] = None,
) -> int:
    """清理 search_index.db 中已不存在或位於指定已刪除路徑底下的失效索引列，回傳清除的檔案數。"""
    target_db = Path(db_path) if db_path is not None else DEFAULT_SEARCH_INDEX_DB
    if not target_db.is_file():
        return 0
    del_norm: List[str] = []
    for raw in deleted_paths or ():
        try:
            del_norm.append(os.path.normcase(str(Path(raw).resolve())))
        except OSError:
            del_norm.append(os.path.normcase(str(Path(raw))))

    def _under_deleted(fp_str: str) -> bool:
        if not del_norm:
            return False
        norm_fp = os.path.normcase(fp_str)
        for dp in del_norm:
            if norm_fp == dp or norm_fp.startswith(dp + os.sep):
                return True
        return False

    conn = _open_search_db(target_db)
    removed = 0
    try:
        use_fts = _check_fts5_trigram(conn)
        rows = conn.execute("SELECT file_path FROM indexed_files").fetchall()
        stale_keys: List[str] = []
        for (fp_key,) in rows:
            fp_s = str(fp_key or "").strip()
            if not fp_s:
                continue
            if _under_deleted(fp_s) or not Path(fp_s).is_file():
                stale_keys.append(fp_s)
        if not stale_keys:
            return 0
        with conn:
            for fp_key in stale_keys:
                if use_fts:
                    old_rows = conn.execute(
                        "SELECT id, author, text FROM entries WHERE file_path = ?",
                        (fp_key,),
                    ).fetchall()
                    for rid, auth, txt in old_rows:
                        try:
                            conn.execute(
                                "INSERT INTO entries_fts(entries_fts, rowid, author, text) VALUES('delete', ?, ?, ?)",
                                (rid, auth, txt),
                            )
                        except sqlite3.Error:
                            pass
                conn.execute("DELETE FROM entries WHERE file_path = ?", (fp_key,))
                conn.execute("DELETE FROM indexed_files WHERE file_path = ?", (fp_key,))
                removed += 1
    except sqlite3.Error:
        return removed
    finally:
        conn.close()
    return removed


def _ensure_file_indexed(
    conn: sqlite3.Connection,
    file_path: Path,
    source_type: str,
    use_fts: bool,
) -> str:
    """增量索引單一字幕或彈幕檔（若 mtime 與 size 未變動則直接跳過，0ms）"""
    fp_key = str(file_path.resolve())
    try:
        st = file_path.stat()
        mtime, size = float(st.st_mtime), int(st.st_size)
    except OSError:
        return fp_key

    row = conn.execute(
        "SELECT mtime, size FROM indexed_files WHERE file_path = ?",
        (fp_key,),
    ).fetchone()
    if row is not None and abs(float(row[0]) - mtime) < 1e-3 and int(row[1]) == size:
        return fp_key

    # 先解析檔案內容，避免解析失敗時已刪除舊索引造成半套交易
    rows_to_insert: List[Tuple[str, str, float, str, str]] = []
    if source_type == "影片字幕":
        sub_entries: Optional[List[Tuple[float, str]]] = None
        if _rust_core is not None and hasattr(_rust_core, "parse_subtitle_entries_rs"):
            try:
                sub_entries = _rust_core.parse_subtitle_entries_rs(str(file_path))
            except Exception:
                sub_entries = None
        if sub_entries is None:
            sub_entries = parse_subtitle_entries(file_path)
        for t_sec, txt in sub_entries:
            rows_to_insert.append((fp_key, "影片字幕", float(t_sec), "主播 / 字幕", txt[:300]))
    elif source_type == "觀眾留言":
        chat_entries: Optional[List[Tuple[float, str, str]]] = None
        if _rust_core is not None and hasattr(_rust_core, "parse_chat_entries"):
            try:
                chat_entries = _rust_core.parse_chat_entries(str(file_path))
            except Exception:
                chat_entries = None
        if chat_entries is not None:
            for t_sec, author, txt in chat_entries:
                rows_to_insert.append((fp_key, "觀眾留言", float(t_sec), author[:40], txt[:300]))
        else:
            try:
                with file_path.open("r", encoding="utf-8", errors="ignore") as f:
                    for raw_line in f:
                        if not raw_line.strip():
                            continue
                        try:
                            obj = json.loads(raw_line)
                        except Exception:
                            continue
                        parsed = _extract_chat_message_fields(obj)
                        if parsed:
                            t_sec, author, txt = parsed
                            rows_to_insert.append((fp_key, "觀眾留言", t_sec, author[:40], txt[:300]))
            except Exception:
                pass

    # 檔案為新增或已更新：於同一交易內清除舊索引並重建該檔紀錄，異常時回滾
    try:
        if use_fts:
            conn.execute(
                "INSERT INTO entries_fts(entries_fts, rowid, author, text) "
                "SELECT 'delete', id, author, text FROM entries WHERE file_path = ?",
                (fp_key,),
            )
        conn.execute("DELETE FROM entries WHERE file_path = ?", (fp_key,))

        if rows_to_insert:
            cur = conn.cursor()
            cur.executemany(
                "INSERT INTO entries(file_path, source_type, time_sec, author, text) VALUES (?, ?, ?, ?, ?)",
                rows_to_insert,
            )
            if use_fts:
                conn.execute(
                    "INSERT INTO entries_fts(rowid, author, text) "
                    "SELECT id, author, text FROM entries WHERE file_path = ?",
                    (fp_key,),
                )

        conn.execute(
            "INSERT OR REPLACE INTO indexed_files(file_path, mtime, size, source_type) VALUES (?, ?, ?, ?)",
            (fp_key, mtime, size, source_type),
        )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    return fp_key


_CC_T2S = None
_CC_S2T = None
_ZHCONV_MOD = None
_CC_INIT_DONE = False


def _init_opencc() -> None:
    global _CC_T2S, _CC_S2T, _ZHCONV_MOD, _CC_INIT_DONE
    if _CC_INIT_DONE:
        return
    _CC_INIT_DONE = True
    try:
        from opencc import OpenCC  # type: ignore
        _CC_T2S = OpenCC("t2s")
        _CC_S2T = OpenCC("s2tw")
        return
    except Exception:
        _CC_T2S = None
        _CC_S2T = None
    try:
        import zhconv  # type: ignore
        _ZHCONV_MOD = zhconv
    except Exception:
        _ZHCONV_MOD = None


def expand_zh_variants(token: str) -> List[str]:
    """回傳單一關鍵字的繁簡互通變體清單（依序支援 OpenCC / zhconv，皆無時優雅降級為原詞）"""
    t = (token or "").strip().lower()
    if not t:
        return []
    out = [t]
    _init_opencc()
    if _CC_T2S is not None and _CC_S2T is not None:
        for conv in (_CC_T2S, _CC_S2T):
            try:
                v = conv.convert(t).lower()
                if v and v not in out:
                    out.append(v)
            except Exception:
                pass
    elif _ZHCONV_MOD is not None:
        for target in ("zh-cn", "zh-tw"):
            try:
                v = str(_ZHCONV_MOD.convert(t, target)).lower()
                if v and v not in out:
                    out.append(v)
            except Exception:
                pass
    return out


def _escape_sql_like(val: str) -> str:
    """跳脫 SQLite LIKE 萬用字元（\\、%、_），防止使用者輸入含 % 或 _ 時誤匹配整庫。"""
    return str(val or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _query_indexed_files(
    conn: sqlite3.Connection,
    file_keys: Sequence[str],
    groups: List[List[str]],
    use_fts: bool,
    limit: int = 1200,
) -> List[Tuple[str, float, str, str]]:
    """
    對已完成增量索引的檔案執行高速查詢（純 C 語言 SQLite 引擎，支援繁簡互通）：
    - 若所有 OR 群組皆含長度 >= 3 的詞且啟用 FTS5 trigram，先用 FTS5 MATCH 毫秒級篩出候選列，
      再用精準 AND/OR 條件確認（確保 100% 準確）。
    - 含 1~2 字短詞時，直接在 SQLite C 引擎內以參數化 LIKE 篩選（比純 Python 快 15~30 倍）。
    """
    if not file_keys or not groups:
        return []

    placeholders = ",".join("?" for _ in file_keys)
    # 判斷每個 OR 群組是否至少有一個長度 >= 3 的詞可供 FTS5 trigram 預篩
    can_use_fts = use_fts and all(any(len(tok) >= 3 for tok in grp) for grp in groups)

    or_sql_parts: List[str] = []
    like_params: List[Any] = []
    for grp in groups:
        and_parts: List[str] = []
        for tok in grp:
            variants = expand_zh_variants(tok)
            if len(variants) == 1:
                and_parts.append("(LOWER(e.text) LIKE ? ESCAPE '\\' OR LOWER(e.author) LIKE ? ESCAPE '\\')")
                pat = f"%{_escape_sql_like(variants[0])}%"
                like_params.extend([pat, pat])
            else:
                v_clauses: List[str] = []
                for v in variants:
                    v_clauses.append("LOWER(e.text) LIKE ? ESCAPE '\\' OR LOWER(e.author) LIKE ? ESCAPE '\\'")
                    pat = f"%{_escape_sql_like(v)}%"
                    like_params.extend([pat, pat])
                and_parts.append("(" + " OR ".join(v_clauses) + ")")
        or_sql_parts.append("(" + " AND ".join(and_parts) + ")")
    where_match = " OR ".join(or_sql_parts)

    if can_use_fts:
        fts_or_parts: List[str] = []
        for grp in groups:
            long_toks = [t for t in grp if len(t) >= 3]
            tok_exprs: List[str] = []
            for t in long_toks:
                variants = [v for v in expand_zh_variants(t) if len(v) >= 3]
                if len(variants) > 1:
                    tok_exprs.append("(" + " OR ".join('"' + v.replace('"', '""') + '"' for v in variants) + ")")
                else:
                    tok_exprs.append('"' + t.replace('"', '""') + '"')
            fts_or_parts.append("(" + " AND ".join(tok_exprs) + ")")
        fts_expr = " OR ".join(fts_or_parts)
        sql = (
            "SELECT e.source_type, e.time_sec, e.author, e.text "
            "FROM entries_fts f JOIN entries e ON e.id = f.rowid "
            f"WHERE f.entries_fts MATCH ? AND e.file_path IN ({placeholders}) "
            f"AND ({where_match}) ORDER BY e.time_sec ASC LIMIT ?"
        )
        params: List[Any] = [fts_expr] + list(file_keys) + like_params + [limit]
    else:
        sql = (
            "SELECT e.source_type, e.time_sec, e.author, e.text "
            "FROM entries e "
            f"WHERE e.file_path IN ({placeholders}) AND ({where_match}) "
            "ORDER BY e.time_sec ASC LIMIT ?"
        )
        params = list(file_keys) + like_params + [limit]

    try:
        return list(conn.execute(sql, params).fetchall())
    except Exception:
        # FTS 語法遇到特殊標點時自動退回標準 SQL LIKE
        sql_fb = (
            "SELECT e.source_type, e.time_sec, e.author, e.text "
            "FROM entries e "
            f"WHERE e.file_path IN ({placeholders}) AND ({where_match}) "
            "ORDER BY e.time_sec ASC LIMIT ?"
        )
        return list(conn.execute(sql_fb, list(file_keys) + like_params + [limit]).fetchall())


_TS_SRT_VTT_RE = re.compile(
    r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[.,](\d{1,3})\s*-->\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[.,](\d{1,3})"
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_TRANSCRIPT_LINE_RE = re.compile(
    r"^\[(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\.\d+)?(?:\s*[-~–—]\s*(?:\d{1,2}:)?\d{1,2}:\d{2}(?:\.\d+)?)?\]\s*(.+)$"
)
_TRANSCRIPT_SEC_LINE_RE = re.compile(
    r"^\[(\d+(?:\.\d+)?)s(?:\s*[-~–—]\s*\d+(?:\.\d+)?s)?\]\s*(.+)$",
    re.IGNORECASE,
)
_CACHE_KEY_WIN_RE = re.compile(r"\|(\d+(?:\.\d+)?)\|(\d+(?:\.\d+)?)$")
_NORM_KEY_RE = re.compile(r'[\\/:*?"<>|_\s]+')


@dataclass
class SearchHit:
    """單筆關鍵字命中結果"""
    vod_title: str
    source_type: str  # "影片字幕" | "逐字稿" | "觀眾留言" | "既有切片"
    time_sec: float
    author: str
    text: str
    matched_clip_path: Optional[Path] = None
    matched_clip_label: str = ""
    video_path: Optional[Path] = None
    vod_url: str = ""
    clip_dir: Optional[Path] = None


def compile_keyword_groups(query: str) -> List[List[str]]:
    """
    解析關鍵字查詢：
    - 以 '|' 或 '｜' 分隔為 OR 群組
    - 群組內以空白分隔為 AND 條件
    例：'唱歌 破音 | 笑死' -> [['唱歌', '破音'], ['笑死']]
    """
    raw = (query or "").replace("｜", "|").strip()
    if not raw:
        return []
    groups: List[List[str]] = []
    for part in raw.split("|"):
        tokens = [t.strip().lower() for t in part.split() if t.strip()]
        if tokens:
            groups.append(tokens)
    return groups


def text_matches_query(text: str, groups: List[List[str]]) -> bool:
    """比對文字是否符合 OR/AND 查詢條件（自動支援繁簡互通）"""
    if not text or not groups:
        return False
    low = text.lower()
    for tokens in groups:
        if all(any(v in low for v in expand_zh_variants(tok)) for tok in tokens):
            return True
    return False


def _parse_ts_to_sec(h: Optional[str], m: str, s: str) -> float:
    return int(h or 0) * 3600 + int(m) * 60 + int(s)


def parse_subtitle_entries(sub_path: Path) -> List[Tuple[float, str]]:
    """解析 .vtt / .srt 字幕為 (start_sec, clean_text) 清單，自動濾除 HTML 標籤與相鄰重複滾動行"""
    if not sub_path or not sub_path.is_file():
        return []
    try:
        raw = sub_path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return []

    entries: List[Tuple[float, str]] = []
    lines = raw.splitlines()
    i = 0
    n = len(lines)
    last_text = ""
    last_sec = -99.0

    while i < n:
        m = _TS_SRT_VTT_RE.search(lines[i])
        if not m:
            i += 1
            continue
        start_sec = _parse_ts_to_sec(m.group(1), m.group(2), m.group(3))
        i += 1
        buf: List[str] = []
        while i < n and lines[i].strip():
            clean = _HTML_TAG_RE.sub("", lines[i]).strip()
            if clean and not clean.isdigit():
                buf.append(clean)
            i += 1
        text = " ".join(buf).strip()
        if not text:
            continue
        # 過濾 YouTube 自動字幕相鄰 3 秒內的重複滾動行
        if text == last_text and abs(start_sec - last_sec) <= 3.0:
            continue
        entries.append((start_sec, text))
        last_text = text
        last_sec = start_sec
    return entries


def _extract_chat_message_fields(obj: Dict[str, Any]) -> Optional[Tuple[float, str, str]]:
    """從單行 YouTube live_chat.json 物件萃取出 (time_sec, author, text)"""
    replay = obj.get("replayChatItemAction")
    if not isinstance(replay, dict):
        return None
    offset_ms = replay.get("videoOffsetTimeMsec")
    if offset_ms is None:
        return None
    try:
        t_sec = max(0.0, float(offset_ms) / 1000.0)
    except (TypeError, ValueError):
        return None

    actions = replay.get("actions") or []
    for act in actions:
        if not isinstance(act, dict):
            continue
        item = (act.get("addChatItemAction") or {}).get("item")
        if not isinstance(item, dict):
            continue
        renderer = (
            item.get("liveChatTextMessageRenderer")
            or item.get("liveChatPaidMessageRenderer")
            or item.get("liveChatMembershipItemRenderer")
        )
        if not isinstance(renderer, dict):
            continue
        author = str((renderer.get("authorName") or {}).get("simpleText") or "觀眾")
        msg = renderer.get("message") or renderer.get("headerSubtext") or {}
        runs = msg.get("runs") if isinstance(msg, dict) else None
        if isinstance(runs, list):
            parts: List[str] = []
            for r in runs:
                if not isinstance(r, dict):
                    continue
                if "text" in r:
                    parts.append(str(r["text"]))
                elif "emoji" in r:
                    em = r["emoji"]
                    if isinstance(em, dict):
                        sc = em.get("shortcuts")
                        if isinstance(sc, list) and sc:
                            parts.append(str(sc[0]))
                        elif em.get("emojiId"):
                            parts.append(str(em["emojiId"]))
            text = "".join(parts).strip()
        else:
            text = str(msg.get("simpleText") or "").strip() if isinstance(msg, dict) else ""
        if text:
            return t_sec, author, text
    return None


def _read_vod_url_from_folder(folder: Optional[Path]) -> str:
    if not folder or not folder.is_dir():
        return ""
    info_f = next(folder.glob("*.info.json"), None)
    if not info_f or not info_f.is_file():
        return ""
    try:
        data = json.loads(info_f.read_text(encoding="utf-8", errors="ignore"))
        return str(data.get("webpage_url") or data.get("original_url") or "").strip()
    except Exception:
        return ""


def _find_matching_clip(
    time_sec: float,
    clips_with_meta: Sequence[Tuple[Path, Any]],
    tolerance_sec: float = 2.0,
) -> Tuple[Optional[Path], str]:
    """比對某個時間點是否已落於現有切片的起訖範圍內"""
    best_path: Optional[Path] = None
    best_label = ""
    best_span = float("inf")
    for cp, meta in clips_with_meta:
        if meta is None:
            continue
        try:
            s = float(meta.start_time)
            e = float(meta.end_time)
        except Exception:
            continue
        if (s - tolerance_sec) <= time_sec <= (e + tolerance_sec):
            span = max(0.0, e - s)
            if span < best_span:
                best_span = span
                best_path = cp
                best_label = f"✅ {cp.name}"
    return best_path, best_label


def search_vod_source(
    *,
    query: str,
    vod_title: str,
    video_path: Optional[Path] = None,
    chat_path: Optional[Path] = None,
    sub_paths: Sequence[Path] = (),
    clip_files: Sequence[Path] = (),
    clip_dir: Optional[Path] = None,
    vod_url: str = "",
    transcript_cache: Optional[Dict[str, List[str]]] = None,
    clip_meta_loader: Optional[Callable[[Sequence[Path]], List[Tuple[Path, Any]]]] = None,
    search_content: bool = True,
    search_chat: bool = True,
    search_clips: bool = True,
    only_with_clip: bool = False,
    max_hits: int = 800,
    db_path: Optional[Path] = None,
) -> Tuple[List[SearchHit], int]:
    """
    對單場直播（含原片、彈幕、字幕、逐字稿快取與既切切片）執行關鍵字搜尋。
    回傳 (hits, total_matched_count)。
    """
    groups = compile_keyword_groups(query)
    if not groups:
        return [], 0

    # 先載入該場所有既有切片的中繼資料，供時間軸自動比對與直接搜尋
    clips_with_meta: List[Tuple[Path, Any]] = []
    if clip_files and clip_meta_loader is not None:
        try:
            clips_with_meta = clip_meta_loader(list(clip_files))
        except Exception:
            clips_with_meta = [(cf, None) for cf in clip_files]
    elif clip_files:
        clips_with_meta = [(cf, None) for cf in clip_files]

    if not vod_url:
        ref_dir = video_path.parent if video_path else (chat_path.parent if chat_path else None)
        vod_url = _read_vod_url_from_folder(ref_dir)

    hits: List[SearchHit] = []
    total_found = 0

    def _add_hit(hit: SearchHit) -> None:
        nonlocal total_found
        if only_with_clip and not hit.matched_clip_path:
            return
        total_found += 1
        if len(hits) < max_hits:
            hits.append(hit)

    # 1. 搜尋既有切片本身（檔名、標題、前因、爆點、理由）
    if search_clips and clips_with_meta:
        for cp, meta in clips_with_meta:
            parts = [cp.stem]
            t_sec = 0.0
            if meta is not None:
                t_sec = float(getattr(meta, "start_time", 0.0) or 0.0)
                for attr in ("title", "setup", "punchline", "reason"):
                    val = str(getattr(meta, attr, "") or "").strip()
                    if val:
                        parts.append(val)
            blob = " | ".join(parts)
            if text_matches_query(blob, groups):
                summary = (
                    f"{getattr(meta, 'title', cp.stem)}"
                    + (f" — {getattr(meta, 'punchline', '')}" if meta and getattr(meta, "punchline", "") else "")
                    if meta is not None
                    else cp.name
                )
                _add_hit(
                    SearchHit(
                        vod_title=vod_title,
                        source_type="既有切片",
                        time_sec=t_sec,
                        author="切片資訊",
                        text=summary[:180],
                        matched_clip_path=cp,
                        matched_clip_label=f"✅ {cp.name}",
                        video_path=video_path,
                        vod_url=vod_url,
                        clip_dir=clip_dir or cp.parent,
                    )
                )

    # 2. 優先搜尋 Whisper 逐字稿快取（transcript_cache.json），避免被海量觀眾留言擠滿 max_hits 上限
    if search_content and transcript_cache:
        def _strip_media_suffix(s: str) -> str:
            low = (s or "").lower()
            for suf in ("_audio.mp3", "_audio.wav", ".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".wav"):
                if low.endswith(suf):
                    return low[: -len(suf)]
            return low

        def _norm_key(s: str) -> str:
            return _NORM_KEY_RE.sub("", _strip_media_suffix(s))

        match_keys: List[str] = []
        norm_targets: List[str] = []
        raw_targets: List[str] = []
        if video_path:
            raw_targets.extend([str(video_path).lower(), video_path.name.lower(), video_path.stem.lower(), video_path.parent.name.lower()])
        if vod_title:
            raw_targets.append(vod_title.lower())
        for rt in raw_targets:
            nt = _norm_key(rt)
            if len(nt) >= 3 and nt not in norm_targets:
                norm_targets.append(nt)

        for k in transcript_cache.keys():
            kl = k.lower()
            # 取出快取鍵的檔名部分（冒號與 | 之前）並剝除音影副檔名
            k_head = kl.split("|", 1)[0].rsplit(":", 1)[0]
            k_norm = _norm_key(k_head)
            if any(rt and rt in kl for rt in raw_targets if len(rt) >= 3) or any(
                nt in k_norm or k_norm in nt for nt in norm_targets if k_norm
            ):
                match_keys.append(k)

        seen_tr: set[Tuple[int, str]] = set()
        for mk in match_keys:
            raw_val = transcript_cache.get(mk)
            if not raw_val:
                continue
            # 相容兩種快取結構：
            # 1. [source_str, multiline_transcript_str]（現行 converter.py 寫入格式）
            # 2. [line1, line2, ...] 或單一 multiline_str
            raw_lines: List[str] = []
            if isinstance(raw_val, str):
                raw_lines = raw_val.splitlines()
            elif isinstance(raw_val, (list, tuple)):
                if (
                    len(raw_val) == 2
                    and isinstance(raw_val[0], str)
                    and isinstance(raw_val[1], str)
                    and raw_val[0].strip().lower() in ("whisper", "subtitle", "cc", "vtt", "srt", "asr", "cache")
                ):
                    raw_lines = raw_val[1].splitlines()
                else:
                    for elem in raw_val:
                        if isinstance(elem, str):
                            raw_lines.extend(elem.splitlines())

            # 若快取鍵含視窗起點（例：path|720|840），作為無行首時間戳時的備援時間
            fallback_sec = 0.0
            km = _CACHE_KEY_WIN_RE.search(mk)
            if km:
                try:
                    fallback_sec = float(km.group(1))
                except ValueError:
                    fallback_sec = 0.0
            last_line_sec = fallback_sec

            for raw_line in raw_lines:
                s_line = raw_line.strip()
                if not s_line:
                    continue
                m_sec = _TRANSCRIPT_SEC_LINE_RE.match(s_line)
                if m_sec:
                    t_sec = float(m_sec.group(1))
                    txt = m_sec.group(2).strip()
                    last_line_sec = t_sec
                else:
                    m = _TRANSCRIPT_LINE_RE.match(s_line)
                    if m:
                        t_sec = _parse_ts_to_sec(m.group(1), m.group(2), m.group(3))
                        txt = m.group(4).strip()
                        last_line_sec = t_sec
                    else:
                        t_sec = last_line_sec
                        txt = s_line
                if not txt or not text_matches_query(txt, groups):
                    continue
                dk = (int(t_sec // 2), txt)
                if dk in seen_tr:
                    continue
                seen_tr.add(dk)
                cp, clbl = _find_matching_clip(t_sec, clips_with_meta)
                _add_hit(
                    SearchHit(
                        vod_title=vod_title,
                        source_type="逐字稿",
                        time_sec=t_sec,
                        author="Whisper 語音",
                        text=txt[:180],
                        matched_clip_path=cp,
                        matched_clip_label=clbl,
                        video_path=video_path,
                        vod_url=vod_url,
                        clip_dir=clip_dir,
                    )
                )

    # 3 & 4. 使用 SQLite FTS5 增量全文索引搜尋「影片字幕」與「觀眾留言（彈幕）」
    indexed_targets: List[Tuple[Path, str]] = []
    if search_content and sub_paths:
        for sp in sub_paths:
            if sp and sp.is_file():
                indexed_targets.append((sp, "影片字幕"))
    if search_chat and chat_path and chat_path.is_file():
        indexed_targets.append((chat_path, "觀眾留言"))

    if indexed_targets:
        seen_sub_keys: set[Tuple[int, str]] = set()
        with _DB_LOCK:
            conn = _open_search_db(db_path)
            try:
                use_fts = _check_fts5_trigram(conn)
                file_keys = [
                    _ensure_file_indexed(conn, fp, stype, use_fts)
                    for fp, stype in indexed_targets
                ]
                rows = _query_indexed_files(
                    conn,
                    file_keys,
                    groups,
                    use_fts=use_fts,
                    limit=max(max_hits * 2, 1200),
                )
            finally:
                conn.close()

        for src_type, t_sec, author, txt in rows:
            if src_type == "影片字幕":
                dedup_key = (int(t_sec // 2), txt)
                if dedup_key in seen_sub_keys:
                    continue
                seen_sub_keys.add(dedup_key)
            cp, clbl = _find_matching_clip(float(t_sec), clips_with_meta)
            _add_hit(
                SearchHit(
                    vod_title=vod_title,
                    source_type=src_type,
                    time_sec=float(t_sec),
                    author=str(author)[:32],
                    text=str(txt)[:180],
                    matched_clip_path=cp,
                    matched_clip_label=clbl,
                    video_path=video_path,
                    vod_url=vod_url,
                    clip_dir=clip_dir,
                )
            )

    return hits, total_found


_KS_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|;,)\]]+")
_KS_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|;,)\]]+")
_KS_UNIX_HOME_RE = re.compile(r"(?i)/(?:Users|home)/[^\s\"'<>|;,)\]]+")


def _clean_transcript_text(value: Any, max_len: int = 500) -> str:
    """移除控制字元與任何意外夾帶的本機實體路徑，並截斷長度。"""
    if value is None:
        return ""
    s = "".join(ch for ch in str(value) if ord(ch) >= 32 and ord(ch) != 127)
    s = _KS_WIN_PATH_RE.sub("", s)
    s = _KS_UNC_PATH_RE.sub("", s)
    s = _KS_UNIX_HOME_RE.sub("", s)
    return s.strip()[:max_len]


def is_safe_logical_stream_key(value: Any, max_len: int = 200) -> bool:
    """驗證 stream_key 僅為邏輯識別鍵（允許 yt:abc 等冒號命名空間，嚴禁任何磁碟路徑、反斜線、斜線或 ..）。"""
    if not isinstance(value, str):
        return False
    s = value.strip()
    if not s or len(s) > max_len:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        return False
    if "\\" in s or "/" in s or ".." in s:
        return False
    if _KS_WIN_PATH_RE.search(s) or _KS_UNC_PATH_RE.search(s) or _KS_UNIX_HOME_RE.search(s):
        return False
    # 拒絕單純磁碟機代號（如 C:）
    if re.match(r"^[A-Za-z]:$", s):
        return False
    return True


def _parse_ts_ms_to_sec(h: Optional[str], m: str, s: str, ms: str) -> float:
    frac = int((ms or "0").ljust(3, "0")[:3]) / 1000.0
    return int(h or 0) * 3600.0 + int(m) * 60.0 + int(s) + frac


def parse_subtitle_segments(sub_path: Path) -> List[Tuple[float, float, str]]:
    """解析 .vtt / .srt 字幕為 (start_sec, end_sec, clean_text) 清單，保留起訖時間並去重滾動行。"""
    if not sub_path or not sub_path.is_file():
        return []
    try:
        raw = sub_path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return []

    segments: List[Tuple[float, float, str]] = []
    lines = raw.splitlines()
    i = 0
    n = len(lines)
    last_text = ""
    last_start = -99.0

    while i < n:
        m = _TS_SRT_VTT_RE.search(lines[i])
        if not m:
            i += 1
            continue
        start_sec = _parse_ts_ms_to_sec(m.group(1), m.group(2), m.group(3), m.group(4))
        end_sec = _parse_ts_ms_to_sec(m.group(5), m.group(6), m.group(7), m.group(8))
        if end_sec < start_sec:
            end_sec = start_sec
        i += 1
        buf: List[str] = []
        while i < n and lines[i].strip():
            clean = _HTML_TAG_RE.sub("", lines[i]).strip()
            if clean and not clean.isdigit():
                buf.append(clean)
            i += 1
        text = " ".join(buf).strip()
        if not text:
            continue
        if text == last_text and abs(start_sec - last_start) <= 3.0:
            continue
        segments.append((round(start_sec, 2), round(end_sec, 2), text))
        last_text = text
        last_start = start_sec
    return segments


def collect_entry_sub_files(entry: Any) -> List[Path]:
    """收集單場直播庫條目的所有字幕檔（優先順序：顯式 subtitle_path → .srt → .vtt）。"""
    found: List[Path] = []
    seen: set[str] = set()

    def _add(p: Optional[Path]) -> None:
        if p is None:
            return
        try:
            if not p.is_file():
                return
            key = os.path.normcase(str(p.resolve()))
        except OSError:
            return
        if key not in seen:
            seen.add(key)
            found.append(p)

    _add(getattr(entry, "subtitle_path", None))
    ref_dirs: List[Path] = []
    for attr in ("video_path", "chat_path", "info_path", "subtitle_path"):
        p = getattr(entry, attr, None)
        if p is not None:
            try:
                parent = Path(p).parent
                if parent.is_dir() and parent not in ref_dirs:
                    ref_dirs.append(parent)
            except OSError:
                pass
    for folder in ref_dirs:
        for pat in ("*.srt", "*.vtt"):
            for sp in sorted(folder.glob(pat)):
                _add(sp)
    return found


def resolve_entry_stream_key(entry: Any) -> str:
    """以與 vtpulse_list_library 相同的邏輯取得單場直播的正規化 stream_key（嚴禁暴露磁碟路徑）。"""
    from media_ops import compute_stream_key

    raw_sk = _clean_transcript_text(getattr(entry, "stream_key", ""), 200)
    if raw_sk and is_safe_logical_stream_key(raw_sk):
        return raw_sk
    src_url = str(getattr(entry, "source_url", "") or "").strip()
    if src_url:
        computed = _clean_transcript_text(compute_stream_key(src_url), 200)
        if computed and is_safe_logical_stream_key(computed):
            return computed
    return ""


def find_library_entry_by_stream_key(entries: Sequence[Any], stream_key: str) -> Optional[Any]:
    """依邏輯 stream_key 於本機直播庫清單中尋找對應場次（拒絕實體路徑）。"""
    if not is_safe_logical_stream_key(stream_key):
        return None
    target = stream_key.strip().casefold()
    for ent in entries:
        ent_sk = resolve_entry_stream_key(ent)
        if ent_sk and ent_sk.casefold() == target:
            return ent
    return None


def _extract_transcript_cache_segments_for_entry(
    entry: Any,
    transcript_cache: Optional[Dict[str, Any]],
) -> List[Tuple[float, float, str]]:
    """從 transcript_cache 中萃取屬於指定場次的 (start_sec, end_sec, text) 片段清單。"""
    if not transcript_cache:
        return []

    def _strip_media_suffix(s: str) -> str:
        low = (s or "").lower()
        for suf in ("_audio.mp3", "_audio.wav", ".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".wav"):
            if low.endswith(suf):
                return low[: -len(suf)]
        return low

    def _norm_key(s: str) -> str:
        return _NORM_KEY_RE.sub("", _strip_media_suffix(s))

    raw_targets: List[str] = []
    video_path = getattr(entry, "video_path", None)
    if video_path:
        vp = Path(video_path)
        raw_targets.extend([str(vp).lower(), vp.name.lower(), vp.stem.lower(), vp.parent.name.lower()])
    title = str(getattr(entry, "title", "") or "").strip()
    folder_name = str(getattr(entry, "folder_name", "") or "").strip()
    if title:
        raw_targets.append(title.lower())
    if folder_name:
        raw_targets.append(folder_name.lower())

    norm_targets: List[str] = []
    for rt in raw_targets:
        nt = _norm_key(rt)
        if len(nt) >= 3 and nt not in norm_targets:
            norm_targets.append(nt)

    match_keys: List[str] = []
    for k in transcript_cache.keys():
        kl = str(k).lower()
        k_head = kl.split("|", 1)[0].rsplit(":", 1)[0]
        k_norm = _norm_key(k_head)
        if any(rt and rt in kl for rt in raw_targets if len(rt) >= 3) or any(
            nt in k_norm or k_norm in nt for nt in norm_targets if k_norm
        ):
            match_keys.append(k)

    raw_items: List[Tuple[float, float, str]] = []
    seen: set[Tuple[int, str]] = set()
    for mk in match_keys:
        raw_val = transcript_cache.get(mk)
        if not raw_val:
            continue
        raw_lines: List[str] = []
        if isinstance(raw_val, str):
            raw_lines = raw_val.splitlines()
        elif isinstance(raw_val, (list, tuple)):
            if (
                len(raw_val) == 2
                and isinstance(raw_val[0], str)
                and isinstance(raw_val[1], str)
                and raw_val[0].strip().lower() in ("whisper", "subtitle", "cc", "vtt", "srt", "asr", "cache")
            ):
                raw_lines = raw_val[1].splitlines()
            else:
                for elem in raw_val:
                    if isinstance(elem, str):
                        raw_lines.extend(elem.splitlines())

        fallback_sec = 0.0
        km = _CACHE_KEY_WIN_RE.search(str(mk))
        if km:
            try:
                fallback_sec = float(km.group(1))
            except ValueError:
                fallback_sec = 0.0
        last_sec = fallback_sec

        for raw_line in raw_lines:
            s_line = raw_line.strip()
            if not s_line:
                continue
            m_sec = _TRANSCRIPT_SEC_LINE_RE.match(s_line)
            if m_sec:
                t_sec = float(m_sec.group(1))
                txt = m_sec.group(2).strip()
                last_sec = t_sec
            else:
                m = _TRANSCRIPT_LINE_RE.match(s_line)
                if m:
                    t_sec = float(_parse_ts_to_sec(m.group(1), m.group(2), m.group(3)))
                    txt = m.group(4).strip()
                    last_sec = t_sec
                else:
                    t_sec = last_sec
                    txt = s_line
            if not txt:
                continue
            dk = (int(t_sec // 2), txt)
            if dk in seen:
                continue
            seen.add(dk)
            raw_items.append((round(max(0.0, t_sec), 2), round(max(0.0, t_sec) + 3.0, 2), txt))

    raw_items.sort(key=lambda x: (x[0], x[1]))
    return raw_items


def search_library_transcripts(
    *,
    query: str,
    entries: Sequence[Any],
    stream_key: str = "",
    source: str = "all",
    limit: int = 20,
    transcript_cache: Optional[Dict[str, Any]] = None,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    跨場關鍵字搜尋（複用 search_vod_source 與 search_index.db SQLite FTS 索引）：
    - 嚴格只回傳去路徑化摘要清單（stream_key, title, streamer, start_sec, end_sec, source, text）。
    """
    clean_query = _clean_transcript_text(query, 200)
    if not clean_query:
        raise ValueError(tr_log("query 不可為空。"))
    eff_source = str(source or "all").strip().lower()
    if eff_source not in ("all", "subtitle", "chat"):
        raise ValueError(tr_log("source 僅允許 all、subtitle 或 chat。"))
    try:
        eff_limit = int(limit)
    except (TypeError, ValueError):
        eff_limit = 20
    eff_limit = max(1, min(eff_limit, 100))

    target_entries: List[Any] = list(entries)
    clean_sk_filter = str(stream_key or "").strip()
    if clean_sk_filter:
        if not is_safe_logical_stream_key(clean_sk_filter):
            raise ValueError(tr_log("stream_key 格式無效（不可包含本機路徑或控制字元）。"))
        matched_ent = find_library_entry_by_stream_key(target_entries, clean_sk_filter)
        target_entries = [matched_ent] if matched_ent is not None else []

    s_content = eff_source in ("all", "subtitle")
    s_chat = eff_source in ("all", "chat")

    results: List[Dict[str, Any]] = []
    total_found = 0

    for ent in target_entries:
        sub_files = collect_entry_sub_files(ent) if s_content else []
        chat_p = getattr(ent, "chat_path", None) if s_chat else None
        if chat_p is not None and not Path(chat_p).is_file():
            chat_p = None
        if not sub_files and chat_p is None and not (s_content and transcript_cache):
            continue

        vod_title = str(getattr(ent, "title", "") or getattr(ent, "folder_name", "") or "").strip()
        hits, cnt = search_vod_source(
            query=clean_query,
            vod_title=vod_title,
            video_path=getattr(ent, "video_path", None),
            chat_path=chat_p,
            sub_paths=sub_files,
            clip_files=(),
            clip_dir=None,
            vod_url=str(getattr(ent, "source_url", "") or ""),
            transcript_cache=transcript_cache if s_content else None,
            search_content=s_content,
            search_chat=s_chat,
            search_clips=False,
            only_with_clip=False,
            max_hits=max(eff_limit * 2, 100),
            db_path=db_path,
        )
        total_found += cnt
        if not hits or len(results) >= eff_limit:
            continue

        # 若命中字幕，補查對應 cue 的 end_sec（惰性解析，僅針對有命中的場次）
        sub_end_lookup: Dict[Tuple[int, str], float] = {}
        if any(h.source_type == "影片字幕" for h in hits) and sub_files:
            for sp in sub_files:
                for s_sec, e_sec, txt in parse_subtitle_segments(sp):
                    key = (int(s_sec), txt[:300])
                    if key not in sub_end_lookup:
                        sub_end_lookup[key] = e_sec

        ent_sk = resolve_entry_stream_key(ent)
        clean_title = _clean_transcript_text(vod_title, 200)
        clean_streamer = _clean_transcript_text(getattr(ent, "uploader", ""), 100)

        for h in hits:
            if len(results) >= eff_limit:
                break
            start_val = round(max(0.0, float(h.time_sec)), 2)
            norm_src = "chat" if h.source_type == "觀眾留言" else "subtitle"
            if norm_src == "chat":
                end_val = start_val
            else:
                end_val = sub_end_lookup.get((int(start_val), h.text[:300]), round(start_val + 3.0, 2))
                if end_val < start_val:
                    end_val = start_val
            results.append(
                {
                    "stream_key": ent_sk,
                    "title": clean_title,
                    "streamer": clean_streamer,
                    "start_sec": start_val,
                    "end_sec": round(end_val, 2),
                    "source": norm_src,
                    "text": _clean_transcript_text(h.text, 300),
                }
            )

    return {
        "ok": True,
        "query": clean_query,
        "count": len(results),
        "total": max(len(results), total_found),
        "items": results,
    }


def get_entry_transcript_segments(
    entry: Any,
    *,
    stream_key: str = "",
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    offset: int = 0,
    limit: int = 80,
    transcript_cache: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    依指定直播庫條目讀取字幕／逐字稿分段（支援時間區間篩選與分頁，嚴禁洩漏本機磁碟路徑）。
    """
    eff_offset = max(0, int(offset))
    eff_limit = max(1, min(int(limit), 200))

    raw_segments: List[Tuple[float, float, str]] = []
    for sp in collect_entry_sub_files(entry):
        parsed = parse_subtitle_segments(sp)
        if parsed:
            raw_segments = parsed
            break
    if not raw_segments and transcript_cache:
        raw_segments = _extract_transcript_cache_segments_for_entry(entry, transcript_cache)

    filtered: List[Tuple[float, float, str]] = []
    for s_sec, e_sec, txt in raw_segments:
        if start_sec is not None and e_sec < float(start_sec):
            continue
        if end_sec is not None and s_sec > float(end_sec):
            continue
        clean_txt = _clean_transcript_text(txt, 500)
        if not clean_txt:
            continue
        s_clean = round(max(0.0, float(s_sec)), 2)
        e_clean = round(max(s_clean, float(e_sec)), 2)
        filtered.append((s_clean, e_clean, clean_txt))

    total_segments = len(filtered)
    page = filtered[eff_offset : eff_offset + eff_limit]
    returned_count = len(page)
    resolved_sk = _clean_transcript_text(stream_key or resolve_entry_stream_key(entry), 200)
    return {
        "ok": True,
        "stream_key": resolved_sk,
        "total_segments": total_segments,
        "returned_count": returned_count,
        "has_more": (eff_offset + returned_count) < total_segments,
        "segments": [
            {
                "start_sec": s_c,
                "end_sec": e_c,
                "text": txt_c,
            }
            for s_c, e_c, txt_c in page
        ],
    }

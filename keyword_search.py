"""跨影片內容（字幕／逐字稿）、觀眾留言（彈幕）與既有切片的快速關鍵字搜尋引擎"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from dataclasses import dataclass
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
            conn = _open_search_db()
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

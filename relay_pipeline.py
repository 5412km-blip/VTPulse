"""relay_pipeline.py - 下載完成 → 自動接力轉錄／建索引（可選關鍵字命中摘要）背景接力管線。

核心職責：
- 接力作業狀態機（queued_download → waiting_library → transcribing → indexing → done / failed / cancelled），
  以原子寫入持久化至 cache/relay_jobs.json（排除於 Git 與開源釋出包）。
- 磁碟實測下載證據觀測（file_observed、active_temp_file、size_bytes、size_mb、size_growing、
  last_observed_at、download_history_matched、diagnosis），防止「嘴上排隊、實際沒抓」，且絕不暴露完整磁碟路徑。
- 單槽轉錄互斥保護（同一時間最多僅 1 筆接力轉錄，避免 GPU/VRAM 過載）與同 stream_key 去重／已建索引略過。
- 嚴格遵守「🔒 僅本機模式（local_only）」與執行緒安全規範。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple
import uuid

from i18n import tr_log

DEFAULT_RELAY_JOBS_PATH = Path(__file__).resolve().parent / "cache" / "relay_jobs.json"
DEFAULT_POLL_INTERVAL_SEC = 15.0
MAX_RELAY_STREAM_KEYS = 20
MAX_STORED_JOBS = 50

ITEM_QUEUED_DOWNLOAD = "queued_download"
ITEM_WAITING_LIBRARY = "waiting_library"
ITEM_TRANSCRIBING = "transcribing"
ITEM_INDEXING = "indexing"
ITEM_DONE = "done"
ITEM_FAILED = "failed"
ITEM_CANCELLED = "cancelled"

ACTIVE_ITEM_STATES = frozenset({
    ITEM_QUEUED_DOWNLOAD,
    ITEM_WAITING_LIBRARY,
    ITEM_TRANSCRIBING,
    ITEM_INDEXING,
})
TERMINAL_ITEM_STATES = frozenset({
    ITEM_DONE,
    ITEM_FAILED,
    ITEM_CANCELLED,
})

JOB_RUNNING = "running"
JOB_DONE = "done"
JOB_FAILED = "failed"
JOB_CANCELLED = "cancelled"

TEMP_FILE_SUFFIXES = (".part", ".ytdl", ".temp")
MEDIA_FILE_SUFFIXES = frozenset({
    ".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".m4v", ".avi",
    ".mp3", ".m4a", ".wav", ".opus", ".ogg", ".flac", ".aac",
})

_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|;,)\]]+")
_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|;,)\]]+")
_UNIX_HOME_RE = re.compile(r"(?i)/(?:Users|home)/[^\s\"'<>|;,)\]]+")


def _clean_relay_text(value: Any, max_len: int = 240) -> str:
    """移除控制字元與任何意外夾帶的本機實體磁碟路徑，並截斷長度。"""
    if value is None:
        return ""
    s = "".join(ch for ch in str(value) if ord(ch) >= 32 and ord(ch) != 127)
    s = _WIN_PATH_RE.sub("", s)
    s = _UNC_PATH_RE.sub("", s)
    s = _UNIX_HOME_RE.sub("", s)
    return s.strip()[:max_len]


def _format_iso_now(ts: Optional[float] = None) -> str:
    val = time.time() if ts is None else float(ts)
    try:
        return datetime.fromtimestamp(val).astimezone().isoformat(timespec="seconds")
    except Exception:
        return ""


def _extract_id_token_from_stream_key(stream_key: str) -> str:
    """自邏輯 stream_key（如 yt:dQw4w9WgXcQ 或 twitch:12345）擷取可供檔案比對的識別碼。"""
    sk = str(stream_key or "").strip()
    if ":" in sk:
        tail = sk.split(":", 1)[1].strip()
        if len(tail) >= 4:
            return tail
    return sk if len(sk) >= 4 else ""


def _is_temp_download_file(path: Path) -> bool:
    low = path.name.lower()
    return any(low.endswith(suf) for suf in TEMP_FILE_SUFFIXES)


def observe_stream_disk_evidence(
    stream_key: str,
    *,
    entries: Sequence[Any],
    downloads_dir: Path,
    video_downloads_dir: Optional[Path] = None,
    download_history_path: Optional[Path] = None,
    active_download_keys: Optional[Set[str]] = None,
    prev_evidence: Optional[Mapping[str, Any]] = None,
    now_ts: Optional[float] = None,
) -> Tuple[Dict[str, Any], Optional[Any], Optional[Path]]:
    """
    對單一 stream_key 進行真實磁碟下載證據觀測（嚴禁回傳任何本機實體路徑至證據字典）。
    回傳：(evidence_dict, matched_vod_entry_or_None, resolved_media_path_or_None)
    """
    from keyword_search import find_library_entry_by_stream_key
    from media_ops import compute_stream_key

    ts_now = time.time() if now_ts is None else float(now_ts)
    sk_clean = _clean_relay_text(stream_key, 200)
    sk_cf = sk_clean.casefold()
    id_tok = _extract_id_token_from_stream_key(sk_clean).casefold()

    matched_entry = find_library_entry_by_stream_key(entries, sk_clean)
    resolved_media: Optional[Path] = None
    candidate_dirs: List[Path] = []
    media_files: Dict[str, Path] = {}
    temp_files: Dict[str, Path] = {}

    def _add_file(p: Path) -> None:
        try:
            if not p.is_file():
                return
            k = os.path.normcase(str(p.resolve()))
        except OSError:
            return
        if _is_temp_download_file(p):
            temp_files[k] = p
        elif p.suffix.lower() in MEDIA_FILE_SUFFIXES:
            media_files[k] = p

    if matched_entry is not None:
        vp = getattr(matched_entry, "video_path", None)
        if vp is not None:
            vp_obj = Path(vp)
            _add_file(vp_obj)
            if vp_obj.is_file():
                resolved_media = vp_obj
            if vp_obj.parent.is_dir():
                candidate_dirs.append(vp_obj.parent)
        for seg in getattr(matched_entry, "segments", None) or ():
            if isinstance(seg, Mapping) and str(seg.get("path") or "").strip():
                sp = Path(str(seg["path"]))
                _add_file(sp)
                if resolved_media is None and sp.is_file():
                    resolved_media = sp
                if sp.parent.is_dir() and sp.parent not in candidate_dirs:
                    candidate_dirs.append(sp.parent)
        folder_name = str(getattr(matched_entry, "folder_name", "") or "").strip()
        if folder_name:
            cand_dir = Path(downloads_dir) / folder_name
            if cand_dir.is_dir() and cand_dir not in candidate_dirs:
                candidate_dirs.append(cand_dir)

    # 檢查 download_history.json 是否命中該 stream_key
    history_matched = False
    if download_history_path is not None and Path(download_history_path).is_file():
        try:
            raw_hist = json.loads(Path(download_history_path).read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            raw_hist = None
        if isinstance(raw_hist, dict):
            for rec in raw_hist.get("generic") or ():
                if not isinstance(rec, Mapping):
                    continue
                if str(rec.get("status") or "").strip() == "_deleted":
                    continue
                rec_url = str(rec.get("url") or "").strip()
                rec_sk = compute_stream_key(rec_url).casefold() if rec_url else ""
                rec_file_raw = str(rec.get("file") or "").strip()
                rec_id_hit = bool(
                    id_tok
                    and (
                        (rec_url and id_tok in rec_url.casefold())
                        or (rec_file_raw and id_tok in Path(rec_file_raw).name.casefold())
                    )
                )
                if (rec_sk and rec_sk == sk_cf) or rec_id_hit:
                    history_matched = True
                    if rec_file_raw:
                        fp = Path(rec_file_raw)
                        _add_file(fp)
                        if resolved_media is None and fp.is_file() and fp.suffix.lower() in MEDIA_FILE_SUFFIXES:
                            resolved_media = fp
                        if fp.parent.is_dir() and fp.parent not in candidate_dirs:
                            candidate_dirs.append(fp.parent)

    # 掃描已知場次目錄內的暫存檔（.part / .ytdl / .temp）
    for cdir in candidate_dirs:
        try:
            for child in cdir.iterdir():
                if child.is_file() and _is_temp_download_file(child):
                    _add_file(child)
        except OSError:
            continue

    # 若尚未於直播庫找到，仍掃描 downloads/ 與 video_downloads/ 中符合該影片 ID 的暫存檔／下載中檔
    if id_tok:
        scan_roots = [Path(downloads_dir)]
        if video_downloads_dir is not None:
            scan_roots.append(Path(video_downloads_dir))
        for root in scan_roots:
            if not root.is_dir():
                continue
            try:
                for child in root.iterdir():
                    if child.is_file():
                        if id_tok in child.name.casefold():
                            _add_file(child)
                            if resolved_media is None and child.suffix.lower() in MEDIA_FILE_SUFFIXES:
                                resolved_media = child
                    elif child.is_dir():
                        dir_hit = id_tok in child.name.casefold()
                        try:
                            for sub in child.iterdir():
                                if sub.is_file() and (dir_hit or id_tok in sub.name.casefold()):
                                    _add_file(sub)
                                    if resolved_media is None and sub.suffix.lower() in MEDIA_FILE_SUFFIXES:
                                        resolved_media = sub
                        except OSError:
                            continue
            except OSError:
                continue

    total_bytes = 0
    for fp in list(media_files.values()) + list(temp_files.values()):
        try:
            total_bytes += int(fp.stat().st_size)
        except OSError:
            continue

    active_temp = len(temp_files) > 0
    file_observed = (len(media_files) > 0) or active_temp
    has_active_dl = bool(active_download_keys and (sk_cf in active_download_keys or (id_tok and id_tok in active_download_keys)))

    prev_size = -1
    prev_missing = 0
    if isinstance(prev_evidence, Mapping):
        try:
            if prev_evidence.get("size_bytes") is not None:
                prev_size = int(prev_evidence.get("size_bytes") or 0)
        except (TypeError, ValueError):
            prev_size = -1
        try:
            prev_missing = max(0, int(prev_evidence.get("missing_streak") or 0))
        except (TypeError, ValueError):
            prev_missing = 0

    size_growing = (prev_size >= 0) and (total_bytes > prev_size)
    if (not file_observed) and (not active_temp) and (not has_active_dl):
        missing_streak = prev_missing + 1
    else:
        missing_streak = 0

    if active_temp or size_growing:
        diagnosis = "downloading_growing"
    elif (len(media_files) > 0) and (not active_temp) and (not has_active_dl) and total_bytes > 0:
        diagnosis = "ready_on_disk"
    elif has_active_dl:
        diagnosis = "queued_or_starting"
    else:
        diagnosis = "not_started_or_missing"

    evidence: Dict[str, Any] = {
        "file_observed": file_observed,
        "active_temp_file": active_temp,
        "size_bytes": total_bytes,
        "size_mb": round(total_bytes / (1024.0 * 1024.0), 3),
        "size_growing": size_growing,
        "last_observed_at": _format_iso_now(ts_now),
        "download_history_matched": history_matched,
        "has_active_download": has_active_dl,
        "missing_streak": missing_streak,
        "diagnosis": diagnosis,
    }
    return evidence, matched_entry, resolved_media


@dataclass
class RelayItemState:
    """單一 stream_key 於接力作業中的執行狀態與實測證據（絕不儲存本機實體路徑）。"""

    stream_key: str
    status: str = ITEM_QUEUED_DOWNLOAD
    progress: float = 0.0
    error: str = ""
    note: str = ""
    deduped: bool = False
    evidence: Dict[str, Any] = field(default_factory=dict)
    search_hits: List[Dict[str, Any]] = field(default_factory=list)
    updated_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stream_key": _clean_relay_text(self.stream_key, 200),
            "status": str(self.status or ITEM_QUEUED_DOWNLOAD),
            "progress": round(max(0.0, min(100.0, float(self.progress or 0.0))), 1),
            "error": _clean_relay_text(self.error, 240),
            "note": _clean_relay_text(self.note, 240),
            "deduped": bool(self.deduped),
            "evidence": dict(self.evidence or {}),
            "search_hits": list(self.search_hits or [])[:50],
            "updated_at": float(self.updated_at or 0.0),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Optional["RelayItemState"]:
        if not isinstance(raw, Mapping):
            return None
        sk = _clean_relay_text(raw.get("stream_key"), 200)
        if not sk:
            return None
        return cls(
            stream_key=sk,
            status=str(raw.get("status") or ITEM_QUEUED_DOWNLOAD),
            progress=float(raw.get("progress") or 0.0),
            error=_clean_relay_text(raw.get("error"), 240),
            note=_clean_relay_text(raw.get("note"), 240),
            deduped=bool(raw.get("deduped", False)),
            evidence=dict(raw.get("evidence") or {}) if isinstance(raw.get("evidence"), Mapping) else {},
            search_hits=list(raw.get("search_hits") or []) if isinstance(raw.get("search_hits"), list) else [],
            updated_at=float(raw.get("updated_at") or 0.0),
        )


@dataclass
class RelayJob:
    """一次自動接力管線作業。"""

    job_id: str
    status: str = JOB_RUNNING
    created_at: float = 0.0
    updated_at: float = 0.0
    glossary_category: str = ""
    diarize_enabled: bool = False
    search_query: str = ""
    on_error: str = "continue"
    items: List[RelayItemState] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        done_cnt = sum(1 for it in self.items if it.status == ITEM_DONE)
        fail_cnt = sum(1 for it in self.items if it.status == ITEM_FAILED)
        cancel_cnt = sum(1 for it in self.items if it.status == ITEM_CANCELLED)
        return {
            "job_id": _clean_relay_text(self.job_id, 64),
            "status": str(self.status or JOB_RUNNING),
            "created_at": _format_iso_now(self.created_at) if self.created_at > 0 else "",
            "updated_at": _format_iso_now(self.updated_at) if self.updated_at > 0 else "",
            "created_ts": float(self.created_at or 0.0),
            "updated_ts": float(self.updated_at or 0.0),
            "glossary_category": _clean_relay_text(self.glossary_category, 120),
            "diarize_enabled": bool(self.diarize_enabled),
            "search_query": _clean_relay_text(self.search_query, 200),
            "on_error": "stop" if self.on_error == "stop" else "continue",
            "total_items": len(self.items),
            "done_count": done_cnt,
            "failed_count": fail_cnt,
            "cancelled_count": cancel_cnt,
            "items": [it.to_dict() for it in self.items],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Optional["RelayJob"]:
        if not isinstance(raw, Mapping):
            return None
        jid = _clean_relay_text(raw.get("job_id"), 64)
        if not jid:
            return None
        items: List[RelayItemState] = []
        for row in raw.get("items") or ():
            it = RelayItemState.from_dict(row)
            if it is not None:
                items.append(it)
        return cls(
            job_id=jid,
            status=str(raw.get("status") or JOB_DONE),
            created_at=float(raw.get("created_ts") or 0.0),
            updated_at=float(raw.get("updated_ts") or 0.0),
            glossary_category=_clean_relay_text(raw.get("glossary_category"), 120),
            diarize_enabled=bool(raw.get("diarize_enabled", False)),
            search_query=_clean_relay_text(raw.get("search_query"), 200),
            on_error="stop" if str(raw.get("on_error") or "") == "stop" else "continue",
            items=items,
        )


def has_indexed_subtitle_for_entry(
    entry: Optional[Any],
    media_path: Optional[Path],
    *,
    db_path: Optional[Path] = None,
) -> Optional[Path]:
    """檢查該場次是否已有現成字幕檔且已收錄於 search_index.db；若有回傳該字幕路徑，否則回傳 None。"""
    from keyword_search import DEFAULT_SEARCH_INDEX_DB, _DB_LOCK, _open_search_db, collect_entry_sub_files

    target_db = Path(db_path) if db_path is not None else DEFAULT_SEARCH_INDEX_DB
    candidates: List[Path] = []
    if entry is not None:
        candidates.extend(collect_entry_sub_files(entry))
    if media_path is not None and media_path.is_file():
        same_srt = media_path.with_suffix(".srt")
        if same_srt.is_file() and same_srt not in candidates:
            candidates.insert(0, same_srt)
    if not candidates or not target_db.is_file():
        return None
    try:
        with _DB_LOCK:
            conn = _open_search_db(target_db)
            try:
                for sp in candidates:
                    fp_key = str(sp.resolve())
                    st = sp.stat()
                    row = conn.execute(
                        "SELECT mtime, size FROM indexed_files WHERE file_path = ?",
                        (fp_key,),
                    ).fetchone()
                    if row is not None and abs(float(row[0]) - float(st.st_mtime)) < 1e-3 and int(row[1]) == int(st.st_size):
                        return sp
            finally:
                conn.close()
    except Exception:
        return None
    return None


def index_subtitle_file_into_db(
    sub_path: Path,
    *,
    db_path: Optional[Path] = None,
) -> bool:
    """將字幕檔增量寫入／更新至 search_index.db 全文索引。"""
    from keyword_search import _DB_LOCK, _check_fts5_trigram, _ensure_file_indexed, _open_search_db

    if not sub_path or not sub_path.is_file():
        return False
    with _DB_LOCK:
        conn = _open_search_db(db_path)
        try:
            use_fts = _check_fts5_trigram(conn)
            _ensure_file_indexed(conn, sub_path, "影片字幕", use_fts)
            return True
        finally:
            conn.close()


class RelayPipelineManager:
    """
    下載完成 → 自動接力轉錄 → 更新 search_index.db 索引 → 選配關鍵字摘要之背景接力控制器。
    - 嚴格單槽互斥（同時最多僅 1 筆接力轉錄執行中）。
    - 支援外部事件喚醒（notify_download_completed）與輕量背景輪詢（預設 15 秒）。
    """

    def __init__(
        self,
        *,
        storage_path: Optional[Path] = None,
        db_path: Optional[Path] = None,
        scan_entries: Callable[[], Sequence[Any]],
        get_downloads_dir: Callable[[], Path],
        get_video_downloads_dir: Optional[Callable[[], Optional[Path]]] = None,
        get_download_history_path: Optional[Callable[[], Optional[Path]]] = None,
        get_active_download_keys: Optional[Callable[[], Set[str]]] = None,
        is_srt_busy: Optional[Callable[[], bool]] = None,
        is_local_only: Optional[Callable[[], bool]] = None,
        transcribe_media: Optional[Callable[[Path, str, str, bool, bool], Optional[Path]]] = None,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        clock: Optional[Callable[[], float]] = None,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._explicit_storage = storage_path is not None
        self.storage_path = Path(storage_path) if storage_path is not None else DEFAULT_RELAY_JOBS_PATH
        self.db_path = Path(db_path) if db_path is not None else None
        self._scan_entries = scan_entries
        self._get_downloads_dir = get_downloads_dir
        self._get_video_downloads_dir = get_video_downloads_dir or (lambda: None)
        self._get_download_history_path = get_download_history_path or (lambda: None)
        self._get_active_download_keys = get_active_download_keys or (lambda: set())
        self._is_srt_busy = is_srt_busy or (lambda: False)
        self._is_local_only = is_local_only or (
            lambda: os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        self._transcribe_media = transcribe_media
        self.poll_interval_sec = max(0.2, float(poll_interval_sec))
        self._clock = clock or time.time
        self._log = log or (lambda _m: None)

        self._lock = threading.Lock()
        self._transcribe_slot_lock = threading.Lock()
        self._jobs: List[RelayJob] = []
        self._cancel_flags: Dict[str, threading.Event] = {}
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.load()

    def _can_persist(self) -> bool:
        return self._explicit_storage or (os.environ.get("VTPULSE_TEST_MODE", "").strip() != "1")

    def load(self) -> None:
        if not self._can_persist() or not self.storage_path.is_file():
            return
        try:
            raw = json.loads(self.storage_path.read_text(encoding="utf-8"))
        except Exception:
            return
        rows = raw.get("jobs") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        loaded: List[RelayJob] = []
        for row in rows or ():
            job = RelayJob.from_dict(row)
            if job is not None:
                # 若前次程式意外中斷留下執行中狀態，安全重置回待觀察或失敗避免死鎖
                for it in job.items:
                    if it.status in (ITEM_TRANSCRIBING, ITEM_INDEXING):
                        it.status = ITEM_WAITING_LIBRARY
                        it.note = "interrupted_resumed"
                loaded.append(job)
        with self._lock:
            self._jobs = loaded[-MAX_STORED_JOBS:]

    def save(self) -> bool:
        if not self._can_persist():
            return False
        with self._lock:
            payload = {
                "version": 1,
                "updated_ts": float(self._clock()),
                "jobs": [j.to_dict() for j in self._jobs[-MAX_STORED_JOBS:]],
            }
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.storage_path.with_name(f"{self.storage_path.name}.{uuid.uuid4().hex[:6]}.tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(tmp_path), str(self.storage_path))
            return True
        except OSError:
            return False

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._wake_evt.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="vtp-relay-pipeline",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self._wake_evt.set()
        th = self._thread
        if th is not None and th.is_alive():
            try:
                th.join(timeout=2.0)
            except RuntimeError:
                pass
        self._thread = None

    def notify_download_completed(self, stream_key: str = "") -> None:
        """下載完成回呼鉤子：立即喚醒背景接力管線檢查素材與啟動下一階段。"""
        _ = stream_key
        self._wake_evt.set()

    def _run_loop(self) -> None:
        while not self._stop_evt.is_set():
            try:
                self.tick_once()
            except Exception:
                pass
            self._wake_evt.wait(timeout=self.poll_interval_sec)
            self._wake_evt.clear()

    def _active_stream_keys_in_other_jobs(self, exclude_job_id: str = "") -> Set[str]:
        active: Set[str] = set()
        for j in self._jobs:
            if j.job_id == exclude_job_id or j.status != JOB_RUNNING:
                continue
            for it in j.items:
                if it.status in ACTIVE_ITEM_STATES:
                    active.add(it.stream_key.casefold())
        return active

    def start_job(
        self,
        stream_keys: Sequence[str],
        *,
        glossary_category: str = "",
        diarize_enabled: bool = False,
        search_query: str = "",
        on_error: str = "continue",
        auto_start_worker: bool = True,
    ) -> Dict[str, Any]:
        """建立新的自動接力作業並立即執行首次磁碟實測觀測，不阻塞呼叫端。"""
        from keyword_search import is_safe_logical_stream_key

        if not stream_keys:
            raise ValueError(tr_log("stream_keys 不可為空。"))
        if len(stream_keys) > MAX_RELAY_STREAM_KEYS:
            raise ValueError(tr_log(f"單次接力最多僅允許 {MAX_RELAY_STREAM_KEYS} 筆 stream_key。"))

        dedup_keys: List[str] = []
        seen_cf: Set[str] = set()
        for raw_sk in stream_keys:
            if not is_safe_logical_stream_key(raw_sk):
                raise ValueError(tr_log("stream_key 格式無效（不可包含本機路徑或控制字元）。"))
            sk = str(raw_sk).strip()
            if sk.casefold() not in seen_cf:
                seen_cf.add(sk.casefold())
                dedup_keys.append(sk)

        entries = list(self._scan_entries() or ())
        dl_dir = self._get_downloads_dir()
        vdl_dir = self._get_video_downloads_dir()
        hist_p = self._get_download_history_path()
        active_dl = set(self._get_active_download_keys() or set())
        now_ts = float(self._clock())

        job_id = f"relay_{uuid.uuid4().hex[:10]}"
        items: List[RelayItemState] = []

        with self._lock:
            other_active = self._active_stream_keys_in_other_jobs()

        for sk in dedup_keys:
            ev, _ent, _mp = observe_stream_disk_evidence(
                sk,
                entries=entries,
                downloads_dir=dl_dir,
                video_downloads_dir=vdl_dir,
                download_history_path=hist_p,
                active_download_keys=active_dl,
                prev_evidence=None,
                now_ts=now_ts,
            )
            if sk.casefold() in other_active:
                items.append(
                    RelayItemState(
                        stream_key=sk,
                        status=ITEM_DONE,
                        progress=100.0,
                        note="deduped_active_in_other_job",
                        deduped=True,
                        evidence=ev,
                        updated_at=now_ts,
                    )
                )
            else:
                init_st = ITEM_WAITING_LIBRARY if ev.get("diagnosis") == "ready_on_disk" else ITEM_QUEUED_DOWNLOAD
                items.append(
                    RelayItemState(
                        stream_key=sk,
                        status=init_st,
                        progress=10.0 if init_st == ITEM_WAITING_LIBRARY else 0.0,
                        evidence=ev,
                        updated_at=now_ts,
                    )
                )

        all_done = all(it.status in TERMINAL_ITEM_STATES for it in items)
        job = RelayJob(
            job_id=job_id,
            status=JOB_DONE if all_done else JOB_RUNNING,
            created_at=now_ts,
            updated_at=now_ts,
            glossary_category=_clean_relay_text(glossary_category, 120),
            diarize_enabled=bool(diarize_enabled),
            search_query=_clean_relay_text(search_query, 200),
            on_error="stop" if str(on_error).strip().lower() == "stop" else "continue",
            items=items,
        )
        with self._lock:
            self._jobs.append(job)
            if len(self._jobs) > MAX_STORED_JOBS:
                self._jobs = self._jobs[-MAX_STORED_JOBS:]
            self._cancel_flags[job_id] = threading.Event()
            snap = job.to_dict()
        self.save()
        if auto_start_worker and not all_done:
            self.start()
            self._wake_evt.set()
        return snap

    def get_status(self, job_id: str = "", *, refresh_evidence: bool = True) -> Dict[str, Any]:
        """查詢指定 job_id 或最近作業摘要（即時刷新未完成項目的磁碟實測下載證據，絕不暴露實體路徑）。"""
        jid = _clean_relay_text(job_id, 64)
        if refresh_evidence:
            self._refresh_pending_evidence(target_job_id=jid)
        with self._lock:
            if jid:
                target = next((j for j in self._jobs if j.job_id == jid), None)
                if target is None:
                    return {"ok": False, "not_found": True, "http_status": 404}
                return {"ok": True, "job": target.to_dict()}
            recent = [j.to_dict() for j in reversed(self._jobs[-10:])]
            return {
                "ok": True,
                "count": len(recent),
                "latest_job": recent[0] if recent else None,
                "jobs": recent,
            }

    def cancel_job(self, job_id: str) -> Dict[str, Any]:
        """取消尚未開始的接力步驟（絕不刪除任何已下載影片或已產出 SRT）。"""
        jid = _clean_relay_text(job_id, 64)
        now_ts = float(self._clock())
        with self._lock:
            target = next((j for j in self._jobs if j.job_id == jid), None)
            if target is None:
                return {"ok": False, "not_found": True, "http_status": 404}
            evt = self._cancel_flags.setdefault(jid, threading.Event())
            evt.set()
            cancelled_cnt = 0
            for it in target.items:
                if it.status in (ITEM_QUEUED_DOWNLOAD, ITEM_WAITING_LIBRARY):
                    it.status = ITEM_CANCELLED
                    it.note = "cancelled_by_user"
                    it.updated_at = now_ts
                    cancelled_cnt += 1
            if not any(it.status in (ITEM_TRANSCRIBING, ITEM_INDEXING) for it in target.items):
                target.status = JOB_CANCELLED
            target.updated_at = now_ts
            snap = target.to_dict()
        self.save()
        return {
            "ok": True,
            "cancelled_items": cancelled_cnt,
            "job": snap,
        }

    def _refresh_pending_evidence(self, *, target_job_id: str = "") -> None:
        with self._lock:
            targets = [
                j for j in self._jobs
                if j.status == JOB_RUNNING and (not target_job_id or j.job_id == target_job_id)
            ]
            if not targets:
                return
            pairs: List[Tuple[str, str, Dict[str, Any]]] = []
            for j in targets:
                for it in j.items:
                    if it.status in (ITEM_QUEUED_DOWNLOAD, ITEM_WAITING_LIBRARY):
                        pairs.append((j.job_id, it.stream_key, dict(it.evidence or {})))
        if not pairs:
            return

        entries = list(self._scan_entries() or ())
        dl_dir = self._get_downloads_dir()
        vdl_dir = self._get_video_downloads_dir()
        hist_p = self._get_download_history_path()
        active_dl = set(self._get_active_download_keys() or set())
        now_ts = float(self._clock())

        updates: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for jid, sk, prev_ev in pairs:
            ev, _ent, _mp = observe_stream_disk_evidence(
                sk,
                entries=entries,
                downloads_dir=dl_dir,
                video_downloads_dir=vdl_dir,
                download_history_path=hist_p,
                active_download_keys=active_dl,
                prev_evidence=prev_ev,
                now_ts=now_ts,
            )
            updates[(jid, sk)] = ev

        changed = False
        with self._lock:
            for j in self._jobs:
                if j.status != JOB_RUNNING:
                    continue
                for it in j.items:
                    key = (j.job_id, it.stream_key)
                    if key not in updates or it.status not in (ITEM_QUEUED_DOWNLOAD, ITEM_WAITING_LIBRARY):
                        continue
                    ev = updates[key]
                    it.evidence = ev
                    it.updated_at = now_ts
                    if it.status == ITEM_QUEUED_DOWNLOAD and ev.get("diagnosis") == "ready_on_disk":
                        it.status = ITEM_WAITING_LIBRARY
                        it.progress = 10.0
                        changed = True
                    elif it.status == ITEM_WAITING_LIBRARY and ev.get("diagnosis") == "downloading_growing":
                        it.status = ITEM_QUEUED_DOWNLOAD
                        it.progress = 0.0
                        changed = True
                if changed:
                    j.updated_at = now_ts
        if changed:
            self.save()

    def tick_once(self) -> int:
        """執行單輪接力狀態推進；回傳本輪實際完成接力處理的項目數（單槽互斥）。"""
        self._refresh_pending_evidence()

        # 單槽互斥：若已有轉錄在跑或分頁 3 忙碌，絕不併發吃爆 GPU/VRAM
        if self._is_srt_busy():
            return 0
        if not self._transcribe_slot_lock.acquire(blocking=False):
            return 0

        processed = 0
        try:
            picked: Optional[Tuple[str, str, str, bool, str, str]] = None
            with self._lock:
                for j in self._jobs:
                    if j.status != JOB_RUNNING:
                        continue
                    c_evt = self._cancel_flags.get(j.job_id)
                    if c_evt is not None and c_evt.is_set():
                        self._finalize_job_locked(j, cancelled=True)
                        continue
                    for it in j.items:
                        if it.status == ITEM_WAITING_LIBRARY:
                            picked = (
                                j.job_id,
                                it.stream_key,
                                j.glossary_category,
                                j.diarize_enabled,
                                j.search_query,
                                j.on_error,
                            )
                            break
                    if picked is not None:
                        break
            if picked is None:
                self._finalize_completed_jobs()
                return 0

            job_id, sk, glossary_cat, diarize_en, search_q, on_err = picked
            self._process_single_item(
                job_id=job_id,
                stream_key=sk,
                glossary_category=glossary_cat,
                diarize_enabled=diarize_en,
                search_query=search_q,
                on_error=on_err,
            )
            processed = 1
            self._finalize_completed_jobs()
        finally:
            self._transcribe_slot_lock.release()
        return processed

    def _finalize_job_locked(self, job: RelayJob, *, cancelled: bool = False) -> None:
        now_ts = float(self._clock())
        if cancelled:
            for it in job.items:
                if it.status in (ITEM_QUEUED_DOWNLOAD, ITEM_WAITING_LIBRARY):
                    it.status = ITEM_CANCELLED
                    it.updated_at = now_ts
            job.status = JOB_CANCELLED
            job.updated_at = now_ts
            return
        if all(it.status in TERMINAL_ITEM_STATES for it in job.items):
            if any(it.status == ITEM_CANCELLED for it in job.items) and not any(it.status == ITEM_DONE for it in job.items):
                job.status = JOB_CANCELLED
            elif any(it.status == ITEM_FAILED for it in job.items) and not any(it.status == ITEM_DONE for it in job.items):
                job.status = JOB_FAILED
            else:
                job.status = JOB_DONE
            job.updated_at = now_ts

    def _finalize_completed_jobs(self) -> None:
        changed = False
        with self._lock:
            for j in self._jobs:
                if j.status == JOB_RUNNING and all(it.status in TERMINAL_ITEM_STATES for it in j.items):
                    self._finalize_job_locked(j)
                    changed = True
        if changed:
            self.save()

    def _update_item(
        self,
        job_id: str,
        stream_key: str,
        *,
        status: Optional[str] = None,
        progress: Optional[float] = None,
        error: Optional[str] = None,
        note: Optional[str] = None,
        deduped: Optional[bool] = None,
        search_hits: Optional[List[Dict[str, Any]]] = None,
        stop_rest_on_fail: bool = False,
    ) -> None:
        now_ts = float(self._clock())
        with self._lock:
            job = next((j for j in self._jobs if j.job_id == job_id), None)
            if job is None:
                return
            for it in job.items:
                if it.stream_key == stream_key:
                    if status is not None:
                        it.status = status
                    if progress is not None:
                        it.progress = float(progress)
                    if error is not None:
                        it.error = _clean_relay_text(error, 240)
                    if note is not None:
                        it.note = _clean_relay_text(note, 240)
                    if deduped is not None:
                        it.deduped = bool(deduped)
                    if search_hits is not None:
                        it.search_hits = list(search_hits)[:50]
                    it.updated_at = now_ts
                    break
            if stop_rest_on_fail:
                for it in job.items:
                    if it.status in (ITEM_QUEUED_DOWNLOAD, ITEM_WAITING_LIBRARY):
                        it.status = ITEM_CANCELLED
                        it.note = "stopped_after_previous_failure"
                        it.updated_at = now_ts
                job.status = JOB_FAILED
            job.updated_at = now_ts
        self.save()

    def _is_job_cancelled(self, job_id: str) -> bool:
        with self._lock:
            evt = self._cancel_flags.get(job_id)
        return bool(evt is not None and evt.is_set())

    def _process_single_item(
        self,
        *,
        job_id: str,
        stream_key: str,
        glossary_category: str,
        diarize_enabled: bool,
        search_query: str,
        on_error: str,
    ) -> None:
        from keyword_search import search_library_transcripts

        if self._is_job_cancelled(job_id):
            self._update_item(job_id, stream_key, status=ITEM_CANCELLED, note="cancelled_by_user")
            return

        entries = list(self._scan_entries() or ())
        ev, entry, media_path = observe_stream_disk_evidence(
            stream_key,
            entries=entries,
            downloads_dir=self._get_downloads_dir(),
            video_downloads_dir=self._get_video_downloads_dir(),
            download_history_path=self._get_download_history_path(),
            active_download_keys=set(self._get_active_download_keys() or set()),
            now_ts=float(self._clock()),
        )
        if media_path is None or not media_path.is_file():
            self._update_item(
                job_id,
                stream_key,
                status=ITEM_FAILED,
                error="media_file_missing_on_disk",
                stop_rest_on_fail=(on_error == "stop"),
            )
            return

        # 若已完成索引，直接略過重複轉錄，僅執行可選關鍵字檢索
        already_sub = has_indexed_subtitle_for_entry(entry, media_path, db_path=self.db_path)
        srt_path: Optional[Path] = already_sub
        was_deduped = already_sub is not None

        if srt_path is None:
            self._update_item(job_id, stream_key, status=ITEM_TRANSCRIBING, progress=30.0)
            if self._transcribe_media is None:
                self._update_item(
                    job_id,
                    stream_key,
                    status=ITEM_FAILED,
                    error="transcriber_not_configured",
                    stop_rest_on_fail=(on_error == "stop"),
                )
                return
            is_local = bool(self._is_local_only())
            try:
                srt_path = self._transcribe_media(
                    media_path,
                    stream_key,
                    glossary_category,
                    diarize_enabled,
                    is_local,
                )
            except Exception as exc:
                self._update_item(
                    job_id,
                    stream_key,
                    status=ITEM_FAILED,
                    error=_clean_relay_text(str(exc), 240) or "transcribe_failed",
                    stop_rest_on_fail=(on_error == "stop"),
                )
                return

            if self._is_job_cancelled(job_id):
                self._update_item(job_id, stream_key, status=ITEM_CANCELLED, note="cancelled_after_transcribe")
                return
            if srt_path is None or not Path(srt_path).is_file():
                self._update_item(
                    job_id,
                    stream_key,
                    status=ITEM_FAILED,
                    error="srt_output_not_found",
                    stop_rest_on_fail=(on_error == "stop"),
                )
                return

        # 階段：更新 search_index.db 全文索引
        self._update_item(job_id, stream_key, status=ITEM_INDEXING, progress=80.0, deduped=was_deduped)
        try:
            if not was_deduped and srt_path is not None:
                index_subtitle_file_into_db(Path(srt_path), db_path=self.db_path)
        except Exception as exc:
            self._update_item(
                job_id,
                stream_key,
                status=ITEM_FAILED,
                error=_clean_relay_text(str(exc), 240) or "index_failed",
                stop_rest_on_fail=(on_error == "stop"),
            )
            return

        # 可選：執行一次本機關鍵字檢索並寫入去路徑化命中摘要
        hits_out: List[Dict[str, Any]] = []
        if search_query:
            try:
                fresh_entries = list(self._scan_entries() or ())
                sr = search_library_transcripts(
                    query=search_query,
                    entries=fresh_entries,
                    stream_key=stream_key,
                    source="all",
                    limit=20,
                    db_path=self.db_path,
                )
                hits_out = list(sr.get("items") or [])
            except Exception:
                hits_out = []

        note_val = "reused_existing_index" if was_deduped else "completed"
        self._update_item(
            job_id,
            stream_key,
            status=ITEM_DONE,
            progress=100.0,
            note=note_val,
            deduped=was_deduped,
            search_hits=hits_out,
        )
        _ = ev

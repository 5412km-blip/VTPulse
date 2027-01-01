"""live_scheduler.py - 預約直播側錄排程引擎與 Windows 防休眠控制器。

提供高內聚、可完全離線測試的預約排程核心：
- ScheduledLiveItem 資料模型（含第二、三階段接力／多視角連動預留欄位）
- 分級智慧輪詢間隔計算（>15 分鐘 300s、<=15 分鐘 30s、超時自動標記 expired）
- 輕量公開網址探測（防 SSRF、遵守僅本機模式、Windows 子行程 CREATE_NO_WINDOW）
- WindowsSleepInhibitor（ES_CONTINUOUS | ES_SYSTEM_REQUIRED，僅阻系統休眠、螢幕可關閉）
- LiveScheduleManager 背景排程器與原子持久化（cache/live_schedules.json）
"""

from __future__ import annotations

import atexit
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import html as html_lib
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple
import urllib.parse
import urllib.request
import uuid

from bot import normalize_live_quality_preset
from i18n import tr_log

DEFAULT_SCHEDULES_PATH = Path(__file__).resolve().parent / "cache" / "live_schedules.json"
DEFAULT_CHANNEL_ALIASES_PATH = Path(__file__).resolve().parent / "cache" / "channel_aliases.json"

MAX_CHANNEL_ALIASES_PER_ENTRY = 10
MAX_LIST_CHANNELS = 200
MAX_CHANNEL_NAME_LEN = 100
MAX_CHANNEL_URL_LEN = 300
MAX_PROBE_CHANNEL_ITEMS = 20
MAX_PROBE_TITLE_LEN = 200

_CHANNEL_ALIASES_LOCK = threading.Lock()
_YT_INITIAL_DATA_RE = re.compile(r"(?:var\s+|window\[['\"]ytInitialData['\"]\]\s*=\s*|ytInitialData\s*=\s*)\{")

MODE_WAITING_ROOM = "waiting_room"
MODE_CHANNEL_WINDOW = "channel_window"
VALID_MODES = frozenset({MODE_WAITING_ROOM, MODE_CHANNEL_WINDOW})

PROJECT_TYPE_RELAY = "relay"
PROJECT_TYPE_COLLAB = "collab"
VALID_PROJECT_TYPES = frozenset({PROJECT_TYPE_RELAY, PROJECT_TYPE_COLLAB})

STATUS_PENDING = "pending"
STATUS_MONITORING = "monitoring"
STATUS_RECORDING = "recording"
STATUS_COMPLETED = "completed"
STATUS_EXPIRED = "expired"
STATUS_PAUSED = "paused"
STATUS_SKIPPED = "skipped"
STATUS_CANCELLED = "cancelled"
STATUS_ERROR = "error"

ACTIVE_WAIT_STATUSES = frozenset({STATUS_PENDING, STATUS_MONITORING})
FINISHED_STATUSES = frozenset({STATUS_COMPLETED, STATUS_EXPIRED, STATUS_SKIPPED, STATUS_CANCELLED, STATUS_ERROR})

POLL_FAR_INTERVAL_SEC = 300.0
POLL_NEAR_INTERVAL_SEC = 30.0
WAITING_ROOM_NEAR_WINDOW_SEC = 900.0
CHANNEL_WINDOW_WARMUP_SEC = 300.0

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def clamp_max_concurrent_live_records(value: Any, default: int = 3) -> int:
    """將平行直播側錄上限安全夾限於 1～10 場。"""
    try:
        num = int(str(value).strip())
    except (TypeError, ValueError):
        num = int(default)
    return max(1, min(10, num))


def _collab_folder_name(value: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value or "")).strip(" .")[:100].rstrip(" .")
    if not name or name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", *("COM%d" % i for i in range(1, 10)), *("LPT%d" % i for i in range(1, 10))}:
        return "collab"
    return name


def compute_collab_member_offset(anchor_item, member_item) -> Tuple[float, str]:
    if anchor_item.id == member_item.id:
        return 0.0, "anchor"
    a, m = anchor_item.manual_sync_sec, member_item.manual_sync_sec
    if a is not None and m is not None and a >= 0 and m >= 0:
        return float(m - a), "manual"
    if anchor_item.actual_start_utc > 0 and member_item.actual_start_utc > 0:
        source = "record_utc" if member_item.capture_strategy == "live_record" else "metadata"
        return float(anchor_item.actual_start_utc - member_item.actual_start_utc), source
    return float(member_item.offset_sec or 0), "unset"


def map_anchor_ranges_to_member(anchor_ranges, offset_sec, padding_sec=15.0) -> List[dict]:
    padding = max(0.0, min(120.0, float(padding_sec)))
    result = []
    for i, entry in enumerate(anchor_ranges, 1):
        if isinstance(entry, Mapping):
            idx, start, end, title = entry.get("highlight_index", i), entry["start"], entry["end"], entry.get("title", "")
        else:
            idx, start, end, title = entry
        start, end = float(start), float(end)
        raw_start, raw_end = start + offset_sec - padding, end + offset_sec + padding
        row = dict(highlight_index=idx, anchor_start=start, anchor_end=end,
                   dl_start=max(0.0, raw_start), dl_end=raw_end, title=str(title))
        if raw_end <= 0:
            row.update(skipped=True, skip_reason="before_member_start")
        else:
            row["skipped"] = False
        result.append(row)
    return result


def resolve_collab_output_dir(project, base_downloads_dir) -> Path:
    root = (Path(base_downloads_dir) / "collabs").resolve()
    target = (root / _collab_folder_name(project.collab_folder_name or project.name)).resolve()
    if target.parent != root:
        raise ValueError("Invalid collaboration folder")
    return target


def ensure_collab_dir(project, base_downloads_dir) -> Path:
    path = resolve_collab_output_dir(project, base_downloads_dir)
    path.mkdir(parents=True, exist_ok=True)
    (path / ".vtpulse_collab_dir").touch(exist_ok=True)
    return path


def build_collab_highlight_stem(highlight_index, member_label, dl_start, dl_end, title="") -> str:
    def stamp(sec):
        n = max(0, int(sec))
        return "%02dh%02dm%02ds" % (n // 3600, n // 60 % 60, n % 60)
    return "H%02d_%s_%s-%s" % (int(highlight_index), _collab_folder_name(member_label), stamp(dl_start), stamp(dl_end))


def write_collab_manifest(directory, project, members):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    payload = dict(project_name=project.name, anchor_item_id=project.anchor_item_id,
                   highlight_ranges=project.highlight_ranges,
                   members=[m.to_dict() for m in members])
    tmp = directory / ("manifest_%s.tmp" % uuid.uuid4().hex)
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(directory / "collab_manifest.json"))


@dataclass
class ScheduledLiveItem:
    """單筆預約直播側錄項目（向後相容預留接力／多視角連動企劃欄位）。"""

    id: str
    url: str
    mode: str = MODE_WAITING_ROOM
    title: str = ""
    streamer: str = ""
    scheduled_start_ts: float = 0.0
    window_end_ts: float = 0.0
    grace_minutes: int = 60
    quality: str = "best"
    live_from_start: bool = True
    target_group: str = ""
    status: str = STATUS_PENDING
    last_checked_ts: float = 0.0
    last_error: str = ""
    created_ts: float = 0.0
    triggered_stream_key: str = ""
    # 第二、三階段（🚩 接力企劃 / 🤝 連動多視角企劃）預留相容欄位
    project_id: str = ""
    project_type: str = ""
    order_index: int = 0
    role: str = ""
    capture_strategy: str = "vod_highlights"
    actual_start_utc: float = 0.0
    manual_sync_sec: Optional[float] = None
    offset_sec: float = 0.0
    offset_source: str = "unset"
    downloaded_clips: List[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.id = str(self.id or uuid.uuid4().hex[:12]).strip()
        self.url = str(self.url or "").strip()
        self.mode = self.mode if self.mode in VALID_MODES else MODE_WAITING_ROOM
        self.title = str(self.title or "").strip()
        self.streamer = str(self.streamer or "").strip()
        self.scheduled_start_ts = max(0.0, float(self.scheduled_start_ts or 0.0))
        self.window_end_ts = max(0.0, float(self.window_end_ts or 0.0))
        try:
            self.grace_minutes = max(5, min(720, int(self.grace_minutes)))
        except (TypeError, ValueError):
            self.grace_minutes = 60
        self.quality = normalize_live_quality_preset(self.quality)
        self.live_from_start = bool(self.live_from_start)
        self.target_group = str(self.target_group or "").strip()
        self.status = str(self.status or STATUS_PENDING).strip() or STATUS_PENDING
        self.last_checked_ts = max(0.0, float(self.last_checked_ts or 0.0))
        self.last_error = str(self.last_error or "").strip()
        self.created_ts = float(self.created_ts or time.time())
        self.triggered_stream_key = str(self.triggered_stream_key or "").strip()
        self.project_id = str(self.project_id or "").strip()
        self.project_type = str(self.project_type or "").strip()
        try:
            self.order_index = int(self.order_index or 0)
        except (TypeError, ValueError):
            self.order_index = 0
        self.role = str(self.role or "").strip()
        self.capture_strategy = self.capture_strategy if self.capture_strategy in ("live_record", "vod_highlights") else "vod_highlights"
        self.downloaded_clips = list(self.downloaded_clips or [])

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Optional["ScheduledLiveItem"]:
        if not isinstance(raw, Mapping):
            return None
        url = str(raw.get("url") or "").strip()
        if not url:
            return None
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex[:12]),
            url=url,
            mode=str(raw.get("mode") or MODE_WAITING_ROOM),
            title=str(raw.get("title") or ""),
            streamer=str(raw.get("streamer") or ""),
            scheduled_start_ts=float(raw.get("scheduled_start_ts") or 0.0),
            window_end_ts=float(raw.get("window_end_ts") or 0.0),
            grace_minutes=int(raw.get("grace_minutes") if raw.get("grace_minutes") is not None else 60),
            quality=str(raw.get("quality") or "best"),
            live_from_start=bool(raw.get("live_from_start", True)),
            target_group=str(raw.get("target_group") or ""),
            status=str(raw.get("status") or STATUS_PENDING),
            last_checked_ts=float(raw.get("last_checked_ts") or 0.0),
            last_error=str(raw.get("last_error") or ""),
            created_ts=float(raw.get("created_ts") or time.time()),
            triggered_stream_key=str(raw.get("triggered_stream_key") or ""),
            project_id=str(raw.get("project_id") or ""),
            project_type=str(raw.get("project_type") or ""),
            order_index=int(raw.get("order_index") or 0),
            role=str(raw.get("role") or ""),
            capture_strategy=str(raw.get("capture_strategy") or "vod_highlights"),
            actual_start_utc=float(raw.get("actual_start_utc") or 0),
            manual_sync_sec=raw.get("manual_sync_sec"),
            offset_sec=float(raw.get("offset_sec") or 0),
            offset_source=str(raw.get("offset_source") or "unset"),
            downloaded_clips=list(raw.get("downloaded_clips") or []),
        )


@dataclass
class EventProject:
    """企劃排程容器（第二階段 relay 接力企劃；第三階段 collab 多視角連動企劃共用）。"""

    id: str
    name: str
    project_type: str = PROJECT_TYPE_RELAY
    enabled: bool = True
    default_quality: str = "best"
    live_from_start: bool = True
    auto_group: bool = True
    target_group: str = ""
    created_ts: float = 0.0
    notes: str = ""
    anchor_item_id: str = ""
    highlight_padding_sec: float = 15.0
    collab_folder_name: str = ""
    highlight_ranges: List[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.id = str(self.id or uuid.uuid4().hex[:12]).strip()
        self.name = str(self.name or "").strip() or "Relay Project"
        self.project_type = self.project_type if self.project_type in VALID_PROJECT_TYPES else PROJECT_TYPE_RELAY
        self.enabled = bool(self.enabled)
        self.default_quality = normalize_live_quality_preset(self.default_quality)
        self.live_from_start = bool(self.live_from_start)
        self.auto_group = bool(self.auto_group)
        self.target_group = str(self.target_group or "").strip() or self.name
        self.created_ts = float(self.created_ts or time.time())
        self.notes = str(self.notes or "").strip()
        self.highlight_padding_sec = max(0.0, min(120.0, float(self.highlight_padding_sec)))
        self.highlight_ranges = list(self.highlight_ranges or [])
        self.collab_folder_name = _collab_folder_name(self.collab_folder_name or self.name)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Optional["EventProject"]:
        if not isinstance(raw, Mapping):
            return None
        name = str(raw.get("name") or "").strip()
        if not name:
            return None
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex[:12]),
            name=name,
            project_type=str(raw.get("project_type") or PROJECT_TYPE_RELAY),
            enabled=bool(raw.get("enabled", True)),
            default_quality=str(raw.get("default_quality") or "best"),
            live_from_start=bool(raw.get("live_from_start", True)),
            auto_group=bool(raw.get("auto_group", True)),
            target_group=str(raw.get("target_group") or name),
            created_ts=float(raw.get("created_ts") or time.time()),
            notes=str(raw.get("notes") or ""),
            anchor_item_id=str(raw.get("anchor_item_id") or ""),
            highlight_padding_sec=float(raw.get("highlight_padding_sec", 15.0)),
            collab_folder_name=str(raw.get("collab_folder_name") or ""),
            highlight_ranges=list(raw.get("highlight_ranges") or []),
        )


_BULK_URL_RE = re.compile(r"https?://[^\s<>\"'\u3000]+", re.IGNORECASE)
_TRAILING_URL_PUNCT = ".,;:!?)]}）】》」』〉、，。；：！？…\"'"


def extract_urls_from_bulk_text(raw_text: str) -> List[str]:
    """自混雜文字（推特時程表、YouTube 說明欄等）精準抽出合法 http(s):// 網址並保序去重。"""
    if not raw_text:
        return []
    seen: Set[str] = set()
    urls: List[str] = []
    for match in _BULK_URL_RE.finditer(str(raw_text)):
        cand = match.group(0).strip()
        while cand and cand[-1] in _TRAILING_URL_PUNCT:
            if cand[-1] == ")" and cand.count("(") >= cand.count(")"):
                break
            cand = cand[:-1]
        if not cand:
            continue
        try:
            parsed = urllib.parse.urlsplit(cand)
        except ValueError:
            continue
        if parsed.scheme.lower() not in ("http", "https") or not (parsed.hostname or "").strip():
            continue
        if cand not in seen:
            seen.add(cand)
            urls.append(cand)
    return urls


def format_relay_leg_title(title: str, order_index: int) -> str:
    """為接力企劃棒次標題加上 [01] / [02] 前綴（若已含相同棒次前綴則不重複疊加）。"""
    clean_title = str(title or "").strip()
    try:
        idx = int(order_index or 0)
    except (TypeError, ValueError):
        idx = 0
    if idx <= 0:
        return clean_title
    prefix = f"[{idx:02d}] "
    if re.match(rf"^\[0*{idx}\]\s*", clean_title):
        return clean_title
    return f"{prefix}{clean_title}" if clean_title else prefix.strip()


def sort_relay_items_by_schedule(items: Sequence[ScheduledLiveItem]) -> List[ScheduledLiveItem]:
    """有 scheduled_start_ts > 0 者依開播時間由早到晚排序，無時間者維持原順序排於後方，並重編連續 order_index (1..N)。"""
    indexed = list(enumerate(items))
    with_ts = [(i, it) for i, it in indexed if float(it.scheduled_start_ts or 0.0) > 0.0]
    without_ts = [(i, it) for i, it in indexed if float(it.scheduled_start_ts or 0.0) <= 0.0]
    with_ts.sort(key=lambda pair: (float(pair[1].scheduled_start_ts), pair[0]))
    ordered = [it for _, it in with_ts] + [it for _, it in without_ts]
    for new_idx, it in enumerate(ordered, start=1):
        it.order_index = new_idx
    return ordered


def probe_relay_urls_batch(
    urls: Sequence[str],
    *,
    local_only: Optional[bool] = None,
    prober: Optional[Callable[[str, Optional[bool]], Dict[str, Any]]] = None,
    delay_sec: float = 0.25,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> List[Dict[str, Any]]:
    """批次輕量探測多筆待機室網址（嚴守僅本機模式、溫和節流、支援進度回呼與取消）。"""
    is_local = bool(local_only) if local_only is not None else (
        os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
    )
    clean_urls = [str(u).strip() for u in (urls or ()) if str(u).strip()]
    if not clean_urls:
        return []
    if is_local:
        return [
            {
                "url": u,
                "ok": False,
                "local_only": True,
                "error": "local_only",
                "title": "",
                "uploader": "",
                "scheduled_start_ts": 0.0,
                "release_timestamp": 0.0,
                "live_status": "",
                "is_live": False,
            }
            for u in clean_urls
        ]
    probe_fn = prober or (lambda u, lo: probe_live_schedule_url(u, local_only=lo))
    total = len(clean_urls)
    results: List[Dict[str, Any]] = []
    gap = max(0.0, float(delay_sec or 0.0))
    for idx, url in enumerate(clean_urls, start=1):
        if cancel_event is not None and cancel_event.is_set():
            break
        if callable(progress_cb):
            try:
                progress_cb(idx, total, url)
            except Exception:
                pass
        try:
            res = probe_fn(url, False)
            row = dict(res) if isinstance(res, Mapping) else {"ok": False, "error": "probe_failed"}
        except Exception as exc:
            row = {"ok": False, "error": str(exc)[:180]}
        row["url"] = url
        results.append(row)
        if gap > 0.0 and idx < total:
            if cancel_event is not None:
                if cancel_event.wait(timeout=gap):
                    break
            else:
                time.sleep(gap)
    return results


def get_relay_handoff_watch_ids(
    projects: Sequence[EventProject],
    items: Sequence[ScheduledLiveItem],
    *,
    now_ts: Optional[float] = None,
) -> Set[str]:
    """
    滑動重疊交接監控（Sliding Overlap Handoff）：
    針對每個啟用中的接力企劃，找出目前活躍棒次（第 k 棒）；只要第 k 棒正在錄製中或已進入高頻期，
    自動將緊接在後的下一位未完成待命棒次（第 k+1 棒）納入 30 秒高頻交接預監控集合。
    """
    now_f = time.time() if now_ts is None else float(now_ts)
    enabled_relay_ids = {
        p.id for p in (projects or ()) if bool(p.enabled) and p.project_type == PROJECT_TYPE_RELAY
    }
    if not enabled_relay_ids:
        return set()

    by_proj: Dict[str, List[ScheduledLiveItem]] = {}
    for it in items or ():
        if it.project_id in enabled_relay_ids:
            by_proj.setdefault(it.project_id, []).append(it)

    watch_ids: Set[str] = set()
    active_or_rec = {STATUS_RECORDING, STATUS_MONITORING, STATUS_PENDING}
    for proj_items in by_proj.values():
        ordered = sorted(
            proj_items,
            key=lambda x: (x.order_index if x.order_index > 0 else 10**9, x.created_ts, x.id),
        )
        cur_idx = -1
        for i, it in enumerate(ordered):
            if it.status in active_or_rec:
                cur_idx = i
                break
        if cur_idx < 0:
            continue
        cur_item = ordered[cur_idx]
        cur_is_hot = cur_item.status == STATUS_RECORDING
        if not cur_is_hot and cur_item.status in ACTIVE_WAIT_STATUSES:
            iv = compute_next_poll_interval(cur_item, now_f)
            if iv is not None and iv <= POLL_NEAR_INTERVAL_SEC:
                cur_is_hot = True
        if not cur_is_hot:
            continue
        # 往後找第一位尚未完成／略過／逾期／取消的待命棒次作為交接預監控目標
        for nxt in ordered[cur_idx + 1:]:
            if nxt.status in ACTIVE_WAIT_STATUSES and not is_schedule_expired(nxt, now_f):
                watch_ids.add(nxt.id)
                break
    return watch_ids


def is_schedule_expired(item: ScheduledLiveItem, now_ts: float) -> bool:
    """判斷預約項目是否已超過容錯時間或監控時間窗。"""
    if item.status not in ACTIVE_WAIT_STATUSES:
        return False
    if item.mode == MODE_CHANNEL_WINDOW:
        return item.window_end_ts > 0.0 and float(now_ts) > item.window_end_ts
    # waiting_room
    if item.scheduled_start_ts > 0.0:
        deadline = item.scheduled_start_ts + max(1, int(item.grace_minutes)) * 60.0
        return float(now_ts) > deadline
    return False


def compute_next_poll_interval(
    item: ScheduledLiveItem,
    now_ts: float,
    *,
    force_handoff_watch: bool = False,
) -> Optional[float]:
    """
    計算下一次輪詢的建議間隔（秒）；回傳 None 表示目前不需輪詢（已結束／暫停／錄製中／已逾期）。
    - force_handoff_watch=True（接力企劃交接預監控棒次）：直接套用 30 秒高頻檢查。
    - waiting_room：距離開播 >15 分鐘每 300 秒；<=15 分鐘至容錯截止內每 30 秒；超時回傳 None。
    - channel_window：進入提前 5 分鐘熱身窗前最多每 300 秒；窗內每 30 秒；超過 window_end_ts 回傳 None。
    """
    if item.status not in ACTIVE_WAIT_STATUSES:
        return None
    now_f = float(now_ts)
    if is_schedule_expired(item, now_f):
        return None
    if force_handoff_watch:
        return POLL_NEAR_INTERVAL_SEC

    if item.mode == MODE_CHANNEL_WINDOW:
        if item.scheduled_start_ts > 0.0:
            warmup_start = item.scheduled_start_ts - CHANNEL_WINDOW_WARMUP_SEC
            if now_f < warmup_start:
                return min(POLL_FAR_INTERVAL_SEC, max(1.0, warmup_start - now_f))
        return POLL_NEAR_INTERVAL_SEC

    # waiting_room
    if item.scheduled_start_ts <= 0.0:
        return POLL_NEAR_INTERVAL_SEC
    delta = item.scheduled_start_ts - now_f
    if delta > WAITING_ROOM_NEAR_WINDOW_SEC:
        return POLL_FAR_INTERVAL_SEC
    return POLL_NEAR_INTERVAL_SEC


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_YT_PLAYER_RESP_RE = re.compile(r"(?:var\s+)?ytInitialPlayerResponse\s*=\s*\{")
_YOUTUBE_HTML_MAX_BYTES = 3 * 1024 * 1024
_YOUTUBE_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _strip_ansi(text: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", str(text or "")).strip()


def _parse_iso_or_epoch_ts(raw: Any) -> float:
    """解析 Unix 秒數或 ISO-8601 時間字串（完整相容 Python 3.9.9 的 Z 尾碼與時區偏移）。"""
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val > 0.0 else 0.0
    s = str(raw).strip()
    if not s:
        return 0.0
    if s.isdigit():
        val = float(int(s))
        return val if val > 0.0 else 0.0
    try:
        val = float(s)
        return val if val > 0.0 else 0.0
    except ValueError:
        pass
    iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = dt.timestamp()
        return ts if ts > 0.0 else 0.0
    except ValueError:
        return 0.0


def _is_youtube_watch_or_live_url(url: str) -> bool:
    """判斷是否為 YouTube 影片／待機室網址（watch?v=、youtu.be/、/live/）。"""
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    path = (parsed.path or "").strip("/")
    if host == "youtu.be":
        return bool(path)
    if host == "youtube.com" or host.endswith(".youtube.com"):
        if path == "watch":
            qs = urllib.parse.parse_qs(parsed.query)
            return bool((qs.get("v") or [""])[0].strip())
        if path.startswith("live/") and len(path.split("/")) >= 2 and path.split("/")[1]:
            return True
    return False


def _extract_yt_initial_player_response(html_text: str) -> Optional[Dict[str, Any]]:
    """以 json.JSONDecoder().raw_decode() 自 YouTube 觀看頁精準解析 ytInitialPlayerResponse。"""
    if not html_text:
        return None
    decoder = json.JSONDecoder()
    for match in _YT_PLAYER_RESP_RE.finditer(html_text):
        brace_idx = match.end() - 1
        try:
            obj, _end = decoder.raw_decode(html_text, brace_idx)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _extract_meta_content(html_text: str, attr_name: str, attr_value: str) -> str:
    pat1 = re.compile(
        rf'<meta[^>]+{attr_name}=["\']{re.escape(attr_value)}["\'][^>]+content=["\']([^"\']+)["\']',
        re.IGNORECASE,
    )
    pat2 = re.compile(
        rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+{attr_name}=["\']{re.escape(attr_value)}["\']',
        re.IGNORECASE,
    )
    m = pat1.search(html_text) or pat2.search(html_text)
    return html_lib.unescape(m.group(1)).strip() if m else ""


def parse_youtube_watch_html_probe(
    html_text: str,
    *,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """
    純函式解析 YouTube 公開觀看頁 HTML（供待機室與直播即時狀態探測，可完全離線單元測試）。
    回傳統一結構：ok, is_live, live_status, release_timestamp, scheduled_start_ts, title, uploader, local_only, error, source。
    """
    now_f = time.time() if now_ts is None else float(now_ts)
    text = str(html_text or "")
    player = _extract_yt_initial_player_response(text)

    video_details = player.get("videoDetails") if isinstance(player, dict) and isinstance(player.get("videoDetails"), dict) else {}
    playability = player.get("playabilityStatus") if isinstance(player, dict) and isinstance(player.get("playabilityStatus"), dict) else {}
    micro_outer = player.get("microformat") if isinstance(player, dict) and isinstance(player.get("microformat"), dict) else {}
    micro = micro_outer.get("playerMicroformatRenderer") if isinstance(micro_outer.get("playerMicroformatRenderer"), dict) else {}
    live_bd = micro.get("liveBroadcastDetails") if isinstance(micro.get("liveBroadcastDetails"), dict) else {}

    # 1. 標題
    micro_title = micro.get("title")
    micro_title_str = str(micro_title.get("simpleText") or "").strip() if isinstance(micro_title, dict) else ""
    title = (
        str(video_details.get("title") or "").strip()
        or micro_title_str
        or _extract_meta_content(text, "property", "og:title")
        or _extract_meta_content(text, "name", "title")
    )

    # 2. 主播／頻道名稱
    m_link_name = re.search(
        r'<link[^>]+itemprop=["\']name["\'][^>]+content=["\']([^"\']+)["\']',
        text,
        re.IGNORECASE,
    )
    link_author = html_lib.unescape(m_link_name.group(1)).strip() if m_link_name else ""
    uploader = (
        str(video_details.get("author") or "").strip()
        or str(micro.get("ownerChannelName") or "").strip()
        or link_author
    )

    # 3. 預定開播時間（scheduled_start_ts）
    slate_start = None
    live_streamability = playability.get("liveStreamability")
    if isinstance(live_streamability, dict):
        ls_renderer = live_streamability.get("liveStreamabilityRenderer")
        if isinstance(ls_renderer, dict):
            offline_slate = ls_renderer.get("offlineSlate")
            if isinstance(offline_slate, dict):
                slate_renderer = offline_slate.get("liveStreamOfflineSlateRenderer")
                if isinstance(slate_renderer, dict):
                    slate_start = slate_renderer.get("scheduledStartTime")

    scheduled_start_ts = (
        _parse_iso_or_epoch_ts(slate_start)
        or _parse_iso_or_epoch_ts(live_bd.get("startTimestamp"))
        or _parse_iso_or_epoch_ts(_extract_meta_content(text, "itemprop", "startDate"))
    )

    # 4. 直播狀態判定
    play_status = str(playability.get("status") or "").strip().upper()
    play_reason = str(playability.get("reason") or "").strip()
    is_live_now = live_bd.get("isLiveNow") is True
    vd_is_live = video_details.get("isLive") is True
    vd_is_upcoming = video_details.get("isUpcoming") is True
    end_ts_raw = live_bd.get("endTimestamp")

    is_live = False
    live_status = ""
    if is_live_now or (vd_is_live and play_status == "OK" and not vd_is_upcoming):
        is_live = True
        live_status = "is_live"
    elif play_status == "LIVE_STREAM_OFFLINE" or vd_is_upcoming or (
        scheduled_start_ts > now_f and not end_ts_raw
    ):
        is_live = False
        live_status = "is_upcoming"
    elif end_ts_raw and not is_live_now:
        is_live = False
        live_status = "was_live"
    elif play_status in ("LOGIN_REQUIRED", "UNPLAYABLE", "ERROR"):
        return {
            "ok": False,
            "is_live": False,
            "live_status": "",
            "release_timestamp": scheduled_start_ts,
            "scheduled_start_ts": scheduled_start_ts,
            "title": title,
            "uploader": uploader,
            "local_only": False,
            "error": play_reason or play_status,
            "source": "youtube_html",
        }

    has_useful = bool(title or live_status or scheduled_start_ts > 0.0)
    return {
        "ok": has_useful,
        "is_live": is_live,
        "live_status": live_status,
        "release_timestamp": scheduled_start_ts,
        "scheduled_start_ts": scheduled_start_ts,
        "title": title,
        "uploader": uploader,
        "local_only": False,
        "error": "" if has_useful else (play_reason or "youtube_html_no_metadata"),
        "source": "youtube_html",
    }


def _probe_youtube_public_page(
    url: str,
    *,
    local_only: Optional[bool] = None,
    timeout: float = 8.0,
    max_bytes: int = _YOUTUBE_HTML_MAX_BYTES,
) -> Dict[str, Any]:
    """透過 local_bridge.open_public_url() 輕量直讀 YouTube 公開待機室／直播觀看頁 HTML。"""
    is_local = bool(local_only) if local_only is not None else (
        os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
    )
    if is_local:
        return {
            "ok": False,
            "is_live": False,
            "live_status": "",
            "release_timestamp": 0.0,
            "scheduled_start_ts": 0.0,
            "title": "",
            "uploader": "",
            "local_only": True,
            "error": "local_only",
            "source": "youtube_html",
        }
    from local_bridge import open_public_url

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _YOUTUBE_DESKTOP_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        },
        method="GET",
    )
    try:
        with open_public_url(req, timeout=max(3.0, min(float(timeout), 12.0))) as resp:
            raw_bytes = resp.read(max(65536, int(max_bytes)))
        html_text = raw_bytes.decode("utf-8", errors="replace")
    except Exception as exc:
        return {
            "ok": False,
            "is_live": False,
            "live_status": "",
            "release_timestamp": 0.0,
            "scheduled_start_ts": 0.0,
            "title": "",
            "uploader": "",
            "local_only": False,
            "error": str(exc)[:180],
            "source": "youtube_html",
        }
    return parse_youtube_watch_html_probe(html_text)


def _win_no_window_kwargs() -> Dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def probe_live_schedule_url(
    url: str,
    *,
    local_only: Optional[bool] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """
    輕量公開網址探測（使用獨立 yt-dlp --dump-single-json --skip-download）：
    - 嚴格驗證公開 http(s):// 防 SSRF。
    - 嚴格遵守「🔒 僅本機模式」，啟用時絕不發起任何對外請求。
    - 回傳 dict：ok, is_live, live_status, release_timestamp, title, uploader, local_only, error。
    """
    target = str(url or "").strip()
    is_local = bool(local_only) if local_only is not None else (
        os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
    )
    if is_local:
        return {
            "ok": False,
            "is_live": False,
            "live_status": "",
            "release_timestamp": 0.0,
            "title": "",
            "uploader": "",
            "local_only": True,
            "error": "local_only",
        }

    from local_bridge import _is_valid_bridge_url

    if not target or not _is_valid_bridge_url(target):
        return {
            "ok": False,
            "is_live": False,
            "live_status": "",
            "release_timestamp": 0.0,
            "scheduled_start_ts": 0.0,
            "title": "",
            "uploader": "",
            "local_only": False,
            "error": "invalid_public_url",
        }

    # 主路徑：YouTube 待機室／直播網址優先輕量直讀公開觀看頁 HTML，不受 yt-dlp 無串流格式報錯影響
    yt_html_err = ""
    if _is_youtube_watch_or_live_url(target):
        yt_res = _probe_youtube_public_page(target, local_only=False, timeout=min(float(timeout), 8.0))
        if yt_res.get("ok"):
            return yt_res
        yt_html_err = str(yt_res.get("error") or "").strip()

    from bot import _get_js_runtime_args, _get_yt_dlp_bin

    cmd = [
        _get_yt_dlp_bin(),
        *_get_js_runtime_args(),
        "--encoding", "utf-8",
        "--dump-single-json",
        "--skip-download",
        "--ignore-no-formats-error",
        "--no-playlist",
        "--no-warnings",
        "--socket-timeout", "12",
        "--", target,
    ]
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(5.0, float(timeout)),
            env=env,
            **_win_no_window_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "is_live": False,
            "live_status": "",
            "release_timestamp": 0.0,
            "scheduled_start_ts": 0.0,
            "title": "",
            "uploader": "",
            "local_only": False,
            "error": yt_html_err or "timeout",
        }
    except Exception as exc:
        return {
            "ok": False,
            "is_live": False,
            "live_status": "",
            "release_timestamp": 0.0,
            "scheduled_start_ts": 0.0,
            "title": "",
            "uploader": "",
            "local_only": False,
            "error": yt_html_err or str(exc)[:180],
        }

    # 即使 returncode != 0，先檢查 stdout 是否仍有可解析 JSON（例如 YouTube 待機室部分資訊）
    data: Any = None
    raw_stdout = (proc.stdout or "").strip()
    if raw_stdout:
        try:
            data = json.loads(raw_stdout)
        except Exception:
            data = None

    if not isinstance(data, dict):
        err_lines = [_strip_ansi(ln) for ln in (proc.stderr or "").splitlines() if _strip_ansi(ln)]
        err_msg = err_lines[-1][:180] if err_lines else (yt_html_err or f"exit={proc.returncode}")
        return {
            "ok": False,
            "is_live": False,
            "live_status": "",
            "release_timestamp": 0.0,
            "scheduled_start_ts": 0.0,
            "title": "",
            "uploader": "",
            "local_only": False,
            "error": err_msg,
        }

    live_status = str(data.get("live_status") or "").strip().lower()
    raw_is_live = data.get("is_live") is True
    is_live = (raw_is_live and live_status != "is_upcoming") or (live_status == "is_live")
    rel_ts = 0.0
    for key in ("release_timestamp", "timestamp"):
        val = data.get(key)
        if val is not None:
            parsed_ts = _parse_iso_or_epoch_ts(val)
            if parsed_ts > 0.0:
                rel_ts = parsed_ts
                break
    title = str(data.get("title") or "").strip()
    uploader = str(data.get("uploader") or data.get("channel") or "").strip()
    return {
        "ok": True,
        "is_live": is_live,
        "live_status": live_status,
        "release_timestamp": rel_ts,
        "scheduled_start_ts": rel_ts,
        "title": title,
        "uploader": uploader,
        "local_only": False,
        "error": "",
        "source": "yt_dlp",
    }


class WindowsSleepInhibitor:
    """Windows 防休眠控制器：僅阻擋系統休眠（ES_SYSTEM_REQUIRED），不阻擋螢幕關閉省電。"""

    def __init__(
        self,
        *,
        executor: Optional[Callable[[int], Any]] = None,
        platform_is_windows: Optional[bool] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._active = False
        self._executor = executor
        self._is_windows = (os.name == "nt") if platform_is_windows is None else bool(platform_is_windows)
        atexit.register(self.release)

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def _call_native(self, flags: int) -> bool:
        if self._executor is not None:
            try:
                self._executor(int(flags))
                return True
            except Exception:
                return False
        if not self._is_windows:
            return False
        if os.environ.get("VTPULSE_TEST_MODE", "").strip() == "1":
            return False
        try:
            import ctypes

            ctypes.windll.kernel32.SetThreadExecutionState(int(flags))
            return True
        except Exception:
            return False

    def acquire(self) -> bool:
        with self._lock:
            if self._active:
                return True
            ok = self._call_native(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            if ok or self._executor is None:
                self._active = True
            return self._active

    def release(self) -> bool:
        with self._lock:
            if not self._active:
                return False
            self._call_native(ES_CONTINUOUS)
            self._active = False
            return True

    def sync(self, should_inhibit: bool) -> bool:
        if should_inhibit:
            self.acquire()
        else:
            self.release()
        return self.active


class LiveScheduleManager:
    """預約直播側錄背景排程器（支援離線 mock、執行緒安全持久化與防休眠聯動）。"""

    def __init__(
        self,
        *,
        storage_path: Optional[Path] = None,
        prober: Optional[Callable[[str, Optional[bool]], Dict[str, Any]]] = None,
        on_trigger_record: Optional[Callable[[ScheduledLiveItem], Tuple[bool, str, str]]] = None,
        is_local_only: Optional[Callable[[], bool]] = None,
        get_max_concurrent: Optional[Callable[[], int]] = None,
        get_active_live_count: Optional[Callable[[], int]] = None,
        on_change: Optional[Callable[[], None]] = None,
        sleep_inhibitor: Optional[WindowsSleepInhibitor] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._explicit_storage_path = storage_path is not None
        self.storage_path = Path(storage_path) if storage_path is not None else DEFAULT_SCHEDULES_PATH
        self._prober = prober or (lambda u, lo: probe_live_schedule_url(u, local_only=lo))
        self._on_trigger_record = on_trigger_record
        self._is_local_only = is_local_only or (
            lambda: os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        self._get_max_concurrent = get_max_concurrent or (lambda: 3)
        self._get_active_live_count = get_active_live_count or (lambda: 0)
        self._on_change = on_change
        self.sleep_inhibitor = sleep_inhibitor or WindowsSleepInhibitor()
        self._clock = clock or time.time

        self._lock = threading.Lock()
        self._projects: List[EventProject] = []
        self._items: List[ScheduledLiveItem] = []
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _can_touch_disk(self) -> bool:
        if self._explicit_storage_path:
            return True
        return os.environ.get("VTPULSE_TEST_MODE", "").strip() != "1"

    def load(self) -> List[ScheduledLiveItem]:
        if not self._can_touch_disk():
            return []
        if not self.storage_path.is_file():
            return []
        try:
            raw = json.loads(self.storage_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        # 100% 向後相容第一階段舊檔（沒有 projects 鍵或最外層為 list）
        projects_raw = raw.get("projects") if isinstance(raw, dict) else []
        loaded_projects: List[EventProject] = []
        for p_entry in projects_raw or []:
            p_obj = EventProject.from_dict(p_entry)
            if p_obj is not None:
                loaded_projects.append(p_obj)
        items_raw = raw.get("items") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        loaded: List[ScheduledLiveItem] = []
        for entry in items_raw or []:
            obj = ScheduledLiveItem.from_dict(entry)
            if obj is not None:
                # 若上次程式異常關閉時停在 recording，重啟後復原為 pending 以便確認狀態
                if obj.status == STATUS_RECORDING:
                    obj.status = STATUS_PENDING
                loaded.append(obj)
        with self._lock:
            self._projects = loaded_projects
            self._items = loaded
        self.sync_sleep_inhibitor()
        return list(loaded)

    def save(self) -> bool:
        if not self._can_touch_disk():
            return False
        with self._lock:
            payload = {
                "version": 2,
                "updated_ts": float(self._clock()),
                "projects": [p.to_dict() for p in self._projects],
                "items": [it.to_dict() for it in self._items],
            }
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.storage_path.with_name(f"{self.storage_path.name}.{uuid.uuid4().hex[:6]}.tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(tmp_path), str(self.storage_path))
            return True
        except OSError:
            return False

    def _notify_change(self) -> None:
        self.sync_sleep_inhibitor()
        cb = self._on_change
        if callable(cb):
            try:
                cb()
            except Exception:
                pass

    def list_items(self) -> List[ScheduledLiveItem]:
        with self._lock:
            return [ScheduledLiveItem(**it.to_dict()) for it in self._items]

    def get_item(self, item_id: str) -> Optional[ScheduledLiveItem]:
        with self._lock:
            for it in self._items:
                if it.id == item_id:
                    return ScheduledLiveItem(**it.to_dict())
        return None

    def has_waiting_items(self) -> bool:
        with self._lock:
            disabled_proj_ids = {p.id for p in self._projects if not p.enabled}
            return any(
                it.status in ACTIVE_WAIT_STATUSES and it.project_id not in disabled_proj_ids
                for it in self._items
            )

    def list_projects(self, project_type: Optional[str] = None) -> List[EventProject]:
        with self._lock:
            out = [EventProject(**p.to_dict()) for p in self._projects]
        if project_type:
            out = [p for p in out if p.project_type == project_type]
        return out

    def get_project(self, project_id: str) -> Optional[EventProject]:
        pid = str(project_id or "").strip()
        with self._lock:
            for p in self._projects:
                if p.id == pid:
                    return EventProject(**p.to_dict())
        return None

    def create_project(
        self,
        name: str,
        *,
        project_type: str = PROJECT_TYPE_RELAY,
        default_quality: str = "best",
        live_from_start: bool = True,
        auto_group: bool = True,
        target_group: str = "",
        notes: str = "",
    ) -> EventProject:
        now_ts = float(self._clock())
        proj = EventProject(
            id=uuid.uuid4().hex[:12],
            name=name,
            project_type=project_type,
            enabled=True,
            default_quality=default_quality,
            live_from_start=live_from_start,
            auto_group=auto_group,
            target_group=str(target_group or "").strip() or str(name or "").strip(),
            created_ts=now_ts,
            notes=notes,
        )
        with self._lock:
            self._projects.append(proj)
        self.save()
        self._notify_change()
        return EventProject(**proj.to_dict())

    def rename_project(self, project_id: str, new_name: str) -> bool:
        pid = str(project_id or "").strip()
        clean = str(new_name or "").strip()
        if not pid or not clean:
            return False
        changed = False
        with self._lock:
            for p in self._projects:
                if p.id == pid:
                    old_name = p.name
                    p.name = clean
                    if not p.target_group or p.target_group == old_name:
                        p.target_group = clean
                    for it in self._items:
                        if it.project_id == pid and (not it.target_group or it.target_group == old_name):
                            it.target_group = p.target_group if p.auto_group else ""
                    changed = True
                    break
        if changed:
            self.save()
            self._notify_change()
        return changed

    def update_project(
        self,
        project_id: str,
        *,
        default_quality: Optional[str] = None,
        live_from_start: Optional[bool] = None,
        auto_group: Optional[bool] = None,
        target_group: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> bool:
        pid = str(project_id or "").strip()
        changed = False
        with self._lock:
            for p in self._projects:
                if p.id == pid:
                    if default_quality is not None:
                        p.default_quality = normalize_live_quality_preset(default_quality)
                    if live_from_start is not None:
                        p.live_from_start = bool(live_from_start)
                    if auto_group is not None:
                        p.auto_group = bool(auto_group)
                    if target_group is not None:
                        p.target_group = str(target_group).strip() or p.name
                    if notes is not None:
                        p.notes = str(notes).strip()
                    for it in self._items:
                        if it.project_id == pid and it.status in ACTIVE_WAIT_STATUSES:
                            it.target_group = (p.target_group or p.name) if p.auto_group else ""
                    changed = True
                    break
        if changed:
            self.save()
            self._notify_change()
        return changed

    def delete_project(self, project_id: str) -> bool:
        """刪除企劃及其排程項目（絕不刪除任何已錄好的實體影片）。"""
        pid = str(project_id or "").strip()
        if not pid:
            return False
        with self._lock:
            before_p = len(self._projects)
            self._projects = [p for p in self._projects if p.id != pid]
            self._items = [it for it in self._items if it.project_id != pid]
            changed = len(self._projects) != before_p
        if changed:
            self.save()
            self._notify_change()
        return changed

    def set_project_enabled(self, project_id: str, enabled: bool) -> bool:
        """一鍵暫停／恢復整串企劃底下未開錄棒次，不影響正在錄製中或已完成的棒次。"""
        pid = str(project_id or "").strip()
        want = bool(enabled)
        changed = False
        with self._lock:
            for p in self._projects:
                if p.id == pid:
                    p.enabled = want
                    for it in self._items:
                        if it.project_id != pid:
                            continue
                        if not want and it.status in ACTIVE_WAIT_STATUSES:
                            it.status = STATUS_PAUSED
                        elif want and it.status == STATUS_PAUSED:
                            it.status = STATUS_PENDING
                            it.last_error = ""
                    changed = True
                    break
        if changed:
            self.save()
            self._notify_change()
            if want:
                self._wake_evt.set()
        return changed

    def list_project_items(self, project_id: str) -> List[ScheduledLiveItem]:
        pid = str(project_id or "").strip()
        with self._lock:
            sub = [ScheduledLiveItem(**it.to_dict()) for it in self._items if it.project_id == pid]
        sub.sort(key=lambda x: (x.order_index if x.order_index > 0 else 10**9, x.created_ts, x.id))
        return sub

    def add_relay_legs(
        self,
        project_id: str,
        leg_rows: Sequence[Mapping[str, Any]],
        *,
        sort_by_schedule: bool = True,
    ) -> List[ScheduledLiveItem]:
        """批次將多個待機室棒次加入指定接力企劃，並自動編排連續 order_index。"""
        pid = str(project_id or "").strip()
        now_ts = float(self._clock())
        created: List[ScheduledLiveItem] = []
        with self._lock:
            proj = next((p for p in self._projects if p.id == pid), None)
            if proj is None:
                return []
            existing_sub = [it for it in self._items if it.project_id == pid]
            next_idx = max((it.order_index for it in existing_sub), default=0) + 1
            tgt_grp = (proj.target_group or proj.name) if proj.auto_group else ""
            for row in leg_rows or ():
                url = str(row.get("url") or "").strip()
                if not url:
                    continue
                item = ScheduledLiveItem(
                    id=uuid.uuid4().hex[:12],
                    url=url,
                    mode=str(row.get("mode") or MODE_WAITING_ROOM),
                    title=str(row.get("title") or ""),
                    streamer=str(row.get("streamer") or row.get("uploader") or ""),
                    scheduled_start_ts=float(row.get("scheduled_start_ts") or row.get("release_timestamp") or 0.0),
                    window_end_ts=float(row.get("window_end_ts") or 0.0),
                    grace_minutes=int(row.get("grace_minutes") if row.get("grace_minutes") is not None else 60),
                    quality=str(row.get("quality") or proj.default_quality),
                    live_from_start=bool(row.get("live_from_start", proj.live_from_start)),
                    target_group=tgt_grp,
                    status=STATUS_PENDING if proj.enabled else STATUS_PAUSED,
                    last_checked_ts=0.0,
                    last_error="",
                    created_ts=now_ts,
                    project_id=pid,
                    project_type=proj.project_type,
                    order_index=next_idx,
                    role=str(row.get("role") or ""),
                )
                next_idx += 1
                self._items.append(item)
                created.append(item)
            if sort_by_schedule and created:
                proj_items = [it for it in self._items if it.project_id == pid]
                sort_relay_items_by_schedule(proj_items)
        if created:
            self.save()
            self._notify_change()
            self._wake_evt.set()
        return [ScheduledLiveItem(**it.to_dict()) for it in created]

    def reorder_relay_legs(self, project_id: str, ordered_item_ids: Sequence[str]) -> bool:
        """依指定 ID 順序重編該接力企劃棒次編號（1..N）。"""
        pid = str(project_id or "").strip()
        rank = {str(iid): idx for idx, iid in enumerate(ordered_item_ids, start=1)}
        changed = False
        with self._lock:
            proj_items = [it for it in self._items if it.project_id == pid]
            if not proj_items:
                return False
            proj_items.sort(key=lambda it: (rank.get(it.id, 10**9), it.order_index, it.created_ts))
            for idx, it in enumerate(proj_items, start=1):
                if it.order_index != idx:
                    it.order_index = idx
                    changed = True
        if changed:
            self.save()
            self._notify_change()
        return changed

    def sort_project_relay_legs(self, project_id: str) -> bool:
        """依開播時間重新排序指定接力企劃的全部棒次並重編連續 order_index。"""
        pid = str(project_id or "").strip()
        with self._lock:
            proj_items = [it for it in self._items if it.project_id == pid]
            if not proj_items:
                return False
            sort_relay_items_by_schedule(proj_items)
        self.save()
        self._notify_change()
        return True

    def skip_relay_leg(self, item_id: str) -> bool:
        """手動略過該棒次（標記 skipped，停止輪詢並自動推進交接預監控至下一棒）。"""
        iid = str(item_id or "").strip()
        changed = False
        with self._lock:
            for it in self._items:
                if it.id == iid and it.status not in (STATUS_RECORDING, STATUS_COMPLETED):
                    it.status = STATUS_SKIPPED
                    it.last_error = ""
                    changed = True
                    break
        if changed:
            self.save()
            self._notify_change()
            self._wake_evt.set()
        return changed

    def get_handoff_watch_ids(self, now_ts: Optional[float] = None) -> Set[str]:
        now_f = float(self._clock() if now_ts is None else now_ts)
        with self._lock:
            return get_relay_handoff_watch_ids(self._projects, self._items, now_ts=now_f)

    def sync_sleep_inhibitor(self) -> bool:
        try:
            active_recs = int(self._get_active_live_count() or 0)
        except Exception:
            active_recs = 0
        need = self.has_waiting_items() or (active_recs > 0)
        return self.sleep_inhibitor.sync(need)

    def add_item(
        self,
        *,
        url: str,
        mode: str = MODE_WAITING_ROOM,
        title: str = "",
        streamer: str = "",
        scheduled_start_ts: float = 0.0,
        window_end_ts: float = 0.0,
        grace_minutes: int = 60,
        quality: str = "best",
        live_from_start: bool = True,
        target_group: str = "",
        project_id: str = "",
        project_type: str = "",
        order_index: int = 0,
        role: str = "",
    ) -> ScheduledLiveItem:
        now_ts = float(self._clock())
        item = ScheduledLiveItem(
            id=uuid.uuid4().hex[:12],
            url=url,
            mode=mode,
            title=title,
            streamer=streamer,
            scheduled_start_ts=scheduled_start_ts,
            window_end_ts=window_end_ts,
            grace_minutes=grace_minutes,
            quality=quality,
            live_from_start=live_from_start,
            target_group=target_group,
            status=STATUS_PENDING,
            last_checked_ts=0.0,
            last_error="",
            created_ts=now_ts,
            project_id=project_id,
            project_type=project_type,
            order_index=order_index,
            role=role,
        )
        with self._lock:
            self._items.append(item)
        self.save()
        self._notify_change()
        self._wake_evt.set()
        return ScheduledLiveItem(**item.to_dict())

    def add_collab_members(self, project_id, rows):
        with self._lock:
            project = next((p for p in self._projects if p.id == project_id and p.project_type == PROJECT_TYPE_COLLAB), None)
            if project is None:
                return []
            existing = [it for it in self._items if it.project_id == project_id]
            urls = {it.url for it in existing}
            created = []
            for row in rows:
                url = str(row.get("url") or "").strip()
                if not url or url in urls:
                    continue
                item = ScheduledLiveItem(
                    id=uuid.uuid4().hex[:12], url=url, title=row.get("title", ""),
                    streamer=row.get("streamer") or row.get("uploader") or "",
                    scheduled_start_ts=float(row.get("scheduled_start_ts") or 0),
                    actual_start_utc=float(row.get("actual_start_utc") or 0),
                    quality=project.default_quality, live_from_start=project.live_from_start,
                    project_id=project_id, project_type=PROJECT_TYPE_COLLAB,
                    order_index=len(existing) + len(created) + 1,
                    role="anchor" if not existing and not created else "companion",
                    status=STATUS_PAUSED)
                urls.add(url)
                self._items.append(item)
                created.append(item)
            if created and not project.anchor_item_id:
                project.anchor_item_id = created[0].id
        if created:
            self.save()
            self._notify_change()
        return [ScheduledLiveItem(**it.to_dict()) for it in created]

    def update_collab_item(self, item_id, **values):
        allowed = {"role", "capture_strategy", "quality", "manual_sync_sec", "offset_sec",
                   "offset_source", "actual_start_utc", "downloaded_clips", "status"}
        with self._lock:
            item = next((it for it in self._items if it.id == item_id), None)
            if item is None:
                return False
            for key, value in values.items():
                if key in allowed:
                    setattr(item, key, value)
        self.save()
        self._notify_change()
        return True

    def update_collab_project(self, project_id, **values):
        allowed = {"anchor_item_id", "highlight_padding_sec", "highlight_ranges", "collab_folder_name"}
        with self._lock:
            project = next((p for p in self._projects if p.id == project_id), None)
            if project is None:
                return False
            for key, value in values.items():
                if key in allowed:
                    setattr(project, key, value)
            project.__post_init__()
        self.save()
        self._notify_change()
        return True

    def remove_items(self, item_ids: Sequence[str]) -> int:
        id_set = {str(x) for x in item_ids}
        if not id_set:
            return 0
        with self._lock:
            before = len(self._items)
            self._items = [it for it in self._items if it.id not in id_set]
            removed = before - len(self._items)
        if removed:
            self.save()
            self._notify_change()
        return removed

    def toggle_pause(self, item_id: str) -> Optional[str]:
        new_status: Optional[str] = None
        with self._lock:
            for it in self._items:
                if it.id == item_id:
                    if it.status in ACTIVE_WAIT_STATUSES:
                        it.status = STATUS_PAUSED
                        new_status = STATUS_PAUSED
                    elif it.status == STATUS_PAUSED:
                        it.status = STATUS_PENDING
                        it.last_error = ""
                        new_status = STATUS_PENDING
                    break
        if new_status is not None:
            self.save()
            self._notify_change()
            if new_status == STATUS_PENDING:
                self._wake_evt.set()
        return new_status

    def clear_finished(self) -> int:
        with self._lock:
            before = len(self._items)
            self._items = [it for it in self._items if it.status not in FINISHED_STATUSES]
            removed = before - len(self._items)
        if removed:
            self.save()
            self._notify_change()
        return removed

    def mark_recording_completed(
        self,
        stream_key: str,
        *,
        item_id: str = "",
        success: bool = True,
        error: str = "",
    ) -> bool:
        changed = False
        skey = str(stream_key or "").strip()
        with self._lock:
            for it in self._items:
                matched = (item_id and it.id == item_id) or (
                    skey and it.triggered_stream_key == skey and it.status == STATUS_RECORDING
                )
                if matched:
                    it.status = STATUS_COMPLETED if success else STATUS_ERROR
                    it.last_error = "" if success else str(error or "")[:180]
                    changed = True
        if changed:
            self.save()
            self._notify_change()
        else:
            self.sync_sleep_inhibitor()
        return changed

    def tick_once(
        self,
        now_ts: Optional[float] = None,
        *,
        force_ids: Optional[Sequence[str]] = None,
    ) -> int:
        """執行單輪排程檢查；回傳本輪實際探測的項目數。"""
        now_f = float(self._clock() if now_ts is None else now_ts)
        force_set = {str(x) for x in (force_ids or ())}
        local_only = bool(self._is_local_only())
        changed = False
        probed_count = 0

        # 1. 先標記所有已逾期的項目，並計算接力企劃滑動交接預監控集合
        with self._lock:
            disabled_proj_ids = {p.id for p in self._projects if not p.enabled}
            handoff_ids = get_relay_handoff_watch_ids(self._projects, self._items, now_ts=now_f)
            snapshot: List[ScheduledLiveItem] = []
            for it in self._items:
                if it.status not in ACTIVE_WAIT_STATUSES:
                    continue
                if it.project_id and it.project_id in disabled_proj_ids:
                    continue
                if is_schedule_expired(it, now_f):
                    it.status = STATUS_EXPIRED
                    it.last_error = "expired"
                    changed = True
                    continue
                interval = compute_next_poll_interval(
                    it,
                    now_f,
                    force_handoff_watch=(it.id in handoff_ids),
                )
                if interval is None:
                    continue
                due = (
                    it.id in force_set
                    or it.last_checked_ts <= 0.0
                    or (now_f - it.last_checked_ts) >= interval
                )
                if due:
                    snapshot.append(ScheduledLiveItem(**it.to_dict()))

        if local_only:
            if changed:
                self.save()
                self._notify_change()
            else:
                self.sync_sleep_inhibitor()
            return 0

        # 2. 逐筆探測到期項目（不持鎖執行 I/O）
        for snap in snapshot:
            if self._stop_evt.is_set():
                break
            probed_count += 1
            res = self._prober(snap.url, False)
            is_live = bool(res.get("is_live")) if isinstance(res, Mapping) else False
            rel_ts = float(res.get("release_timestamp") or 0.0) if isinstance(res, Mapping) else 0.0
            got_title = str(res.get("title") or "").strip() if isinstance(res, Mapping) else ""
            got_uploader = str(res.get("uploader") or "").strip() if isinstance(res, Mapping) else ""
            got_err = str(res.get("error") or "").strip() if isinstance(res, Mapping) else "probe_failed"

            trigger_item: Optional[ScheduledLiveItem] = None
            with self._lock:
                target = next((x for x in self._items if x.id == snap.id), None)
                if target is None or target.status not in ACTIVE_WAIT_STATUSES:
                    continue
                target.last_checked_ts = now_f
                if got_title and not target.title:
                    target.title = got_title
                if got_uploader and not target.streamer:
                    target.streamer = got_uploader
                if rel_ts > 0.0 and target.mode == MODE_WAITING_ROOM and target.scheduled_start_ts <= 0.0:
                    target.scheduled_start_ts = rel_ts
                changed = True

                if is_live:
                    max_cap = clamp_max_concurrent_live_records(self._get_max_concurrent())
                    active_cnt = int(self._get_active_live_count() or 0)
                    if active_cnt < max_cap:
                        trigger_item = ScheduledLiveItem(**target.to_dict())
                        if target.project_id and not trigger_item.target_group:
                            proj_obj = next((p for p in self._projects if p.id == target.project_id), None)
                            if proj_obj is not None and proj_obj.auto_group:
                                trigger_item.target_group = proj_obj.target_group or proj_obj.name
                    else:
                        target.status = STATUS_MONITORING
                        target.last_error = f"pool_full:{active_cnt}/{max_cap}"
                else:
                    target.status = STATUS_MONITORING
                    target.last_error = "" if (isinstance(res, Mapping) and res.get("ok")) else got_err[:180]

            if trigger_item is not None and callable(self._on_trigger_record):
                try:
                    ok, msg, skey = self._on_trigger_record(trigger_item)
                except Exception as exc:
                    ok, msg, skey = False, str(exc)[:180], ""
                with self._lock:
                    target = next((x for x in self._items if x.id == trigger_item.id), None)
                    if target is not None:
                        if ok:
                            target.status = STATUS_RECORDING
                            target.triggered_stream_key = str(skey or "").strip()
                            target.last_error = ""
                        else:
                            target.status = STATUS_MONITORING
                            target.last_error = str(msg or "trigger_failed")[:180]
                        changed = True

        if changed:
            self.save()
            self._notify_change()
        else:
            self.sync_sleep_inhibitor()
        return probed_count

    def _run_loop(self) -> None:
        while not self._stop_evt.is_set():
            try:
                self.tick_once()
            except Exception:
                pass
            self._wake_evt.wait(timeout=5.0)
            self._wake_evt.clear()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._wake_evt.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="vtp-live-scheduler",
            daemon=True,
        )
        self._thread.start()
        self.sync_sleep_inhibitor()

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
        self.sleep_inhibitor.release()


def _clean_strict_text(value: Any, max_len: int) -> str:
    """移除所有控制字元（含換行、Tab、DEL）後去頭尾空白並截斷長度。"""
    if value is None:
        return ""
    s = "".join(ch for ch in str(value) if ord(ch) >= 32 and ord(ch) != 127)
    return s.strip()[:max_len]


def _normalize_channel_url_key(url: str) -> str:
    """將頻道網址正規化為去重比對鍵（小寫 host、移除尾斜線與常見 /streams /live 尾段）。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw.casefold()
    host = (parsed.hostname or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    path = (parsed.path or "").rstrip("/")
    low_path = path.lower()
    if host in ("youtube.com", "m.youtube.com"):
        for suffix in ("/streams", "/live", "/featured", "/videos"):
            if low_path.endswith(suffix) and len(path) > len(suffix):
                path = path[: -len(suffix)]
                break
        host = "youtube.com"
    return f"{host}{path}".casefold()


def _is_channel_page_url(url: str) -> bool:
    """判斷網址是否屬於頻道首頁／直播分頁（而非單一場次 watch?v= 影片頁）。"""
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    path = (parsed.path or "").strip("/")
    parts = [p for p in path.split("/") if p]
    if host == "youtu.be":
        return False
    if host == "youtube.com" or host.endswith(".youtube.com"):
        if not parts:
            return False
        first = parts[0].lower()
        if first in ("watch", "shorts", "embed", "playlist"):
            return False
        if first == "live" and len(parts) >= 2:
            return False
        if first.startswith("@") or first in ("channel", "c", "user"):
            return True
        return False
    if host == "twitch.tv" or host.endswith(".twitch.tv"):
        if len(parts) == 1 and parts[0].lower() not in ("videos", "directory", "downloads", "jobs"):
            return True
        return False
    if host == "live.bilibili.com":
        return len(parts) == 1 and parts[0].isdigit()
    return False


def _to_youtube_streams_url(url: str) -> Optional[str]:
    """將 YouTube 頻道網址正規化為 /streams 公開頁網址；非 YouTube 頻道回傳 None。"""
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if not (host == "youtube.com" or host.endswith(".youtube.com")):
        return None
    path = (parsed.path or "").strip("/")
    parts = [p for p in path.split("/") if p]
    if not parts:
        return None
    first = parts[0]
    first_low = first.lower()
    if first_low in ("watch", "shorts", "embed", "playlist"):
        return None
    if first_low == "live" and len(parts) >= 2:
        return None
    if first.startswith("@"):
        base_path = f"/{first}"
    elif first_low in ("channel", "c", "user") and len(parts) >= 2:
        base_path = f"/{first}/{parts[1]}"
    else:
        return None
    return f"https://www.youtube.com{base_path}/streams"


def parse_schedule_time_input(raw: Any) -> float:
    """解析預約時間字串或時間戳（支援 ISO-8601、YYYY-MM-DD HH:MM[:SS] 本機時間、Unix 秒數）。

    空白或 None 回傳 0.0；非空但格式無效時拋出 ValueError。
    """
    if raw is None:
        return 0.0
    if isinstance(raw, bool):
        raise ValueError(tr_log("時間格式無效。"))
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0.0 or val != val or val == float("inf"):
            raise ValueError(tr_log("時間戳記必須為大於 0 的有效數值。"))
        return val
    s = str(raw).strip()
    if not s:
        return 0.0
    try:
        num = float(s)
        if num <= 0.0 or num != num or num == float("inf"):
            raise ValueError(tr_log("時間戳記必須為大於 0 的有效數值。"))
        return num
    except ValueError:
        pass
    norm = s.replace("/", "-")
    if norm.endswith(("Z", "z")):
        norm = norm[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        dt = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
            try:
                dt = datetime.strptime(norm, fmt)
                break
            except ValueError:
                continue
        if dt is None:
            raise ValueError(
                tr_log("時間格式無效，請使用 ISO-8601（如 2026-12-26T20:00:00+08:00）或 YYYY-MM-DD HH:MM。")
            )
    ts = dt.timestamp()
    if ts <= 0.0:
        raise ValueError(tr_log("時間必須晚於 1970-01-01。"))
    return float(ts)


def _format_local_iso(ts: float) -> str:
    if not ts or ts <= 0.0:
        return ""
    try:
        return datetime.fromtimestamp(float(ts)).astimezone().isoformat(timespec="seconds")
    except Exception:
        return ""


def load_channel_aliases(storage_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """唯讀載入本機主播綽號與頻道網址設定（cache/channel_aliases.json）。"""
    if storage_path is None and os.environ.get("VTPULSE_TEST_MODE", "").strip() == "1":
        return []
    path = Path(storage_path) if storage_path is not None else DEFAULT_CHANNEL_ALIASES_PATH
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    entries_raw = raw.get("channels") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    if not isinstance(entries_raw, list):
        return []

    from local_bridge import _is_valid_bridge_url

    result: List[Dict[str, Any]] = []
    seen_keys: Set[str] = set()
    for row in entries_raw:
        if not isinstance(row, Mapping):
            continue
        name = _clean_strict_text(row.get("name"), MAX_CHANNEL_NAME_LEN)
        url = _clean_strict_text(row.get("channel_url"), MAX_CHANNEL_URL_LEN)
        if not name or not url or not _is_valid_bridge_url(url):
            continue
        aliases_out: List[str] = []
        raw_aliases = row.get("aliases")
        if isinstance(raw_aliases, list):
            seen_a: Set[str] = {name.casefold()}
            for a in raw_aliases:
                ca = _clean_strict_text(a, MAX_CHANNEL_NAME_LEN)
                if ca and ca.casefold() not in seen_a:
                    seen_a.add(ca.casefold())
                    aliases_out.append(ca)
                    if len(aliases_out) >= MAX_CHANNEL_ALIASES_PER_ENTRY:
                        break
        dedup_key = _normalize_channel_url_key(url) or name.casefold()
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        result.append(
            {
                "name": name,
                "channel_url": url,
                "aliases": aliases_out,
            }
        )
        if len(result) >= MAX_LIST_CHANNELS:
            break
    return result


def save_channel_alias(
    name: str,
    channel_url: str,
    aliases: Optional[Sequence[str]] = None,
    *,
    storage_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """驗證並原子寫入主播綽號與公開頻道網址至 cache/channel_aliases.json。"""
    clean_name = _clean_strict_text(name, MAX_CHANNEL_NAME_LEN)
    if not clean_name:
        raise ValueError(tr_log("name（主播名稱）不可為空。"))
    raw_url = str(channel_url or "").strip()
    if not raw_url:
        raise ValueError(tr_log("channel_url（頻道網址）不可為空。"))
    if len(raw_url) > MAX_CHANNEL_URL_LEN:
        raise ValueError(tr_log(f"channel_url 長度超過上限（{MAX_CHANNEL_URL_LEN} 字元）。"))

    from local_bridge import _is_valid_bridge_url_resolved

    if not _is_valid_bridge_url_resolved(raw_url):
        raise ValueError(tr_log("channel_url 必須為有效的公開 http:// 或 https:// 網址（已拒絕本機／內網或無效位址）。"))
    clean_url = _clean_strict_text(raw_url, MAX_CHANNEL_URL_LEN)

    clean_aliases: List[str] = []
    if aliases is not None:
        if isinstance(aliases, (str, bytes)) or not isinstance(aliases, Sequence):
            raise ValueError(tr_log("aliases 必須為字串陣列。"))
        if len(aliases) > MAX_CHANNEL_ALIASES_PER_ENTRY:
            raise ValueError(tr_log(f"aliases 最多僅允許 {MAX_CHANNEL_ALIASES_PER_ENTRY} 個項目。"))
        seen_a: Set[str] = {clean_name.casefold()}
        for item in aliases:
            if not isinstance(item, str):
                raise ValueError(tr_log("aliases 內的每一項都必須為字串。"))
            ca = _clean_strict_text(item, MAX_CHANNEL_NAME_LEN)
            if ca and ca.casefold() not in seen_a:
                seen_a.add(ca.casefold())
                clean_aliases.append(ca)

    path = Path(storage_path) if storage_path is not None else DEFAULT_CHANNEL_ALIASES_PATH
    can_write = (storage_path is not None) or (os.environ.get("VTPULSE_TEST_MODE", "").strip() != "1")

    url_key = _normalize_channel_url_key(clean_url)
    name_key = clean_name.casefold()
    updated = False

    with _CHANNEL_ALIASES_LOCK:
        existing = load_channel_aliases(storage_path=path) if can_write else []
        new_list: List[Dict[str, Any]] = []
        for entry in existing:
            e_url_key = _normalize_channel_url_key(str(entry.get("channel_url") or ""))
            e_name_key = str(entry.get("name") or "").casefold()
            if (url_key and e_url_key == url_key) or (e_name_key == name_key):
                if not updated:
                    merged_aliases = list(clean_aliases)
                    if aliases is None:
                        merged_aliases = list(entry.get("aliases") or [])[:MAX_CHANNEL_ALIASES_PER_ENTRY]
                    new_list.append(
                        {
                            "name": clean_name,
                            "channel_url": clean_url,
                            "aliases": merged_aliases,
                        }
                    )
                    clean_aliases = merged_aliases
                    updated = True
                continue
            new_list.append(entry)
        if not updated:
            new_list.append(
                {
                    "name": clean_name,
                    "channel_url": clean_url,
                    "aliases": clean_aliases,
                }
            )
        if can_write:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "updated_ts": float(time.time()),
                "channels": new_list[:MAX_LIST_CHANNELS],
            }
            tmp_path = path.with_name(f"{path.name}.{uuid.uuid4().hex[:6]}.tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(str(tmp_path), str(path))

    return {
        "name": clean_name,
        "channel_url": clean_url,
        "aliases": clean_aliases,
        "updated": updated,
    }


def _scan_vod_library_channels(downloads_dir: Optional[Path], max_entries: int = 300) -> List[Dict[str, str]]:
    """唯讀掃描本機直播庫 .info.json 中的主播名稱與頻道網址（絕不回傳任何本機檔案路徑）。"""
    if downloads_dir is None:
        return []
    root = Path(downloads_dir)
    if not root.is_dir():
        return []

    from local_bridge import _is_valid_bridge_url

    found: List[Dict[str, str]] = []
    scanned = 0
    try:
        subdirs = sorted(
            (p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )
    except OSError:
        return []

    for sub in subdirs:
        if scanned >= max_entries:
            break
        try:
            info_path = next(sub.glob("*.info.json"), None)
        except OSError:
            continue
        if info_path is None or not info_path.is_file():
            continue
        scanned += 1
        try:
            data = json.loads(info_path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        name = _clean_strict_text(data.get("uploader") or data.get("channel") or "", MAX_CHANNEL_NAME_LEN)
        raw_url = str(data.get("channel_url") or data.get("uploader_url") or "").strip()
        url = _clean_strict_text(raw_url, MAX_CHANNEL_URL_LEN) if (raw_url and _is_valid_bridge_url(raw_url)) else ""
        if name or url:
            found.append({"name": name, "channel_url": url})
    return found


def collect_known_channels(
    *,
    aliases_path: Optional[Path] = None,
    schedule_items: Optional[Sequence[ScheduledLiveItem]] = None,
    vod_downloads_dir: Optional[Path] = None,
    query: str = "",
    limit: int = MAX_LIST_CHANNELS,
) -> List[Dict[str, Any]]:
    """彙整別名簿、預約排程與本機直播庫中的常剪主播清單（去重、清洗、上限 200 筆，不洩漏本機路徑）。"""
    from local_bridge import _is_valid_bridge_url

    merged: List[Dict[str, Any]] = []
    by_url_key: Dict[str, Dict[str, Any]] = {}
    by_name_key: Dict[str, Dict[str, Any]] = {}

    def _upsert(name: str, channel_url: str, aliases: Sequence[str], source: str) -> None:
        c_name = _clean_strict_text(name, MAX_CHANNEL_NAME_LEN)
        c_url = _clean_strict_text(channel_url, MAX_CHANNEL_URL_LEN)
        if c_url and not _is_valid_bridge_url(c_url):
            c_url = ""
        if not c_name and not c_url:
            return
        u_key = _normalize_channel_url_key(c_url) if c_url else ""
        n_key = c_name.casefold() if c_name else ""

        target_rec: Optional[Dict[str, Any]] = None
        if u_key and u_key in by_url_key:
            target_rec = by_url_key[u_key]
        elif n_key and n_key in by_name_key:
            target_rec = by_name_key[n_key]

        if target_rec is None:
            rec: Dict[str, Any] = {
                "name": c_name or c_url[:MAX_CHANNEL_NAME_LEN],
                "channel_url": c_url,
                "aliases": [],
                "sources": [source],
            }
            merged.append(rec)
            if u_key:
                by_url_key[u_key] = rec
            if n_key:
                by_name_key[n_key] = rec
            target_rec = rec
        else:
            if not target_rec["channel_url"] and c_url:
                target_rec["channel_url"] = c_url
                if u_key:
                    by_url_key[u_key] = target_rec
            if (not target_rec["name"] or target_rec["name"].startswith("http")) and c_name:
                target_rec["name"] = c_name
                if n_key:
                    by_name_key[n_key] = target_rec
            if source not in target_rec["sources"]:
                target_rec["sources"].append(source)

        existing_a = {target_rec["name"].casefold()} | {a.casefold() for a in target_rec["aliases"]}
        for a in aliases:
            ca = _clean_strict_text(a, MAX_CHANNEL_NAME_LEN)
            if ca and ca.casefold() not in existing_a and len(target_rec["aliases"]) < MAX_CHANNEL_ALIASES_PER_ENTRY:
                existing_a.add(ca.casefold())
                target_rec["aliases"].append(ca)

    # 1. 別名簿優先
    for entry in load_channel_aliases(storage_path=aliases_path):
        _upsert(
            str(entry.get("name") or ""),
            str(entry.get("channel_url") or ""),
            list(entry.get("aliases") or []),
            "aliases",
        )

    # 2. 預約排程項目
    for it in schedule_items or ():
        s_name = _clean_strict_text(getattr(it, "streamer", ""), MAX_CHANNEL_NAME_LEN)
        s_url = str(getattr(it, "url", "") or "").strip()
        s_mode = str(getattr(it, "mode", "") or "")
        ch_url = s_url if (s_mode == MODE_CHANNEL_WINDOW or _is_channel_page_url(s_url)) else ""
        if s_name or ch_url:
            _upsert(s_name, ch_url, (), "schedule")

    # 3. 本機直播庫（僅在明確指定目錄或非測試模式下掃描）
    eff_vod_dir = vod_downloads_dir
    if eff_vod_dir is None and os.environ.get("VTPULSE_TEST_MODE", "").strip() != "1":
        eff_vod_dir = Path(__file__).resolve().parent / "downloads"
    for row in _scan_vod_library_channels(eff_vod_dir):
        _upsert(row.get("name", ""), row.get("channel_url", ""), (), "library")

    q = _clean_strict_text(query, MAX_CHANNEL_NAME_LEN).casefold()
    if q:
        filtered: List[Dict[str, Any]] = []
        for rec in merged:
            hay_parts = [rec["name"], rec["channel_url"], *rec["aliases"]]
            if any(q in str(p).casefold() for p in hay_parts if p):
                filtered.append(rec)
        merged = filtered

    eff_limit = max(1, min(int(limit or MAX_LIST_CHANNELS), MAX_LIST_CHANNELS))
    return merged[:eff_limit]


def resolve_channel_target(
    target: str,
    *,
    channels: Optional[Sequence[Mapping[str, Any]]] = None,
    aliases_path: Optional[Path] = None,
    schedule_items: Optional[Sequence[ScheduledLiveItem]] = None,
    vod_downloads_dir: Optional[Path] = None,
) -> Tuple[str, str, str]:
    """將頻道網址或主播名稱／綽號解析為 (公開頻道網址, 對應主播名稱, 來源類型 'url'|'alias')。"""
    raw = str(target or "").strip()
    if not raw:
        raise ValueError(tr_log("target 不可為空，請提供頻道網址或主播名稱。"))

    from local_bridge import _is_valid_bridge_url_resolved

    looks_like_url = "://" in raw or raw.lower().startswith(("http:", "https:", "file:", "ftp:"))
    if looks_like_url:
        if len(raw) > 2048 or not _is_valid_bridge_url_resolved(raw):
            raise ValueError(tr_log("目標網址無效或指向非公開位址（僅允許公開 http:// 或 https:// 網址）。"))
        clean_url = _clean_strict_text(raw, MAX_CHANNEL_URL_LEN)
        known = list(channels) if channels is not None else collect_known_channels(
            aliases_path=aliases_path,
            schedule_items=schedule_items,
            vod_downloads_dir=vod_downloads_dir,
        )
        u_key = _normalize_channel_url_key(clean_url)
        matched_name = ""
        for ch in known:
            if u_key and _normalize_channel_url_key(str(ch.get("channel_url") or "")) == u_key:
                matched_name = _clean_strict_text(ch.get("name"), MAX_CHANNEL_NAME_LEN)
                break
        return clean_url, matched_name, "url"

    q = _clean_strict_text(raw, MAX_CHANNEL_NAME_LEN)
    if not q:
        raise ValueError(tr_log("target 不可為空或僅包含控制字元。"))
    q_low = q.casefold()

    known = list(channels) if channels is not None else collect_known_channels(
        aliases_path=aliases_path,
        schedule_items=schedule_items,
        vod_downloads_dir=vod_downloads_dir,
    )

    # 1. 精確比對名稱或綽號
    for ch in known:
        c_url = str(ch.get("channel_url") or "").strip()
        if not c_url:
            continue
        c_name = str(ch.get("name") or "").strip()
        c_aliases = [str(a).strip() for a in (ch.get("aliases") or ()) if str(a).strip()]
        if q_low == c_name.casefold() or any(q_low == a.casefold() for a in c_aliases):
            if not _is_valid_bridge_url_resolved(c_url):
                raise ValueError(tr_log(f"主播「{c_name}」已存頻道網址未通過公開安全檢查。"))
            return _clean_strict_text(c_url, MAX_CHANNEL_URL_LEN), _clean_strict_text(c_name, MAX_CHANNEL_NAME_LEN), "alias"

    # 2. 子字串模糊比對名稱或綽號
    for ch in known:
        c_url = str(ch.get("channel_url") or "").strip()
        if not c_url:
            continue
        c_name = str(ch.get("name") or "").strip()
        c_aliases = [str(a).strip() for a in (ch.get("aliases") or ()) if str(a).strip()]
        if q_low in c_name.casefold() or any(q_low in a.casefold() for a in c_aliases):
            if not _is_valid_bridge_url_resolved(c_url):
                raise ValueError(tr_log(f"主播「{c_name}」已存頻道網址未通過公開安全檢查。"))
            return _clean_strict_text(c_url, MAX_CHANNEL_URL_LEN), _clean_strict_text(c_name, MAX_CHANNEL_NAME_LEN), "alias"

    raise ValueError(tr_log(f"找不到符合「{q}」且具備頻道網址的主播，請先使用 vtpulse_save_channel 儲存頻道網址，或直接提供公開網址。"))


def _extract_yt_initial_data(html_text: str) -> Optional[Dict[str, Any]]:
    """自 YouTube 頻道頁 HTML 解析 ytInitialData JSON 物件。"""
    if not html_text:
        return None
    decoder = json.JSONDecoder()
    for match in _YT_INITIAL_DATA_RE.finditer(html_text):
        brace_idx = match.end() - 1
        try:
            obj, _end = decoder.raw_decode(html_text, brace_idx)
        except (ValueError, TypeError):
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _extract_yt_text(node: Any) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if isinstance(node.get("simpleText"), str):
            return node["simpleText"]
        runs = node.get("runs")
        if isinstance(runs, list):
            return "".join(str(r.get("text") or "") for r in runs if isinstance(r, dict))
    return ""


def _iter_yt_video_renderers(obj: Any, out: List[Dict[str, Any]], depth: int = 0) -> None:
    if depth > 40 or len(out) >= 120:
        return
    if isinstance(obj, dict):
        vr = obj.get("videoRenderer")
        if isinstance(vr, dict):
            out.append(vr)
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _iter_yt_video_renderers(v, out, depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                _iter_yt_video_renderers(item, out, depth + 1)


def parse_youtube_channel_streams_html(
    html_text: str,
    *,
    now_ts: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """純函式解析 YouTube 頻道 /streams 頁 HTML，擷取直播中與即將開播待機室清單（已嚴格清洗，上限 20 筆）。"""
    _now_f = time.time() if now_ts is None else float(now_ts)
    data = _extract_yt_initial_data(str(html_text or ""))
    if not isinstance(data, dict):
        return []
    renderers: List[Dict[str, Any]] = []
    _iter_yt_video_renderers(data, renderers)

    items: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()
    for vr in renderers:
        vid = _clean_strict_text(vr.get("videoId"), 32)
        if not vid or vid in seen_ids:
            continue
        if not re.match(r"^[A-Za-z0-9_-]{6,20}$", vid):
            continue
        title = _clean_strict_text(_extract_yt_text(vr.get("title")), MAX_PROBE_TITLE_LEN)
        upcoming = vr.get("upcomingEventData") if isinstance(vr.get("upcomingEventData"), dict) else {}
        sched_ts = _parse_iso_or_epoch_ts(upcoming.get("startTime"))

        is_live = False
        is_upcoming = bool(upcoming) or sched_ts > 0.0

        badges = vr.get("badges")
        if isinstance(badges, list):
            for b in badges:
                if not isinstance(b, dict):
                    continue
                mbr = b.get("metadataBadgeRenderer")
                if isinstance(mbr, dict):
                    style = str(mbr.get("style") or "").upper()
                    label = str(mbr.get("label") or "").upper()
                    if "LIVE_NOW" in style or style == "BADGE_STYLE_TYPE_LIVE_NOW" or label == "LIVE":
                        is_live = True

        overlays = vr.get("thumbnailOverlays")
        if isinstance(overlays, list):
            for ov in overlays:
                if not isinstance(ov, dict):
                    continue
                tsr = ov.get("thumbnailOverlayTimeStatusRenderer")
                if isinstance(tsr, dict):
                    style = str(tsr.get("style") or "").upper()
                    if style == "LIVE":
                        is_live = True
                    elif style == "UPCOMING":
                        is_upcoming = True

        if is_live:
            status = "is_live"
        elif is_upcoming:
            status = "is_upcoming"
        else:
            continue

        seen_ids.add(vid)
        items.append(
            {
                "title": title,
                "status": status,
                "scheduled_start_ts": float(sched_ts),
                "scheduled_start_time": _format_local_iso(sched_ts) if sched_ts > 0.0 else "",
                "url": f"https://www.youtube.com/watch?v={vid}",
            }
        )

    # 直播中優先，待機室依預定開播時間由近到遠排序
    items.sort(
        key=lambda x: (
            0 if x["status"] == "is_live" else 1,
            x["scheduled_start_ts"] if x["scheduled_start_ts"] > 0.0 else 1e18,
        )
    )
    return items[:MAX_PROBE_CHANNEL_ITEMS]


MAX_PROBE_QUERY_LEN = 100
PROBE_VOD_LIMIT_DEFAULT = 5
PROBE_VOD_LIMIT_MAX = 50
PROBE_SEARCH_LIMIT_DEFAULT = 10
PROBE_SEARCH_LIMIT_MAX = 30
PROBE_VOD_FIRST_PAGE_CAP = 30
_YT_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
_MEMBERS_ONLY_HINTS = ("members only", "members-only", "member only", "會員專屬", "會員專享", "會員限定", "メンバー限定", "멤버십", "membership")


def clamp_probe_query(query: Any) -> str:
    """清洗頻道內搜尋關鍵字：移除控制字元並截斷至 100 字。"""
    return _clean_strict_text(query, MAX_PROBE_QUERY_LEN)


def clamp_probe_vod_limit(limit: Any, *, has_query: bool = False) -> int:
    """夾限 vod_limit：無 query 預設 5、範圍 1..50；有 query 預設 10、範圍 1..30。"""
    default = PROBE_SEARCH_LIMIT_DEFAULT if has_query else PROBE_VOD_LIMIT_DEFAULT
    upper = PROBE_SEARCH_LIMIT_MAX if has_query else PROBE_VOD_LIMIT_MAX
    if limit is None or isinstance(limit, bool):
        return default
    try:
        n = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(upper, n))


def _to_youtube_channel_base_url(url: str) -> Optional[str]:
    """僅接受合法 YouTube 頻道路徑（@handle／channel／c／user），回傳頻道基底網址；其餘回傳 None。"""
    streams_url = _to_youtube_streams_url(url)
    if not streams_url or not streams_url.endswith("/streams"):
        return None
    return streams_url[: -len("/streams")]


def _format_duration_seconds(value: Any) -> str:
    try:
        sec = int(float(value))
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _classify_yt_renderer(vr: Dict[str, Any]) -> Tuple[str, bool]:
    """回傳 (status, members_only)；status 為 live／upcoming／vod／""（無法判定）。"""
    upcoming = vr.get("upcomingEventData") if isinstance(vr.get("upcomingEventData"), dict) else {}
    is_live = False
    is_upcoming = bool(upcoming)
    members_only = False
    for b in vr.get("badges") or ():
        mbr = b.get("metadataBadgeRenderer") if isinstance(b, dict) else None
        if not isinstance(mbr, dict):
            continue
        style = str(mbr.get("style") or "").upper()
        label = str(mbr.get("label") or "")
        if "LIVE_NOW" in style or label.upper() == "LIVE":
            is_live = True
        if "MEMBERS_ONLY" in style or any(h in label.casefold() for h in _MEMBERS_ONLY_HINTS):
            members_only = True
    for ov in vr.get("thumbnailOverlays") or ():
        tsr = ov.get("thumbnailOverlayTimeStatusRenderer") if isinstance(ov, dict) else None
        if isinstance(tsr, dict):
            style = str(tsr.get("style") or "").upper()
            if style == "LIVE":
                is_live = True
            elif style == "UPCOMING":
                is_upcoming = True
    if is_live:
        return "live", members_only
    if is_upcoming:
        return "upcoming", members_only
    if _extract_yt_text(vr.get("lengthText")) or _extract_yt_text(vr.get("publishedTimeText")):
        return "vod", members_only
    return "", members_only


def _parse_youtube_video_list_html(
    html_text: str,
    *,
    limit: int,
    allowed_status: Sequence[str],
) -> List[Dict[str, Any]]:
    data = _extract_yt_initial_data(str(html_text or ""))
    if not isinstance(data, dict):
        return []
    renderers: List[Dict[str, Any]] = []
    _iter_yt_video_renderers(data, renderers)
    out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for vr in renderers:
        if len(out) >= limit:
            break
        vid = _clean_strict_text(vr.get("videoId"), 32)
        if not vid or vid in seen or not _YT_VIDEO_ID_RE.match(vid):
            continue
        status, members_only = _classify_yt_renderer(vr)
        if members_only or status not in allowed_status:
            continue
        seen.add(vid)
        out.append(
            {
                "video_id": vid,
                "stream_key": f"yt:{vid}",
                "title": _clean_strict_text(_extract_yt_text(vr.get("title")), MAX_PROBE_TITLE_LEN),
                "url": f"https://www.youtube.com/watch?v={vid}",
                "duration_text": _clean_strict_text(_extract_yt_text(vr.get("lengthText")), 20),
                "published_text": _clean_strict_text(_extract_yt_text(vr.get("publishedTimeText")), 60),
                "status": status,
            }
        )
    return out


def parse_youtube_channel_vods_html(html_text: str, *, limit: int = PROBE_VOD_LIMIT_DEFAULT) -> List[Dict[str, Any]]:
    """純函式解析頻道 /streams 頁：僅回傳已結束且公開可播的存檔直播（排除直播中、待機室與會員限定）。"""
    return _parse_youtube_video_list_html(
        html_text, limit=clamp_probe_vod_limit(limit), allowed_status=("vod",)
    )


def parse_youtube_channel_search_html(html_text: str, *, limit: int = PROBE_SEARCH_LIMIT_DEFAULT) -> List[Dict[str, Any]]:
    """純函式解析頻道內 /search 結果頁的 videoRenderer（live／upcoming／vod，排除會員限定與非法 ID）。"""
    return _parse_youtube_video_list_html(
        html_text,
        limit=clamp_probe_vod_limit(limit, has_query=True),
        allowed_status=("live", "upcoming", "vod"),
    )


def _fetch_public_html(url: str, timeout: float) -> str:
    from local_bridge import open_public_url

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _YOUTUBE_DESKTOP_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        },
        method="GET",
    )
    with open_public_url(req, timeout=max(3.0, min(float(timeout), 15.0))) as resp:
        raw_bytes = resp.read(_YOUTUBE_HTML_MAX_BYTES)
    return raw_bytes.decode("utf-8", errors="replace")


def _ytdlp_flat_recent_vods(list_url: str, limit: int, timeout: float) -> List[Dict[str, Any]]:
    """非僅本機模式限定的唯讀備援：yt-dlp --flat-playlist 列出最近存檔（失敗時回傳空清單）。"""
    try:
        from bot import _get_js_runtime_args, _get_yt_dlp_bin

        cmd = [
            _get_yt_dlp_bin(),
            *_get_js_runtime_args(),
            "--encoding", "utf-8",
            "--flat-playlist",
            "--playlist-end", str(int(limit)),
            "--dump-single-json",
            "--no-warnings",
            "--socket-timeout", "12",
            "--", list_url,
        ]
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(10.0, min(float(timeout) * 3.0, 60.0)),
            env=env,
            **_win_no_window_kwargs(),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        info = json.loads(proc.stdout)
    except Exception:
        return []
    entries = info.get("entries") if isinstance(info, dict) else None
    out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for e in entries or ():
        if len(out) >= limit:
            break
        if not isinstance(e, dict):
            continue
        if str(e.get("live_status") or "").lower() in ("is_live", "is_upcoming", "post_live"):
            continue
        if str(e.get("availability") or "").lower() in ("subscriber_only", "needs_auth", "premium_only", "private"):
            continue
        vid = _clean_strict_text(e.get("id"), 40)
        raw_url = str(e.get("url") or e.get("webpage_url") or "")
        try:
            host = (urllib.parse.urlsplit(raw_url).hostname or "").lower()
        except ValueError:
            continue
        is_yt = host == "youtube.com" or host.endswith(".youtube.com") or (not raw_url and bool(vid))
        if is_yt:
            if not _YT_VIDEO_ID_RE.match(vid) or vid in seen:
                continue
            url = f"https://www.youtube.com/watch?v={vid}"
            skey = f"yt:{vid}"
        elif (host == "twitch.tv" or host.endswith(".twitch.tv")) and raw_url.lower().startswith("https://") and vid:
            if vid in seen:
                continue
            url = _clean_strict_text(raw_url, MAX_CHANNEL_URL_LEN)
            skey = ""
        else:
            continue
        seen.add(vid)
        out.append(
            {
                "video_id": vid,
                "stream_key": skey,
                "title": _clean_strict_text(e.get("title"), MAX_PROBE_TITLE_LEN),
                "url": url,
                "duration_text": _format_duration_seconds(e.get("duration")),
                "published_text": _clean_strict_text(e.get("upload_date"), 20),
                "status": "vod",
            }
        )
    return out


def probe_channel_streams(
    target: str,
    *,
    local_only: Optional[bool] = None,
    timeout: float = 12.0,
    aliases_path: Optional[Path] = None,
    schedule_items: Optional[Sequence[ScheduledLiveItem]] = None,
    vod_downloads_dir: Optional[Path] = None,
    channels: Optional[Sequence[Mapping[str, Any]]] = None,
    include_vods: bool = False,
    vod_limit: int = PROBE_VOD_LIMIT_DEFAULT,
    query: str = "",
) -> Dict[str, Any]:
    """探測頻道目前的「直播中」與「即將開播待機室」清單，可選附最新已結束直播（recent_vods）與頻道內關鍵字搜尋（matched_videos）。

    防 SSRF、遵守僅本機模式、嚴格清洗輸出；include_vods／query 預設關閉，排程輪詢行為不變。
    """
    clean_query = clamp_probe_query(query)
    eff_limit = clamp_probe_vod_limit(vod_limit, has_query=bool(clean_query))
    resolved_url, matched_name, resolved_from = resolve_channel_target(
        target,
        channels=channels,
        aliases_path=aliases_path,
        schedule_items=schedule_items,
        vod_downloads_dir=vod_downloads_dir,
    )
    is_local = bool(local_only) if local_only is not None else (
        os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
    )
    if is_local:
        return {
            "ok": False,
            "local_only": True,
            "error": "目前已啟用「僅本機模式」，已阻擋對外頻道探測請求。",
            "channel_name": matched_name,
            "channel_url": resolved_url,
            "resolved_from": resolved_from,
            "count": 0,
            "items": [],
        }

    from local_bridge import open_public_url

    yt_streams_url = _to_youtube_streams_url(resolved_url)
    if yt_streams_url:
        try:
            html_text = _fetch_public_html(yt_streams_url, timeout)
        except Exception as exc:
            return {
                "ok": False,
                "local_only": False,
                "error": _clean_strict_text(str(exc), 200) or "頻道連線探測失敗。",
                "channel_name": matched_name,
                "channel_url": resolved_url,
                "resolved_from": resolved_from,
                "count": 0,
                "items": [],
            }
        items = parse_youtube_channel_streams_html(html_text)
        recent_vods: List[Dict[str, Any]] = []
        matched_videos: List[Dict[str, Any]] = []
        if clean_query:
            base_url = _to_youtube_channel_base_url(resolved_url)
            if base_url:
                search_url = f"{base_url}/search?query={urllib.parse.quote(clean_query, safe='')}"
                try:
                    matched_videos = parse_youtube_channel_search_html(
                        _fetch_public_html(search_url, timeout), limit=eff_limit
                    )
                except Exception:
                    matched_videos = []
        elif include_vods:
            recent_vods = parse_youtube_channel_vods_html(html_text, limit=eff_limit)
            if len(recent_vods) < eff_limit and eff_limit > PROBE_VOD_FIRST_PAGE_CAP:
                fallback = _ytdlp_flat_recent_vods(yt_streams_url, eff_limit, timeout)
                if len(fallback) > len(recent_vods):
                    recent_vods = fallback[:eff_limit]
        return {
            "ok": True,
            "local_only": False,
            "channel_name": matched_name,
            "channel_url": resolved_url,
            "resolved_from": resolved_from,
            "count": len(items),
            "items": items[:MAX_PROBE_CHANNEL_ITEMS],
            "recent_vods": recent_vods,
            "matched_videos": matched_videos,
        }

    # 單場網址或非 YouTube 頻道：復用 probe_live_schedule_url（YouTube 直讀走 open_public_url，其他走 CREATE_NO_WINDOW yt-dlp）
    res = probe_live_schedule_url(resolved_url, local_only=False, timeout=timeout)
    if not res.get("ok"):
        return {
            "ok": False,
            "local_only": bool(res.get("local_only")),
            "error": _clean_strict_text(res.get("error") or "探測失敗。", 200),
            "channel_name": matched_name,
            "channel_url": resolved_url,
            "resolved_from": resolved_from,
            "count": 0,
            "items": [],
        }

    items_out: List[Dict[str, Any]] = []
    live_status = str(res.get("live_status") or "").strip().lower()
    is_live = bool(res.get("is_live")) or live_status == "is_live"
    is_upcoming = live_status == "is_upcoming"
    if is_live or is_upcoming:
        sched_ts = float(res.get("scheduled_start_ts") or res.get("release_timestamp") or 0.0)
        items_out.append(
            {
                "title": _clean_strict_text(res.get("title"), MAX_PROBE_TITLE_LEN),
                "status": "is_live" if is_live else "is_upcoming",
                "scheduled_start_ts": sched_ts,
                "scheduled_start_time": _format_local_iso(sched_ts) if sched_ts > 0.0 else "",
                "url": _clean_strict_text(resolved_url, MAX_CHANNEL_URL_LEN),
            }
        )
    uploader_name = matched_name or _clean_strict_text(res.get("uploader"), MAX_CHANNEL_NAME_LEN)
    non_yt_vods: List[Dict[str, Any]] = []
    if include_vods and not clean_query:
        try:
            _h = (urllib.parse.urlsplit(resolved_url).hostname or "").lower()
            _p = [x for x in urllib.parse.urlsplit(resolved_url).path.split("/") if x]
        except ValueError:
            _h, _p = "", []
        if (_h == "twitch.tv" or _h.endswith(".twitch.tv")) and len(_p) == 1:
            non_yt_vods = _ytdlp_flat_recent_vods(
                f"https://www.twitch.tv/{_p[0]}/videos", eff_limit, timeout
            )
    return {
        "ok": True,
        "local_only": False,
        "channel_name": uploader_name,
        "channel_url": resolved_url,
        "resolved_from": resolved_from,
        "count": len(items_out),
        "items": items_out[:MAX_PROBE_CHANNEL_ITEMS],
        "recent_vods": non_yt_vods,
        "matched_videos": [],
    }

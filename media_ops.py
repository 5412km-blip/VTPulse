"""media_ops.py - 影片／音訊轉錄快取、FFmpeg 無損／精準切片、靜音對齊、波形與本地直播庫掃描"""

from __future__ import annotations

import array
import errno
from i18n import t, tr_log
import concurrent.futures
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, List, Mapping, MutableMapping, Optional, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bot import (
    HotspotCluster,
    extract_mmdd_from_info,
    extract_video_id,
    format_seconds,
    get_ffmpeg_bin,
    get_ffprobe_bin,
    sanitize_download_title,
)
from models import (
    HighlightClip,
    LocalVodEntry,
    format_clip_export_title,
)
from whisper_engine import (
    COHERE_ENGINES,
    ENGINE_AUTO,
    ENGINE_KEY_TO_LABEL,
    detect_whisper_capabilities,
)

_TIME_RE = re.compile(
    r"(?:(?P<h>\d{1,2}):)?(?P<m>\d{2}):(?P<s>\d{2})[.,](?P<ms>\d{3})"
)

def _parse_timestamp(ts: str) -> float:
    m = _TIME_RE.search(ts.strip())
    if not m:
        return 0.0
    h = int(m.group("h") or 0)
    mi = int(m.group("m"))
    s = int(m.group("s"))
    ms = int(m.group("ms"))
    return h * 3600 + mi * 60 + s + ms / 1000.0

def read_subtitle_window(
    subtitle_path: Path,
    window_start: float,
    window_end: float,
) -> str:
    """從 .vtt 或 .srt 字幕檔擷取指定秒數區間內的帶時間戳記文字"""
    if not subtitle_path or not subtitle_path.is_file():
        return ""

    raw = subtitle_path.read_text(encoding="utf-8", errors="ignore")
    blocks = re.split(r"\r?\n\r?\n", raw)
    lines_out: List[str] = []

    for block in blocks:
        block_lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not block_lines:
            continue
        time_line_idx = next((i for i, ln in enumerate(block_lines) if "-->" in ln), None)
        if time_line_idx is None:
            continue

        parts = block_lines[time_line_idx].split("-->")
        if len(parts) < 2:
            continue

        start_s = _parse_timestamp(parts[0])
        end_s = _parse_timestamp(parts[1])
        if end_s < window_start or start_s > window_end:
            continue

        text_lines = block_lines[time_line_idx + 1 :]
        # 移除 VTT 內嵌標籤（如 <00:01:02.000><c>）
        cleaned = re.sub(r"<[^>]+>", "", " ".join(text_lines)).strip()
        if cleaned:
            lines_out.append(f"[{start_s:.1f}s - {end_s:.1f}s] {cleaned}")

    return "\n".join(lines_out)

_WHISPER_MODEL_CACHE: dict[tuple[str, str], Any] = {}

_WHISPER_LOCK = threading.Lock()


def _get_cached_faster_whisper(
    model_size: str,
    log: Optional[Callable[[str], None]] = None,
    device: str = "auto",
) -> Any:
    """向後相容別名：委派至 whisper_engine 統一模型快取（含 PyAV 19 墊片與僅本機模式保護）。"""
    import whisper_engine as _we

    return _we._get_cached_faster_whisper(model_size, log=log, device=device)


def _get_cached_openai_whisper(
    model_size: str,
    log: Optional[Callable[[str], None]] = None,
) -> Any:
    """向後相容別名：與 whisper_engine 共享單一模型駐留生命週期。"""
    import whisper_engine as _we

    with _we._MODEL_LOCK:
        key = ("openai_whisper", model_size)
        model = _we._MODEL_CACHE.get(key)
    if model is not None:
        return model
    _we.release_cached_whisper_models(log=log)
    import whisper  # type: ignore

    if log:
        log(tr_log(f"[Whisper] 首次載入 openai-whisper ({model_size}) 模型並駐留記憶體快取..."))
    loaded_model = whisper.load_model(model_size)
    with _we._MODEL_LOCK:
        _we._MODEL_CACHE[key] = loaded_model
    return loaded_model


def clear_media_whisper_cache(log: Optional[Callable[[str], None]] = None) -> bool:
    """向後相容清理入口：若仍有外部殘留於舊快取字典之模型則予以釋放。"""
    with _WHISPER_LOCK:
        had_models = bool(_WHISPER_MODEL_CACHE)
        _WHISPER_MODEL_CACHE.clear()
    if had_models:
        import gc

        gc.collect()
        try:
            import torch  # type: ignore

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
        if log:
            log(tr_log("[記憶體管理] 已清除 Step 1 局部 Whisper 模型快取。"))
    return had_models


def transcribe_with_whisper(
    video_path: Path,
    window_start: float,
    window_end: float,
    model_size: str = "small",
    log: Optional[Callable[[str], None]] = None,
    initial_prompt: str = "",
    engine: str = ENGINE_AUTO,
    language: str = "",
    glossary_pairs: Optional[Sequence[tuple[str, str]]] = None,
    device: str = "auto",
    device_state: Optional[dict[str, str]] = None,
    ggml_cli_path: str = "",
    ggml_model_path: str = "",
) -> str:
    """
    當沒有 CC 字幕時，直接委派至 whisper_engine.transcribe_media_to_segments 統一管線，
    完整支援自訂 ASR（custom:*）、Cohere Transcribe 2、GGML / whisper.cpp、faster-whisper、
    openai-whisper、PyAV 19 相容墊片與「🔒 僅本機模式」離線保護，並套用專名詞庫習慣換字。
    """
    if not video_path or not video_path.is_file():
        raise FileNotFoundError(tr_log(f"無法執行 Whisper 轉錄，找不到影片檔案：{video_path}"))

    import whisper_engine as _we

    duration = max(1.0, float(window_end) - float(window_start))
    segs = _we.transcribe_media_to_segments(
        media_path=video_path,
        engine=engine,
        model_size=model_size,
        ggml_cli_path=ggml_cli_path,
        ggml_model_path=ggml_model_path,
        language=language,
        initial_prompt=initial_prompt,
        vad_filter=True,
        start_sec=float(window_start),
        duration_sec=duration,
        log=log,
        device=device,
        device_state=device_state,
    )
    if glossary_pairs:
        segs = _we.apply_text_replacements(segs, glossary_pairs)
    lines: List[str] = []
    for seg in segs:
        txt = str(seg.text or "").strip()
        if not txt:
            continue
        if engine in COHERE_ENGINES:
            txt = _we._convert_chinese_script(txt, "zh-TW")
            if not txt:
                continue
        abs_start = float(window_start) + float(seg.start_sec)
        abs_end = float(window_start) + float(seg.end_sec)
        lines.append(f"[{abs_start:.1f}s - {abs_end:.1f}s] {txt}")
    return "\n".join(lines)


def get_transcript_for_window(
    video_path: Optional[Path],
    subtitle_path: Optional[Path],
    win_start: float,
    win_end: float,
    whisper_model: str = "small",
    log: Optional[Callable[[str], None]] = None,
    initial_prompt: str = "",
    engine: str = ENGINE_AUTO,
    language: str = "",
    glossary_pairs: Optional[Sequence[tuple[str, str]]] = None,
    device: str = "auto",
    device_state: Optional[dict[str, str]] = None,
    ggml_cli_path: str = "",
    ggml_model_path: str = "",
) -> tuple[str, str]:
    """
    取得指定絕對時間區間 [win_start, win_end] 的逐字稿。
    優先讀取 CC 字幕，若無可用字幕則呼叫指定語音引擎局部轉錄（未安裝選配引擎自動退回 Whisper）。
    """
    win_start = max(0.0, float(win_start))
    win_end = max(win_start + 1.0, float(win_end))

    if subtitle_path and subtitle_path.is_file():
        sub_text = read_subtitle_window(subtitle_path, win_start, win_end)
        if sub_text.strip():
            return ("CC 字幕", sub_text)

    if log:
        eng_lbl = (
            ENGINE_KEY_TO_LABEL.get(engine, "Whisper")
            if (engine in COHERE_ENGINES or str(engine or "").startswith("custom:"))
            else "Whisper"
        )
        log(
            t(
                "log.transcript_no_cc_fallback",
                start=format_seconds(int(win_start)),
                end=format_seconds(int(win_end)),
                engine=eng_lbl,
            )
        )
    whisper_text = transcribe_with_whisper(
        video_path=video_path,  # type: ignore[arg-type]
        window_start=win_start,
        window_end=win_end,
        model_size=whisper_model,
        log=log,
        initial_prompt=initial_prompt,
        engine=engine,
        language=language,
        glossary_pairs=glossary_pairs,
        device=device,
        device_state=device_state,
        ggml_cli_path=ggml_cli_path,
        ggml_model_path=ggml_model_path,
    )
    if engine in COHERE_ENGINES:
        src_name = "Cohere"
    elif str(engine or "").startswith("custom:"):
        src_name = ENGINE_KEY_TO_LABEL.get(engine, engine)
    else:
        src_name = "Whisper"
    return (src_name, whisper_text)

def make_transcript_cache_key(
    media_path: Optional[Path],
    win_start: int,
    win_end: int,
    *,
    engine: str = "",
    model_size: str = "",
    language: str = "",
    vad_filter: bool = True,
    glossary_sig: str = "",
) -> str:
    """
    以檔名＋大小＋修改時間＋時間區間＋實際解析引擎／模型／語言／VAD／詞庫指紋產生快取鍵：
    換檔案內容、換引擎、換模型、換語言、改 VAD、改詞庫或更新同名自訂模型權重時皆會自動失效。
    """
    if media_path and media_path.is_file():
        try:
            st = media_path.stat()
            media_id = f"{media_path.name}:{st.st_size}:{st.st_mtime_ns}"
        except OSError:
            media_id = str(media_path)
    else:
        media_id = str(media_path or "")
    parts = [media_id, str(int(win_start)), str(int(win_end))]
    eng = str(engine or "").strip()
    if eng == ENGINE_AUTO:
        try:
            eng = f"auto->{detect_whisper_capabilities()['recommended']}"
        except Exception:
            eng = "auto"
    elif eng.startswith("custom:"):
        try:
            from custom_asr import get_custom_asr_model

            cm = get_custom_asr_model(eng)
            if cm is not None:
                src_p = Path(cm.local_path or cm.source)
                m_sig = ""
                if src_p.exists():
                    try:
                        m_sig = str(src_p.stat().st_mtime_ns)
                    except OSError:
                        m_sig = ""
                eng = f"{eng}@{cm.backend}:{cm.source}:{m_sig}"
        except Exception:
            pass
    mdl = str(model_size or "").strip()
    lang = str(language or "").strip().lower()
    vad_tag = "v1" if vad_filter else "v0"
    g_hash = hashlib.sha1(str(glossary_sig or "").encode("utf-8", errors="ignore")).hexdigest()[:8] if glossary_sig else "-"
    parts.append(f"{eng}|{mdl}|{lang}|{vad_tag}|{g_hash}")
    return "|".join(parts)

_VIDEO_DURATION_CACHE: dict[tuple[str, int, int], float] = {}

_MP4_TAGS_CACHE: dict[tuple[str, int, int], dict[str, str]] = {}

_MEDIA_META_CACHE_LOCK = threading.Lock()
_MEDIA_META_CACHE_MAX_SIZE = 1024

_WIN_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _put_bounded_meta_cache(cache: dict[Any, Any], key: Any, value: Any) -> None:
    with _MEDIA_META_CACHE_LOCK:
        if key in cache:
            cache.pop(key, None)
        while len(cache) >= _MEDIA_META_CACHE_MAX_SIZE:
            cache.pop(next(iter(cache)), None)
        cache[key] = value


_DURATION_TAG_RE = re.compile(r"^(?P<h>\d+):(?P<m>\d{2}):(?P<s>\d{2}(?:\.\d+)?)$")


def _parse_duration_value(raw_val: Any) -> Optional[float]:
    """將 ffprobe 數值字串或 HH:MM:SS.fff 標籤安全解析為正有限秒數。"""
    if raw_val is None or isinstance(raw_val, bool):
        return None
    if isinstance(raw_val, (int, float)):
        val = float(raw_val)
        return val if (math.isfinite(val) and val > 0.0) else None
    text = str(raw_val).strip()
    if not text or text.upper() == "N/A":
        return None
    try:
        val = float(text)
        return val if (math.isfinite(val) and val > 0.0) else None
    except ValueError:
        pass
    m = _DURATION_TAG_RE.match(text)
    if m:
        val = int(m.group("h")) * 3600.0 + int(m.group("m")) * 60.0 + float(m.group("s"))
        return val if (math.isfinite(val) and val > 0.0) else None
    return None


def _parse_ffprobe_duration_output(raw_stdout: str) -> Optional[float]:
    """解析 ffprobe JSON（format + video/audio streams）或純文字輸出，取最大有效正秒數。"""
    text = (raw_stdout or "").strip()
    if not text:
        return None
    candidates: List[float] = []
    if text.startswith("{"):
        try:
            payload = json.loads(text)
            if isinstance(payload, dict):
                fmt = payload.get("format")
                if isinstance(fmt, dict):
                    fmt_dur = _parse_duration_value(fmt.get("duration"))
                    if fmt_dur is not None:
                        candidates.append(fmt_dur)
                for stream in payload.get("streams") or []:
                    if not isinstance(stream, dict):
                        continue
                    disp = stream.get("disposition")
                    if isinstance(disp, dict) and bool(disp.get("attached_pic")):
                        continue
                    ctype = str(stream.get("codec_type") or "").strip().lower()
                    if ctype and ctype not in ("video", "audio"):
                        continue
                    s_dur = _parse_duration_value(stream.get("duration"))
                    if s_dur is not None:
                        candidates.append(s_dur)
                    tags = stream.get("tags")
                    if isinstance(tags, dict):
                        for tk_name, tk_val in tags.items():
                            if str(tk_name).upper() == "DURATION" or str(tk_name).upper().startswith("DURATION-"):
                                t_dur = _parse_duration_value(tk_val)
                                if t_dur is not None:
                                    candidates.append(t_dur)
                if candidates:
                    return max(candidates)
        except Exception:
            pass
    for line in text.splitlines():
        val = _parse_duration_value(line)
        if val is not None:
            candidates.append(val)
    return max(candidates) if candidates else None


def get_video_duration(video_path: Path) -> Optional[float]:
    """透過 ffprobe 取得影片總長度（秒），同時參考 format 與 video/audio 串流片長並具備 UTF-8 安全解碼與快取。"""
    try:
        st = video_path.stat()
        ck = (str(video_path), int(st.st_mtime_ns), int(st.st_size))
        with _MEDIA_META_CACHE_LOCK:
            cached = _VIDEO_DURATION_CACHE.get(ck)
        if cached is not None and math.isfinite(cached) and cached > 0.0:
            return cached
        proc = subprocess.run(
            [
                get_ffprobe_bin(),
                "-v", "error",
                "-show_entries", "format=duration:stream=codec_type,disposition,duration:stream_tags=DURATION",
                "-of", "json",
                "-i", str(video_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            timeout=8,
            creationflags=_WIN_NO_WINDOW,
        )
        val = _parse_ffprobe_duration_output(proc.stdout)
        if val is None or not math.isfinite(val) or val <= 0.0:
            return None
        _put_bounded_meta_cache(_VIDEO_DURATION_CACHE, ck, val)
        return val
    except Exception:
        return None


def has_video_stream(file_path: Path) -> bool:
    """確認媒體含可播放影像串流；封面影像不視為影片畫面。"""
    path = Path(file_path)
    if not path.is_file():
        return False
    if path.suffix.lower() in {".m4a", ".mp3", ".wav", ".opus", ".ogg", ".flac", ".aac", ".wma", ".mka", ".weba"}:
        return False
    try:
        proc = subprocess.run(
            [get_ffprobe_bin(), "-v", "error", "-show_entries", "stream=codec_type,disposition",
             "-of", "json", str(path)], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=8, creationflags=_WIN_NO_WINDOW,
        )
        if proc.returncode != 0:
            return False
        streams = json.loads(proc.stdout or "{}").get("streams") or []
        return any(s.get("codec_type") == "video" and not bool((s.get("disposition") or {}).get("attached_pic")) for s in streams)
    except Exception:
        return False

_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\x00-\x1f\\/:*?"<>|]+', "_", str(name or ""))
    cleaned = re.sub(r"\.{2,}", "_", cleaned)
    cleaned = cleaned.strip(" ._")[:60].strip(" .")
    if not cleaned:
        return "clip"
    if cleaned.upper().split(".")[0] in _WIN_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned

def compute_clip_bounds(
    clip: HighlightClip,
    global_offset_sec: float = 0.0,
    padding_sec: float = 0.0,
    video_duration: Optional[float] = None,
    max_clip_sec: float = 600.0,
) -> tuple[float, float]:
    """計算套用微調、疊算與片長防呆後的實際切片區間 (final_start, final_end)"""
    raw_start = min(clip.start_time, clip.end_time)
    raw_end = max(clip.start_time, clip.end_time)

    final_start = max(0.0, raw_start + global_offset_sec - padding_sec)
    final_end = max(final_start + 5.0, raw_end + global_offset_sec + padding_sec)

    # 防止 AI 吐出異常超長區間（預設上限 10 分鐘）
    if final_end - final_start > max_clip_sec:
        final_end = final_start + max_clip_sec

    # 防止超出影片實際總長度
    if video_duration is not None and video_duration > 0:
        final_start = min(final_start, max(0.0, video_duration - 1.0))
        final_end = min(final_end, video_duration)
        if final_end <= final_start:
            raise ValueError(tr_log(f"切片時間超出影片長度（{final_start:.1f}s ~ {final_end:.1f}s / 總長 {video_duration:.1f}s）"))

    return final_start, final_end

def merge_overlapping_clips(
    clips: List[HighlightClip],
    min_overlap_sec: float = 12.0,
    min_overlap_ratio: float = 0.25,
    log: Optional[Callable[[str], None]] = None,
) -> List[HighlightClip]:
    """
    將時間區間重疊的精華片段自動合併為單一完整精華，避免重複切片。
    條件：兩段重疊 >= min_overlap_sec 秒，或重疊比例 >= 較短片段的 min_overlap_ratio。
    """
    if len(clips) <= 1:
        return list(clips)

    ordered = sorted(clips, key=lambda c: (c.start_time, c.end_time))
    merged: List[HighlightClip] = [ordered[0]]

    for cur in ordered[1:]:
        prev = merged[-1]
        overlap = min(prev.end_time, cur.end_time) - max(prev.start_time, cur.start_time)
        prev_dur = max(1.0, prev.end_time - prev.start_time)
        cur_dur = max(1.0, cur.end_time - cur.start_time)
        shorter_dur = min(prev_dur, cur_dur)

        if overlap >= min_overlap_sec or (overlap > 0 and (overlap / shorter_dur) >= min_overlap_ratio):
            new_start = min(prev.start_time, cur.start_time)
            new_end = max(prev.end_time, cur.end_time)
            # 保留涵蓋較完整那支的標題與前因／爆點，並補充另一支的爆點於理由中
            primary, secondary = (prev, cur) if prev_dur >= cur_dur else (cur, prev)
            extra_note = secondary.punchline or secondary.title
            combined_reason = primary.reason
            if extra_note and extra_note not in combined_reason:
                combined_reason = f"{combined_reason}；併入相鄰重疊亮點：{extra_note}" if combined_reason else extra_note

            if log:
                log(
                    tr_log(f"  -> [去重合併] 「{prev.title}」({format_seconds(int(prev.start_time))}~{format_seconds(int(prev.end_time))})"
                    f" + 「{cur.title}」({format_seconds(int(cur.start_time))}~{format_seconds(int(cur.end_time))})"
                    f" => {format_seconds(int(new_start))}~{format_seconds(int(new_end))}")
                )

            merged[-1] = HighlightClip(
                is_highlight=primary.is_highlight,
                start_time=new_start,
                end_time=new_end,
                title=primary.title,
                reason=combined_reason,
                peak_sec=primary.peak_sec,
                setup=primary.setup or secondary.setup,
                punchline=primary.punchline or secondary.punchline,
                selected=prev.selected or cur.selected,
            )
        else:
            merged.append(cur)

    return merged

_CLIP_TS_RANGE_RE = re.compile(r"^\s*(\d+)_\((\d{6})-(\d{6})\)(.*)$")

CLIPPER_HISTORY_FILENAME = ".clipper_history.json"

def load_skipped_history(clip_dir: Path) -> List[tuple[int, int]]:
    """讀取上次 Step 1 AI 分析略過的區間紀錄（如打招呼／降落）"""
    hist_path = clip_dir / CLIPPER_HISTORY_FILENAME
    if not hist_path.is_file():
        return []
    try:
        data = json.loads(hist_path.read_text(encoding="utf-8", errors="ignore"))
        raw = data.get("skipped_intervals", []) if isinstance(data, dict) else []
        out: List[tuple[int, int]] = []
        for item in raw:
            if isinstance(item, list) and len(item) >= 2:
                s, e = int(item[0]), int(item[1])
                if e >= s:
                    out.append((s, e))
        return out
    except Exception:
        return []

def save_skipped_history(
    clip_dir: Path,
    skipped_clips: List[HighlightClip],
    merge_existing: bool = True,
) -> None:
    """將本次 AI 略過的區間記錄至 .clipper_history.json，供下次增量補抓選擇性跳過"""
    if not skipped_clips:
        return
    try:
        clip_dir.mkdir(parents=True, exist_ok=True)
        existing = load_skipped_history(clip_dir) if merge_existing else []
        seen = set(existing)
        for c in skipped_clips:
            pair = (max(0, int(c.start_time)), max(int(c.start_time), int(c.end_time)))
            if pair not in seen:
                seen.add(pair)
                existing.append(pair)
        hist_path = clip_dir / CLIPPER_HISTORY_FILENAME
        payload = json.dumps({"skipped_intervals": [list(p) for p in existing]}, ensure_ascii=False, indent=2)
        tmp_path = hist_path.with_name(f"{hist_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(str(tmp_path), str(hist_path))
        except OSError:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except Exception:
        pass

def clear_skipped_history(clip_dir: Path) -> None:
    """全刪覆蓋重跑時，一併清除舊的 AI 略過紀錄"""
    hist_path = clip_dir / CLIPPER_HISTORY_FILENAME
    if hist_path.is_file():
        try:
            hist_path.unlink()
        except Exception:
            pass

def read_mp4_metadata_tags(mp4_path: Path) -> dict[str, str]:
    """透過 ffprobe 讀取 MP4 既有 title / comment / description 中繼資料（具執行緒安全有界快取、6 秒逾時與無黑窗保護）"""
    try:
        st = mp4_path.stat()
        ck = (str(mp4_path), int(st.st_mtime_ns), int(st.st_size))
        with _MEDIA_META_CACHE_LOCK:
            cached = _MP4_TAGS_CACHE.get(ck)
        if cached is not None:
            return dict(cached)
        proc = subprocess.run(
            [get_ffprobe_bin(), "-v", "error", "-show_entries", "format_tags", "-of", "json", str(mp4_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=_WIN_NO_WINDOW,
        )
        data = json.loads(proc.stdout or "{}")
        tags = data.get("format", {}).get("tags", {})
        if isinstance(tags, dict):
            parsed = {str(k).lower(): str(v) for k, v in tags.items()}
            _put_bounded_meta_cache(_MP4_TAGS_CACHE, ck, parsed)
            return dict(parsed)
    except Exception:
        pass
    return {}

def load_clip_from_mp4(mp4_path: Path) -> Optional[HighlightClip]:
    """從既有切片檔名與 MP4 註解還原 HighlightClip，方便載回時間軸微調並覆蓋舊檔"""
    if not mp4_path.is_file():
        return None
    stem = mp4_path.stem
    m = _CLIP_TS_RANGE_RE.match(stem)
    if m:
        orig_idx = int(m.group(1))
        s_sec = float(_hhmmss_to_sec(m.group(2)))
        e_sec = float(_hhmmss_to_sec(m.group(3)))
        title = m.group(4).strip() or stem
    else:
        m_old = re.match(r"^\s*(\d+)_(\d+)s_(.*)$", stem)
        if not m_old:
            return None
        orig_idx = int(m_old.group(1))
        s_sec = float(m_old.group(2))
        dur = get_video_duration(mp4_path) or 60.0
        e_sec = s_sec + dur
        title = m_old.group(3).strip() or stem

    if e_sec <= s_sec:
        dur = get_video_duration(mp4_path) or 30.0
        e_sec = s_sec + dur

    tags = read_mp4_metadata_tags(mp4_path)
    comment = tags.get("comment") or tags.get("description") or ""
    from models import parse_clip_comment_fields
    setup, punchline, reason = parse_clip_comment_fields(comment)

    return HighlightClip(
        is_highlight=True,
        start_time=s_sec,
        end_time=e_sec,
        title=tags.get("title", "").strip() or title,
        reason=reason,
        peak_sec=int((s_sec + e_sec) / 2.0),
        setup=setup,
        punchline=punchline,
        selected=True,
        source_clip_path=mp4_path,
        original_index=orig_idx,
        manual_trimmed=True,
    )

def load_clips_from_mp4_batch(
    mp4_paths: List[Path],
    max_workers: int = 4,
) -> List[tuple[Path, Optional[HighlightClip]]]:
    """以多執行緒並行呼叫 load_clip_from_mp4 讀取多個既有 Clip（保留原排序，載入速度快 3~4 倍）"""
    if not mp4_paths:
        return []
    if len(mp4_paths) == 1:
        return [(mp4_paths[0], load_clip_from_mp4(mp4_paths[0]))]
    workers = min(max(1, max_workers), len(mp4_paths))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        metas = list(pool.map(load_clip_from_mp4, mp4_paths))
    return list(zip(mp4_paths, metas))

_YT_ID_11_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_BILI_BV_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b", re.IGNORECASE)
_STREAM_TRACKING_PARAMS = {
    "t", "time_continue", "si", "list", "index", "pp", "feature", "ab_channel",
    "spm_id_from", "from_source", "vd_source", "fbclid", "gclid", "ref",
}


def compute_stream_key(
    url: str,
    *,
    live_session_id: str = "",
    recorded_at: Optional[float] = None,
) -> str:
    """
    依平台規則產生跨次一致的同場直播識別碼（stream_key）：
    - YouTube：正規化 11 碼 video_id（排除 t=/si=/list= 等時間與追蹤參數），直播與轉檔 VOD 共用同一識別碼。
    - Twitch 固定頻道頁：結合頻道名與開播 session ID（或當日日期 YYYYMMDD），同日重錄合併、隔日建新卡。
    - Bilibili 直播間：結合房間號與開播 session ID（或當日日期 YYYYMMDD），同日重錄合併、隔日建新卡。
    - Twitch VOD / Bilibili BV 影片：直接以影片 ID 作為唯一鍵。
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        ts = float(recorded_at) if recorded_at is not None else time.time()
        if not math.isfinite(ts):
            ts = time.time()
    except (TypeError, ValueError):
        ts = time.time()
    try:
        day_tag = datetime.fromtimestamp(ts).strftime("%Y%m%d")
    except (OSError, OverflowError, ValueError):
        day_tag = datetime.fromtimestamp(time.time()).strftime("%Y%m%d")
    sess = re.sub(r"[^A-Za-z0-9_-]+", "", str(live_session_id or "").strip())

    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    path_parts = [p for p in (parsed.path or "").split("/") if p]
    q_dict = dict(parse_qsl(parsed.query, keep_blank_values=False))

    # 1. YouTube
    if host in ("youtu.be", "www.youtu.be") or host.endswith("youtube.com"):
        vid = ""
        if host in ("youtu.be", "www.youtu.be") and path_parts:
            vid = path_parts[0]
        elif "v" in q_dict and q_dict["v"]:
            vid = q_dict["v"]
        elif len(path_parts) >= 2 and path_parts[0] in ("live", "shorts", "embed", "v"):
            vid = path_parts[1]
        if not vid:
            vid = extract_video_id(raw) or ""
        vid = vid.strip()
        if _YT_ID_11_RE.match(vid):
            return f"yt:{vid}"

    # 2. Twitch
    if host == "twitch.tv" or host.endswith(".twitch.tv"):
        if len(path_parts) >= 2 and path_parts[0].lower() == "videos" and path_parts[1].isdigit():
            return f"tw_vod:{path_parts[1]}"
        if path_parts:
            chan = path_parts[0].lower()
            if chan not in ("directory", "downloads", "jobs", "p", "search", "settings", "subscriptions", "videos"):
                token = sess or day_tag
                return f"tw_live:{chan}:{token}"

    # 3. Bilibili
    if host == "live.bilibili.com":
        for seg in path_parts:
            if seg.isdigit():
                token = sess or day_tag
                return f"bili_live:{seg}:{token}"
    if host == "bilibili.com" or host.endswith(".bilibili.com"):
        m_bv = _BILI_BV_RE.search(parsed.path or "")
        if m_bv:
            return f"bili_vod:{m_bv.group(1)}"

    # 4. 其他平台：去除追蹤參數與時間參數後正規化
    clean_q = [
        (k, v)
        for k, v in sorted(parse_qsl(parsed.query, keep_blank_values=False))
        if k.lower() not in _STREAM_TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    norm_url = urlunsplit((
        parsed.scheme.lower() or "https",
        host,
        (parsed.path or "").rstrip("/"),
        urlencode(clean_q),
        "",
    ))
    digest = hashlib.sha256(norm_url.encode("utf-8", errors="ignore")).hexdigest()[:12]
    return f"url:{host or 'local'}:{digest}"


def _norm_file_key(p: Path) -> str:
    try:
        resolved = p.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(p)))
    return os.path.normcase(str(resolved)).casefold()


def _safe_finite_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, str) and not val.strip():
        return default
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def normalize_vod_segments(raw_segments: Any) -> List[dict[str, Any]]:
    """將設定檔中的分段列表標準化並過濾無效項目。"""
    out: List[dict[str, Any]] = []
    if not isinstance(raw_segments, list):
        return out
    seen: set[str] = set()
    for item in raw_segments:
        if not isinstance(item, Mapping):
            continue
        raw_p = str(item.get("path") or "").strip()
        if not raw_p:
            continue
        k = _norm_file_key(Path(raw_p))
        if k in seen:
            continue
        seen.add(k)
        rec_at = _safe_finite_float(item.get("recorded_at"), 0.0) or 0.0
        dur = _safe_finite_float(item.get("duration_sec"), 0.0) or 0.0
        start_sec = _safe_finite_float(item.get("start_sec"), None)
        end_sec = _safe_finite_float(item.get("end_sec"), None)
        seg_row: dict[str, Any] = {
            "path": raw_p,
            "kind": str(item.get("kind") or "live_record").strip(),
            "recorded_at": rec_at,
            "duration_sec": max(0.0, dur),
            "start_sec": start_sec,
            "end_sec": end_sec,
            "label": str(item.get("label") or "").strip(),
        }
        rec_start_utc = _safe_finite_float(item.get("record_start_utc"), None)
        if rec_start_utc is not None and rec_start_utc > 0.0:
            seg_row["record_start_utc"] = rec_start_utc
        rec_start_iso = str(item.get("record_start_iso") or "").strip()
        if rec_start_iso:
            seg_row["record_start_iso"] = rec_start_iso
        out.append(seg_row)
    out.sort(key=lambda s: (1 if s.get("kind") == "merged" else 0, float(s.get("recorded_at") or 0.0)))
    return out


def _fmt_short_duration(sec: float) -> str:
    s = max(0, int(round(float(sec or 0.0))))
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{ss:02d}"
    return f"{m:02d}:{ss:02d}"


def format_vod_segment_label(idx: int, seg: Mapping[str, Any]) -> str:
    """產生直觀的四語分段標籤（顯示實際錄製／抓取時分、片長與區間時間碼）。"""
    from i18n import get_language

    lang = get_language()
    kind = str(seg.get("kind") or "live_record").strip()
    rec_at = _safe_finite_float(seg.get("recorded_at"), 0.0) or 0.0
    if rec_at > 0:
        try:
            hhmm = datetime.fromtimestamp(rec_at).strftime("%H:%M")
        except (OSError, OverflowError, ValueError):
            hhmm = "--:--"
    else:
        hhmm = "--:--"
    dur = max(0.0, _safe_finite_float(seg.get("duration_sec"), 0.0) or 0.0)
    if lang == "en":
        dur_txt = f"dur {_fmt_short_duration(dur)}" if dur > 0 else "unknown duration"
        s_sec = seg.get("start_sec")
        e_sec = seg.get("end_sec")
        if kind == "merged":
            return f"🔗 Merged Lossless ({hhmm}, {dur_txt})"
        if kind == "vod_download":
            return f"📥 Full VOD ({hhmm}, {dur_txt})"
        if kind == "range_clip" or (s_sec is not None and e_sec is not None):
            if s_sec is not None and e_sec is not None:
                rng_txt = f"{format_seconds(float(s_sec))} - {format_seconds(float(e_sec))}"
                return f"Range {idx}: {rng_txt} ({hhmm}, {dur_txt})"
            return f"Range {idx} ({hhmm}, {dur_txt})"
        return f"Segment {idx} (started {hhmm}, {dur_txt})"
    if lang == "ja":
        dur_txt = f"長さ {_fmt_short_duration(dur)}" if dur > 0 else "長さ不明"
        s_sec = seg.get("start_sec")
        e_sec = seg.get("end_sec")
        if kind == "merged":
            return f"🔗 無劣化結合ファイル（{hhmm} 結合、{dur_txt}）"
        if kind == "vod_download":
            return f"📥 フル VOD 保存（{hhmm} 保存、{dur_txt}）"
        if kind == "range_clip" or (s_sec is not None and e_sec is not None):
            if s_sec is not None and e_sec is not None:
                rng_txt = f"{format_seconds(float(s_sec))} - {format_seconds(float(e_sec))}"
                return f"区間 {idx}：{rng_txt}（{hhmm} 取得、{dur_txt}）"
            return f"区間 {idx}（{hhmm} 取得、{dur_txt}）"
        return f"セグメント {idx}（{hhmm} 録画開始、{dur_txt}）"
    if lang == "ko":
        dur_txt = f"길이 {_fmt_short_duration(dur)}" if dur > 0 else "길이 알 수 없음"
        s_sec = seg.get("start_sec")
        e_sec = seg.get("end_sec")
        if kind == "merged":
            return f"🔗 무손실 병합 파일 ({hhmm} 병합, {dur_txt})"
        if kind == "vod_download":
            return f"📥 전체 VOD 다운로드 ({hhmm} 다운로드, {dur_txt})"
        if kind == "range_clip" or (s_sec is not None and e_sec is not None):
            if s_sec is not None and e_sec is not None:
                rng_txt = f"{format_seconds(float(s_sec))} - {format_seconds(float(e_sec))}"
                return f"구간 {idx}: {rng_txt} ({hhmm} 수집, {dur_txt})"
            return f"구간 {idx} ({hhmm} 수집, {dur_txt})"
        return f"세그먼트 {idx} ({hhmm} 녹화 시작, {dur_txt})"

    dur_txt = f"長 {_fmt_short_duration(dur)}" if dur > 0 else "片長未知"
    s_sec = seg.get("start_sec")
    e_sec = seg.get("end_sec")

    if kind == "merged":
        return f"🔗 完整無損合併檔（{hhmm} 合併，{dur_txt}）"
    if kind == "vod_download":
        return f"📥 完整 VOD 下載（{hhmm} 下載，{dur_txt}）"
    if kind == "range_clip" or (s_sec is not None and e_sec is not None):
        if s_sec is not None and e_sec is not None:
            rng_txt = f"{format_seconds(float(s_sec))} - {format_seconds(float(e_sec))}"
            return f"區間 {idx}：{rng_txt}（{hhmm} 抓取，{dur_txt}）"
        return f"區間 {idx}（{hhmm} 抓取，{dur_txt}）"
    return f"分段 {idx}（{hhmm} 開始錄，{dur_txt}）"


def register_stream_recording_to_library(
    external_records: dict[str, dict[str, Any]],
    file_path: Path,
    source_url: str,
    *,
    title: str = "",
    uploader: str = "",
    kind: str = "live_record",
    recorded_at: Optional[float] = None,
    duration_sec: Optional[float] = None,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    live_session_id: str = "",
    label: str = "",
    record_start_utc: Optional[float] = None,
    record_start_iso: str = "",
) -> tuple[str, bool, int]:
    """
    將直播即時側錄檔（.mkv/.mp4）或插件背景下載／IN-OUT 區間片段依 stream_key 智慧歸併至本機直播庫。
    回傳：(entry_key, is_new_entry, total_segments_count)
    """
    resolved = file_path
    try:
        resolved = file_path.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(file_path)))

    now_ts = float(recorded_at) if recorded_at is not None else time.time()
    if duration_sec is None:
        if start_sec is not None and end_sec is not None and float(end_sec) > float(start_sec):
            duration_sec = float(end_sec) - float(start_sec)
        elif resolved.is_file():
            probed = get_video_duration(resolved)
            duration_sec = float(probed) if probed is not None else 0.0
        else:
            duration_sec = 0.0

    stream_key = compute_stream_key(source_url, live_session_id=live_session_id, recorded_at=now_ts)
    norm_path = _norm_file_key(resolved)

    new_seg: dict[str, Any] = {
        "path": str(resolved),
        "kind": str(kind or "live_record"),
        "recorded_at": now_ts,
        "duration_sec": max(0.0, float(duration_sec or 0.0)),
        "start_sec": float(start_sec) if start_sec is not None else None,
        "end_sec": float(end_sec) if end_sec is not None else None,
        "label": str(label or "").strip(),
    }
    if record_start_utc is not None and float(record_start_utc) > 0.0:
        utc_f = float(record_start_utc)
        new_seg["record_start_utc"] = utc_f
        iso_s = str(record_start_iso or "").strip()
        if not iso_s:
            from datetime import datetime, timezone

            iso_s = datetime.fromtimestamp(utc_f, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        new_seg["record_start_iso"] = iso_s
    elif str(record_start_iso or "").strip():
        new_seg["record_start_iso"] = str(record_start_iso).strip()

    # 1. 先以 stream_key 尋找既有直播庫條目；若無 stream_key 則比對完全相同檔案路徑
    matched_key: Optional[str] = None
    for k, rec in external_records.items():
        if not isinstance(rec, dict):
            continue
        rec_sk = str(rec.get("stream_key") or "").strip()
        if not rec_sk and rec.get("source_url"):
            rec_sk = compute_stream_key(str(rec.get("source_url")), recorded_at=float(rec.get("added_at") or now_ts))
        if stream_key and rec_sk == stream_key:
            matched_key = str(k)
            break
        existing_vp = str(rec.get("video_path") or "").strip()
        if existing_vp and _norm_file_key(Path(existing_vp)) == norm_path:
            matched_key = str(k)
            break
        existing_segs = rec.get("segments")
        if isinstance(existing_segs, list) and any(
            isinstance(s, Mapping) and str(s.get("path") or "").strip() and _norm_file_key(Path(str(s["path"]))) == norm_path
            for s in existing_segs
        ):
            matched_key = str(k)
            break

    if matched_key is not None:
        rec = external_records[matched_key]
        segs = normalize_vod_segments(rec.get("segments"))
        # 舊版單檔條目尚未建立 segments 清單時，先把原本的 video_path 補進第一筆
        orig_vp = str(rec.get("video_path") or "").strip()
        if not segs and orig_vp:
            orig_p = Path(orig_vp)
            orig_dur = get_video_duration(orig_p) if orig_p.is_file() else 0.0
            segs.append({
                "path": orig_vp,
                "kind": "live_record",
                "recorded_at": float(rec.get("added_at") or now_ts),
                "duration_sec": float(orig_dur or 0.0),
                "start_sec": None,
                "end_sec": None,
                "label": "",
            })
        if not any(_norm_file_key(Path(s["path"])) == norm_path for s in segs):
            segs.append(new_seg)
        rec["segments"] = normalize_vod_segments(segs)
        if stream_key and not rec.get("stream_key"):
            rec["stream_key"] = stream_key
        if source_url and not rec.get("source_url"):
            rec["source_url"] = str(source_url).strip()
        if not str(rec.get("custom_title") or "").strip() and title.strip():
            rec["custom_title"] = title.strip()
        if not str(rec.get("custom_uploader") or "").strip() and uploader.strip():
            rec["custom_uploader"] = uploader.strip()
        if kind in ("merged", "vod_download") or not str(rec.get("video_path") or "").strip():
            rec["video_path"] = str(resolved)
        rec["added_at"] = max(float(rec.get("added_at") or 0.0), now_ts)
        return matched_key, False, len(rec["segments"])

    # 2. 建立全新直播庫主條目
    clean_title = (title or "").strip() or resolved.stem
    safe_stem = re.sub(r"[^A-Za-z0-9_一-鿿-]+", "_", clean_title).strip("_.-")[:60] or "直播錄影"
    key_seed = stream_key or norm_path
    digest = hashlib.sha256(key_seed.encode("utf-8", errors="ignore")).hexdigest()[:10]
    key = f"ext_{digest}_{safe_stem}"
    suffix = 2
    while key in external_records:
        key = f"ext_{digest}_{safe_stem}_{suffix}"
        suffix += 1

    external_records[key] = {
        "video_path": str(resolved),
        "custom_title": clean_title,
        "custom_uploader": (uploader or "").strip(),
        "note": "",
        "added_at": now_ts,
        "stream_key": stream_key,
        "source_url": str(source_url or "").strip(),
        "segments": [new_seg],
    }
    return key, True, 1


def merge_vod_segments_lossless(
    segment_paths: Sequence[Path],
    output_path: Path,
    log: Optional[Callable[[str], None]] = None,
) -> Path:
    """
    透過 FFmpeg concat demuxer + `-c copy` 無損合併同場直播的多段錄影為單一完整檔（零黑窗）。
    """
    valid_paths = [Path(p) for p in segment_paths if Path(p).is_file()]
    if len(valid_paths) < 2:
        raise ValueError(tr_log("至少需要 2 個存在的分段檔案才能執行無損合併。"))
    out_key = _norm_file_key(output_path)
    if any(_norm_file_key(p) == out_key for p in valid_paths):
        raise ValueError(tr_log("輸出路徑不可與任一來源分段相同，避免就地覆寫原始錄影檔。"))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_list: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", prefix="vtpulse_concat_", encoding="utf-8", delete=False
        ) as f:
            for p in valid_paths:
                escaped = str(p.resolve()).replace("'", "'\\''")
                f.write(f"file '{escaped}'\n")
            tmp_list = Path(f.name)

        cmd = [
            get_ffmpeg_bin(),
            "-y",
            "-hide_banner",
            "-loglevel", "error",
            "-xerror",
            "-f", "concat",
            "-safe", "0",
            "-i", str(tmp_list),
            "-c", "copy",
        ]
        if output_path.suffix.lower() in (".mp4", ".m4v", ".mov"):
            cmd.extend(["-movflags", "+faststart"])
        cmd.append(str(output_path))
        if log:
            log(tr_log(f"[無損合併] 開始以 FFmpeg concat (-c copy) 合併 {len(valid_paths)} 個分段 → {output_path.name}"))
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            **_no_win_popen_kwargs(),
        )
        if proc.returncode != 0 or not output_path.is_file() or output_path.stat().st_size <= 0:
            try:
                if output_path.exists():
                    output_path.unlink()
            except OSError:
                pass
            err = (proc.stderr or "").strip() or f"FFmpeg 回傳代碼 {proc.returncode}"
            raise RuntimeError(tr_log(f"FFmpeg 無損合併失敗（可能分段編碼參數不一致或檔案損毀）：{err}"))
        if log:
            log(tr_log(f"[無損合併] 完成：{output_path}"))
        return output_path
    finally:
        if tmp_list is not None and tmp_list.exists():
            try:
                tmp_list.unlink()
            except OSError:
                pass


def probe_audio_tracks(media_path: Path) -> List[dict[str, Any]]:
    """
    透過 ffprobe 偵測影片／音訊內的所有音訊串流（支援 OBS 多音軌 .mkv / .mp4 / .mka）。
    回傳清單每筆包含：
      - audio_idx: 0-based 音軌序號（供 FFmpeg -map 0:a:<audio_idx>）
      - stream_index: 容器內實際串流編號
      - codec: 編碼名稱（如 aac / opus / flac / pcm_s16le）
      - channels: 聲道數
      - sample_rate: 取樣率
      - language: 語系代碼
      - title: 軌道標題（如 Mic / Game / Discord）
      - label: 給下拉選單顯示的台灣繁體中文標籤（如「音軌 2（Mic / AAC 2ch）」）
    """
    p = Path(media_path)
    if not p.is_file():
        return []
    cmd = [
        get_ffprobe_bin(),
        "-v", "quiet",
        "-print_format", "json",
        "-show_streams",
        "-select_streams", "a",
        str(p),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            **_no_win_popen_kwargs(),
        )
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return []
        data = json.loads(proc.stdout)
        streams = data.get("streams") or []
    except Exception:
        return []

    tracks: List[dict[str, Any]] = []
    for a_idx, st in enumerate(streams):
        if not isinstance(st, dict):
            continue
        tags = st.get("tags") or {}
        if not isinstance(tags, dict):
            tags = {}
        codec = str(st.get("codec_name") or "").strip().lower()
        codec_disp = codec.upper() if codec else "AUDIO"
        try:
            channels = int(st.get("channels") or 0)
        except (TypeError, ValueError):
            channels = 0
        ch_disp = f"{channels}ch" if channels > 0 else ""
        sr = str(st.get("sample_rate") or "").strip()
        lang = str(tags.get("language") or tags.get("LANGUAGE") or "").strip()
        if lang.lower() in ("und", "unknown"):
            lang = ""
        title = str(tags.get("title") or tags.get("TITLE") or tags.get("handler_name") or "").strip()
        if title.lower() in ("soundhandler", "audiohandler"):
            title = ""
        disp_parts: List[str] = []
        if title:
            disp_parts.append(title)
        elif a_idx == 0:
            disp_parts.append("預設")
        if lang:
            disp_parts.append(lang)
        tech = " ".join(x for x in (codec_disp, ch_disp) if x)
        if tech:
            disp_parts.append(tech)
        detail = " / ".join(disp_parts)
        label = f"音軌 {a_idx + 1}（{detail}）" if detail else f"音軌 {a_idx + 1}"
        tracks.append({
            "audio_idx": a_idx,
            "stream_index": int(st.get("index", a_idx)),
            "codec": codec,
            "channels": channels,
            "sample_rate": sr,
            "language": lang,
            "title": title,
            "label": label,
        })
    return tracks


def extract_single_audio_track(
    media_path: Path,
    audio_idx: int,
    output_path: Path,
    *,
    sample_rate: int = 44100,
    channels: int = 2,
) -> Path:
    """以 FFmpeg -map 0:a:<audio_idx> 抽出單一指定音軌為無損 WAV（零黑窗），供 AI 拆歌／人聲分離使用。"""
    src = Path(media_path)
    if not src.is_file():
        raise FileNotFoundError(tr_log(f"找不到來源檔案：{src}"))
    dst = Path(output_path)
    if _is_same_file_path(src, dst):
        raise ValueError(tr_log(f"輸出音軌路徑與來源檔案相同（{dst.name}），已攔截以防止覆蓋原檔。"))
    tracks = probe_audio_tracks(src)
    if not tracks:
        raise RuntimeError(tr_log("檔案中未偵測到任何音訊軌道（可能為純畫面無音軌影片或檔案已損毀）。"))
    idx = max(0, int(audio_idx))
    if idx >= len(tracks):
        raise RuntimeError(tr_log(f"指定的音軌 {idx + 1} 不存在（此檔案僅包含 {len(tracks)} 條音訊軌道）。"))
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        get_ffmpeg_bin(),
        "-y",
        "-hide_banner",
        "-loglevel", "error",
        "-i", str(src),
        "-map", f"0:a:{idx}",
        "-vn",
        "-acodec", "pcm_s16le",
        "-ar", str(int(sample_rate)),
        "-ac", str(int(channels)),
        str(dst),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        **_no_win_popen_kwargs(),
    )
    if proc.returncode != 0 or not dst.is_file() or dst.stat().st_size <= 44:
        try:
            if dst.exists():
                dst.unlink()
        except OSError:
            pass
        err = (proc.stderr or "").strip() or f"FFmpeg 回傳代碼 {proc.returncode}"
        raise RuntimeError(tr_log(f"抽取音軌 {idx + 1} 失敗（檔案可能已損毀或編碼異常）：{err}"))
    return dst


_CODEC_TO_COPY_EXT: dict[str, str] = {
    "aac": ".m4a",
    "opus": ".opus",
    "vorbis": ".ogg",
    "mp3": ".mp3",
    "flac": ".flac",
    "alac": ".m4a",
    "ac3": ".ac3",
    "eac3": ".eac3",
    "pcm_s16le": ".wav",
    "pcm_s24le": ".wav",
    "pcm_s32le": ".wav",
    "pcm_f32le": ".wav",
}


def extract_all_audio_tracks(
    media_path: Path,
    output_dir: Path,
    *,
    output_format: str = "COPY",
    tracks: Optional[Sequence[Mapping[str, Any]]] = None,
    log: Optional[Callable[[str], None]] = None,
) -> List[Path]:
    """
    一鍵無損抽出檔案內全部音軌（支援 COPY 原編碼無損封裝、FLAC、WAV、MP3），
    檔名自動加上 `_track01`、`_track02` 與軌道標籤，方便直接匯入 DaVinci Resolve 後製。
    """
    src = Path(media_path)
    if not src.is_file():
        raise FileNotFoundError(tr_log(f"找不到來源檔案：{src}"))
    track_list = list(tracks) if tracks is not None else probe_audio_tracks(src)
    if not track_list:
        raise RuntimeError(tr_log("檔案中未偵測到任何音訊軌道。"))

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    fmt = (output_format or "COPY").strip().upper()
    base_stem = sanitize_filename(src.stem)
    exported: List[Path] = []

    for tr in track_list:
        a_idx = int(tr.get("audio_idx", 0))
        codec = str(tr.get("codec") or "").strip().lower()
        raw_title = str(tr.get("title") or "").strip()
        title_tag = f"_{sanitize_filename(raw_title)[:28]}" if raw_title else ""

        if fmt == "FLAC":
            ext = ".flac"
            codec_args = ["-c:a", "flac"]
        elif fmt == "WAV":
            ext = ".wav"
            codec_args = ["-c:a", "pcm_s24le"]
        elif fmt == "MP3":
            ext = ".mp3"
            codec_args = ["-c:a", "libmp3lame", "-q:a", "2"]
        else:
            # 預設同編碼無損封裝（-c:a copy），未知編碼安全改用 .mka 容器
            ext = _CODEC_TO_COPY_EXT.get(codec, ".mka")
            codec_args = ["-c:a", "copy"]

        out_path = out_dir / f"{base_stem}_track{a_idx + 1:02d}{title_tag}{ext}"
        cmd = [
            get_ffmpeg_bin(),
            "-y",
            "-hide_banner",
            "-loglevel", "error",
            "-i", str(src),
            "-map", f"0:a:{a_idx}",
            "-vn",
            "-sn",
            "-dn",
            *codec_args,
            str(out_path),
        ]
        if log:
            log(tr_log(f"[無損分軌] 正在匯出音軌 {a_idx + 1}/{len(track_list)} → {out_path.name}"))
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            **_no_win_popen_kwargs(),
        )
        if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size <= 0:
            try:
                if out_path.exists():
                    out_path.unlink()
            except OSError:
                pass
            err = (proc.stderr or "").strip() or f"FFmpeg 回傳代碼 {proc.returncode}"
            raise RuntimeError(tr_log(f"匯出音軌 {a_idx + 1} 失敗（檔案可能已損毀或編碼異常）：{err}"))
        exported.append(out_path)

    if log:
        log(tr_log(f"[無損分軌] 完成：共匯出 {len(exported)} 條獨立音軌至 {out_dir}"))
    return exported


def find_source_vod_for_clip(clip_path: Path, downloads_dir: Path) -> Optional[Path]:
    """依既有 Clip 所屬的直播資料夾名稱，自動在 downloads/ 尋找對應的原始直播影片"""
    folder_name = clip_path.parent.name
    if not folder_name or not downloads_dir.is_dir():
        return None
    cand_dir = downloads_dir / folder_name
    if cand_dir.is_dir():
        mp4 = next(cand_dir.glob("*.mp4"), None)
        if mp4 and mp4.is_file():
            return mp4
    return None

def has_unmerged_recording_files(folder: Path) -> bool:
    """偵測只有分軌或續傳暫存、尚無有效完整影片的資料夾。"""
    from bot import _probe_has_valid_media_streams

    try:
        files = [p for p in folder.iterdir() if p.is_file()]
    except OSError:
        return False
    track_re = re.compile(r"\.f\d+\.", re.IGNORECASE)
    temporary = any(
        p.name.lower().endswith((".part", ".ytdl")) or track_re.search(p.name)
        for p in files
    )
    separate_audio = any(p.suffix.lower() in (".m4a", ".aac", ".opus", ".mp3", ".wav") for p in files)
    temporary = temporary or separate_audio
    if not temporary:
        return False
    for p in files:
        if p.suffix.lower() not in (".mkv", ".mp4", ".webm", ".ts") or track_re.search(p.name):
            continue
        try:
            if (p.stat().st_size > 512 * 1024 and _probe_has_valid_media_streams(p)
                    and (not separate_audio or probe_audio_tracks(p))):
                return False
        except OSError:
            continue
    return True


def _collect_candidate_clip_dirs(
    clips_base_dir: Path,
    downloads_dir: Path,
    *,
    folder_names: Sequence[str] = (),
    media_paths: Sequence[Path] = (),
    titles: Sequence[str] = (),
    foreign_dl_names_cf: Optional[set[str]] = None,
) -> List[Path]:
    """
    依同一場直播的所有關聯資料夾名、分段／影片檔所在 downloads 子目錄與主檔名（含 Step 2 同套
    sanitize_download_title() 轉換結果），彙整所有屬於該場的 clips/ 候選子資料夾並依序去重。
    """
    try:
        dl_root_resolved = downloads_dir.resolve()
    except OSError:
        dl_root_resolved = downloads_dir
    try:
        cb_root_resolved = clips_base_dir.resolve()
    except OSError:
        cb_root_resolved = clips_base_dir

    out: List[Path] = []
    seen: set[str] = set()
    foreign_cf = foreign_dl_names_cf or set()

    def _add_dir_name(raw_name: str, *, allow_foreign_dl: bool = True) -> None:
        s = str(raw_name or "").replace("\x00", "").strip()
        if not s or s in (".", ".."):
            return
        variants: List[str] = []
        if "/" not in s and "\\" not in s:
            variants.append(s)
        safe = sanitize_download_title(s).replace("\x00", "").strip()
        if safe and safe not in variants and "/" not in safe and "\\" not in safe:
            variants.append(safe)
        for name in variants:
            if not allow_foreign_dl and name.casefold() in foreign_cf:
                continue
            cand = clips_base_dir / name
            try:
                cand_res = cand.resolve()
                if cand_res == cb_root_resolved or cand_res.parent != cb_root_resolved:
                    continue
                ck = os.path.normcase(str(cand_res)).casefold()
            except (OSError, RuntimeError, ValueError):
                continue
            if ck not in seen:
                seen.add(ck)
                out.append(cand)

    for fn in folder_names:
        _add_dir_name(fn, allow_foreign_dl=True)

    for mp in media_paths:
        if mp is None:
            continue
        try:
            mp_parent_res = mp.parent.resolve()
            if mp_parent_res.parent == dl_root_resolved and mp_parent_res.name:
                _add_dir_name(mp_parent_res.name, allow_foreign_dl=True)
        except (OSError, RuntimeError, ValueError):
            pass
        if mp.stem:
            _add_dir_name(mp.stem, allow_foreign_dl=False)

    for ttl in titles:
        _add_dir_name(ttl, allow_foreign_dl=False)

    return out


def _scan_clips_from_candidate_dirs(
    cand_clip_dirs: Sequence[Path],
    default_clip_dir: Path,
) -> tuple[Path, List[Path], set[str]]:
    """掃描所有候選 clips/ 子資料夾，回傳 (主 clip_dir, 去重排序後的 clip_files, 命中的子目錄名集合)。"""
    clip_files_map: dict[str, Path] = {}
    chosen_clip_dir = default_clip_dir
    chosen_has_mp4 = bool(chosen_clip_dir.is_dir() and any(chosen_clip_dir.glob("*.mp4")))
    claimed_names_cf: set[str] = set()

    for cd in cand_clip_dirs:
        if not cd.is_dir():
            continue
        found_cfs = sorted(cd.glob("*.mp4"))
        if found_cfs:
            claimed_names_cf.add(cd.name.casefold())
            if not chosen_has_mp4:
                chosen_clip_dir = cd
                chosen_has_mp4 = True
            for cf in found_cfs:
                clip_files_map[_norm_file_key(cf)] = cf
        else:
            claimed_names_cf.add(cd.name.casefold())

    return chosen_clip_dir, sorted(clip_files_map.values(), key=lambda p: p.name.casefold()), claimed_names_cf


def scan_local_vod_library(
    downloads_dir: Path,
    clips_base_dir: Path,
    external_records: Optional[Mapping[str, Mapping[str, Any]]] = None,
    entry_overrides: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> List[LocalVodEntry]:
    """
    掃描本機 downloads/ 與 clips/ 目錄，整合所有舊直播與其對應的已切精華清單（依最新修改時間排序）。
    即使原片已刪除但 clips/ 仍有切片，或是已下載原片尚未切片，皆會完整列出。
    """
    dl_folder_names: set[str] = set()
    if downloads_dir.is_dir():
        for d in downloads_dir.iterdir():
            if d.is_dir() and not d.name.startswith("_dl_"):
                dl_folder_names.add(d.name)
    all_dl_names_cf = {n.casefold() for n in dl_folder_names}

    entries: List[LocalVodEntry] = []
    external_records = external_records or {}
    entry_overrides = entry_overrides or {}
    excluded_roots: List[Path] = []
    for sub_name in ("video_downloads", "image_downloads"):
        try:
            excluded_roots.append((downloads_dir.parent / sub_name).resolve())
        except OSError:
            excluded_roots.append(downloads_dir.parent / sub_name)
    excluded_image_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif"}

    def _is_non_live_download_asset(path_obj: Path, rec: Mapping[str, Any]) -> bool:
        if bool(rec.get("explicit_ai_import")):
            return False
        if path_obj.suffix.lower() in excluded_image_exts:
            return True
        # 已由 register_stream_recording_to_library() 明確登記且具 stream_key 的直播側錄／區間紀錄，
        # 即使歷史檔案位於 video_downloads/ 仍放行顯示於本機直播庫；僅排除未登記的一般純下載檔案
        if str(rec.get("stream_key") or "").strip():
            return False
        try:
            rp = path_obj.resolve()
        except OSError:
            rp = path_obj
        for ex_root in excluded_roots:
            try:
                rp.relative_to(ex_root)
                return True
            except ValueError:
                continue
        return False

    external_keys = {str(key) for key in external_records if str(key).strip()}
    external_video_paths: set[str] = set()
    for raw_record in external_records.values():
        if isinstance(raw_record, Mapping):
            cand_paths: List[str] = []
            vp_str = str(raw_record.get("video_path") or "").strip()
            if vp_str:
                cand_paths.append(vp_str)
            raw_segs = raw_record.get("segments")
            if isinstance(raw_segs, list):
                for s_item in raw_segs:
                    if isinstance(s_item, Mapping):
                        sp_str = str(s_item.get("path") or "").strip()
                        if sp_str:
                            cand_paths.append(sp_str)
            for cp_str in cand_paths:
                try:
                    cp_obj = Path(cp_str)
                    if _is_non_live_download_asset(cp_obj, raw_record):
                        continue
                    external_video_paths.add(str(cp_obj.resolve()).lower())
                except OSError:
                    external_video_paths.add(cp_str.lower())

    stale_live_records: List[str] = []
    for folder_name, raw_record in list(external_records.items()):
        if not isinstance(raw_record, Mapping):
            continue
        key = str(folder_name).strip()
        raw_path = str(raw_record.get("video_path") or "").strip()
        if not key:
            continue
        segs = normalize_vod_segments(raw_record.get("segments"))
        stream_key = str(raw_record.get("stream_key") or "").strip()
        explicit_import = bool(raw_record.get("explicit_ai_import"))
        registered_live = bool(stream_key) or any(
            str(seg.get("kind") or "") in ("live_record", "range_clip", "merged") for seg in segs
        )
        if not raw_path and segs:
            raw_path = str(segs[0].get("path") or "").strip()
        if not raw_path:
            continue
        try:
            video_path = Path(raw_path)
        except (TypeError, ValueError, OSError):
            continue
        if _is_non_live_download_asset(video_path, raw_record):
            continue

        clip_dir = clips_base_dir / key
        media_paths_ext: List[Path] = [video_path]
        for seg in segs:
            raw_sp = str(seg.get("path") or "").strip() if isinstance(seg, Mapping) else ""
            if raw_sp:
                media_paths_ext.append(Path(raw_sp))
        ext_title_hint = str(raw_record.get("custom_title") or "").strip()
        cand_clip_dirs = _collect_candidate_clip_dirs(
            clips_base_dir,
            downloads_dir,
            folder_names=[key],
            media_paths=media_paths_ext,
            titles=[ext_title_hint] if ext_title_hint else (),
            foreign_dl_names_cf=all_dl_names_cf - {key.casefold()},
        )
        clip_dir, clip_files, _ = _scan_clips_from_candidate_dirs(cand_clip_dirs, clip_dir)
        if registered_live and not explicit_import:
            existing_segs = []
            for seg in segs:
                try:
                    if Path(str(seg.get("path") or "")).is_file():
                        existing_segs.append(seg)
                except (OSError, ValueError):
                    continue
            if existing_segs != segs:
                segs = existing_segs
                if isinstance(external_records, MutableMapping) and isinstance(raw_record, MutableMapping):
                    raw_record["segments"] = list(segs)

            if not video_path.is_file() and existing_segs:
                video_path = Path(str(existing_segs[0]["path"]))
                if isinstance(external_records, MutableMapping) and isinstance(raw_record, MutableMapping):
                    raw_record["video_path"] = str(video_path)

            marked_dirs = set()
            for candidate in [Path(raw_path)] + [Path(str(seg.get("path") or "")) for seg in segs]:
                try:
                    parent_dir = candidate.parent
                    if parent_dir.is_dir() and (parent_dir / ".vtpulse_live_stream").is_file():
                        marked_dirs.add(str(parent_dir.resolve()).casefold())
                except (OSError, RuntimeError, ValueError):
                    continue
            try:
                key_dir = downloads_dir / key
                if key_dir.is_dir() and (key_dir / ".vtpulse_live_stream").is_file():
                    marked_dirs.add(str(key_dir.resolve()).casefold())
            except (OSError, RuntimeError):
                pass
            if not video_path.is_file() and not existing_segs and not clip_files and not marked_dirs:
                stale_live_records.append(key)
                continue

        parent = video_path.parent
        stem = video_path.stem
        subtitle_path: Optional[Path] = None
        chat_path: Optional[Path] = None
        info_path: Optional[Path] = None
        try:
            subtitle_path = next((parent / f"{stem}{ext}" for ext in (".srt", ".vtt") if (parent / f"{stem}{ext}").is_file()), None)
            chat_path = next((parent / f"{stem}{suffix}" for suffix in (".live_chat.json", ".twitch_chat.jsonl", ".danmaku.xml") if (parent / f"{stem}{suffix}").is_file()), None)
            candidate_info = parent / f"{stem}.info.json"
            info_path = candidate_info if candidate_info.is_file() else None
        except OSError:
            pass
        info_data: dict[str, Any] = {}
        if info_path is not None:
            try:
                loaded = json.loads(info_path.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(loaded, dict):
                    info_data = loaded
            except (OSError, ValueError):
                pass
        title = str(raw_record.get("custom_title") or "").strip() or video_path.stem
        uploader = str(raw_record.get("custom_uploader") or "").strip() or str(
            info_data.get("uploader") or info_data.get("channel") or ""
        ).strip()
        try:
            added_at = float(raw_record.get("added_at") or 0.0)
        except (TypeError, ValueError):
            added_at = 0.0
        if not segs and raw_path:
            if video_path.is_file() or explicit_import:
                segs = [{
                "path": raw_path,
                "kind": "live_record",
                "recorded_at": added_at,
                "duration_sec": 0.0,
                "start_sec": None,
                "end_sec": None,
                "label": "",
                }]
        size_bytes = 0
        mtime = added_at
        if video_path.is_file():
            try:
                stat = video_path.stat()
                size_bytes = stat.st_size
                mtime = max(mtime, stat.st_mtime)
            except OSError:
                pass
        for seg in segs:
            try:
                sp = Path(str(seg.get("path") or ""))
                if sp.is_file():
                    st_s = sp.stat()
                    mtime = max(mtime, st_s.st_mtime)
                    if size_bytes == 0:
                        size_bytes += st_s.st_size
            except OSError:
                pass
        for clip_file in clip_files:
            try:
                mtime = max(mtime, clip_file.stat().st_mtime)
            except OSError:
                pass
        rec_stream_key = stream_key
        rec_source_url = str(raw_record.get("source_url") or "").strip()
        entries.append(
            LocalVodEntry(
                folder_name=key,
                title=title,
                video_path=video_path,
                chat_path=chat_path,
                clip_dir=clip_dir,
                clip_files=clip_files,
                mtime=mtime,
                size_bytes=size_bytes,
                uploader=uploader,
                is_external=True,
                note=str(raw_record.get("note") or ""),
                subtitle_path=subtitle_path,
                info_path=info_path,
                stream_key=rec_stream_key,
                source_url=rec_source_url,
                segments=segs,
            )
        )

    if stale_live_records and isinstance(external_records, MutableMapping):
        for stale_key in stale_live_records:
            external_records.pop(stale_key, None)
    external_keys = {str(key) for key in external_records if str(key).strip()}

    for fname in dl_folder_names:
        if fname in external_keys:
            continue
        dl_dir = downloads_dir / fname
        clip_dir = clips_base_dir / fname

        video_path: Optional[Path] = None
        chat_path: Optional[Path] = None
        title = fname
        uploader = ""
        note = ""
        mtime = 0.0
        size_bytes = 0

        video_files: List[Path] = []
        if dl_dir.is_dir():
            video_files = sorted(
                p for p in dl_dir.iterdir()
                if p.is_file() and p.suffix.lower() in (".mp4", ".mkv", ".ts", ".mov", ".webm", ".flv", ".m4v")
            )
            audio_files = sorted(
                p for p in dl_dir.iterdir()
                if p.is_file() and p.suffix.lower() in (".mp3", ".m4a", ".wav", ".opus")
            )
            # 僅當該資料夾內「所有」影片皆已登記於 external_video_paths 時才略過；
            # 若同資料夾同時存在已登記側錄檔與新下載完整原片，必須保留以便後續歸併為同一卡片的雙分段。
            if video_files:
                all_in_ext = True
                for vf in video_files:
                    try:
                        rv = str(vf.resolve()).lower()
                    except OSError:
                        rv = str(vf).lower()
                    if rv not in external_video_paths:
                        all_in_ext = False
                        break
                if all_in_ext:
                    continue
                # 優先選完整 .mp4 作為主影片，其餘（如側錄 .mkv）全數保留於 segments
                mp4_primary = next((vf for vf in video_files if vf.suffix.lower() == ".mp4" and "_live_" not in vf.stem.lower()), None)
                media_file = mp4_primary or video_files[0]
            else:
                media_file = audio_files[0] if audio_files else None
                if media_file:
                    try:
                        resolved_media = str(media_file.resolve()).lower()
                    except OSError:
                        resolved_media = str(media_file).lower()
                    if resolved_media in external_video_paths:
                        continue
            if media_file:
                video_path = media_file
                try:
                    st = video_path.stat()
                    mtime = max(mtime, st.st_mtime)
                    size_bytes = st.st_size
                except OSError:
                    pass
            for pat in ("*.live_chat.json", "*.twitch_chat.jsonl", "*.danmaku.xml", "*.xml"):
                found_chat = next(dl_dir.glob(pat), None)
                if found_chat and found_chat.is_file():
                    chat_path = found_chat
                    break
            info_path = next(dl_dir.glob("*.info.json"), None)
            disk_source_url = ""
            disk_stream_key = ""
            if info_path and info_path.is_file():
                try:
                    info_data = json.loads(info_path.read_text(encoding="utf-8", errors="ignore"))
                    if isinstance(info_data, dict):
                        if str(info_data.get("title", "")).strip():
                            title = str(info_data["title"]).strip()
                        uploader = str(info_data.get("uploader") or info_data.get("channel") or "").strip()
                        disk_source_url = str(
                            info_data.get("webpage_url") or info_data.get("original_url") or ""
                        ).strip()
                        if disk_source_url:
                            disk_stream_key = compute_stream_key(disk_source_url, recorded_at=mtime or None)
                except Exception:
                    pass
        else:
            info_path = None
            disk_source_url = ""
            disk_stream_key = ""

        override = entry_overrides.get(fname, {})
        if isinstance(override, Mapping):
            title = str(override.get("custom_title") or title)
            uploader = str(override.get("custom_uploader") or uploader)
            note = str(override.get("note") or "")

        disk_media_paths = list(video_files) if video_files else ([video_path] if video_path is not None else [])
        disk_cand_clip_dirs = _collect_candidate_clip_dirs(
            clips_base_dir,
            downloads_dir,
            folder_names=[fname],
            media_paths=disk_media_paths,
            titles=[title] if title and title != fname else (),
            foreign_dl_names_cf=all_dl_names_cf - {fname.casefold()},
        )
        clip_dir, clip_files, _ = _scan_clips_from_candidate_dirs(disk_cand_clip_dirs, clip_dir)
        for cf in clip_files:
            try:
                mtime = max(mtime, cf.stat().st_mtime)
            except OSError:
                pass

        # 若既沒有原片也沒有任何切片，則不顯示空資料夾
        if video_path is None and not clip_files:
            continue

        disk_segs: List[dict[str, Any]] = []
        has_live_marker = bool(dl_dir.is_dir() and (dl_dir / ".vtpulse_live_stream").is_file())
        if video_files:
            for vf in video_files:
                if not vf.is_file():
                    continue
                try:
                    vf_mt = vf.stat().st_mtime
                except OSError:
                    vf_mt = mtime
                is_live_seg = (
                    ("_live_" in vf.stem.lower())
                    or (vf.suffix.lower() in (".mkv", ".ts"))
                    or (has_live_marker and vf.suffix.lower() != ".mp4")
                )
                disk_segs.append({
                    "path": str(vf),
                    "kind": "live_record" if is_live_seg else "vod_download",
                    "recorded_at": vf_mt,
                    "duration_sec": 0.0,
                    "start_sec": None,
                    "end_sec": None,
                    "label": "",
                })
        elif video_path is not None and video_path.is_file():
            disk_segs = [{
                "path": str(video_path),
                "kind": "vod_download",
                "recorded_at": mtime,
                "duration_sec": 0.0,
                "start_sec": None,
                "end_sec": None,
                "label": "",
            }]

        entries.append(
            LocalVodEntry(
                folder_name=fname,
                title=title,
                video_path=video_path,
                chat_path=chat_path,
                clip_dir=clip_dir,
                clip_files=clip_files,
                mtime=mtime,
                size_bytes=size_bytes,
                uploader=uploader,
                note=note,
                info_path=info_path,
                stream_key=disk_stream_key,
                source_url=disk_source_url,
                segments=disk_segs,
            )
        )

    entries = _merge_duplicate_vod_entries(entries, downloads_dir=downloads_dir)

    # 合併後二次聚合掃描：確保同場 stream_key 歸併後所有關聯資料夾名、分段主檔名與 sanitize 名稱的切片完整收錄
    claimed_clip_dirs_cf: set[str] = set()
    for ent in entries:
        ent_media: List[Path] = []
        if ent.video_path is not None:
            ent_media.append(ent.video_path)
        for seg in (ent.segments or []):
            if isinstance(seg, Mapping):
                raw_sp = str(seg.get("path") or "").strip()
                if raw_sp:
                    ent_media.append(Path(raw_sp))
        ent_dl_names: set[str] = {ent.folder_name.casefold()}
        for mp in ent_media:
            try:
                if mp.parent.resolve().parent == downloads_dir.resolve():
                    ent_dl_names.add(mp.parent.name.casefold())
            except (OSError, RuntimeError, ValueError):
                pass
        post_cands = _collect_candidate_clip_dirs(
            clips_base_dir,
            downloads_dir,
            folder_names=[ent.folder_name, ent.clip_dir.name] if ent.clip_dir else [ent.folder_name],
            media_paths=ent_media,
            titles=[ent.title] if ent.title else (),
            foreign_dl_names_cf=all_dl_names_cf - ent_dl_names,
        )
        new_clip_dir, new_clip_files, claimed_now = _scan_clips_from_candidate_dirs(post_cands, ent.clip_dir)
        claimed_clip_dirs_cf.update(claimed_now)
        if ent.clip_files or new_clip_files:
            merged_cf_map: dict[str, Path] = {}
            for cf in list(ent.clip_files or []) + list(new_clip_files):
                merged_cf_map[_norm_file_key(cf)] = cf
                try:
                    if cf.parent.resolve().parent == clips_base_dir.resolve():
                        claimed_clip_dirs_cf.add(cf.parent.name.casefold())
                except (OSError, RuntimeError):
                    pass
            ent.clip_files = sorted(merged_cf_map.values(), key=lambda p: p.name.casefold())
            if not (ent.clip_dir.is_dir() and any(ent.clip_dir.glob("*.mp4"))) and new_clip_dir.is_dir():
                ent.clip_dir = new_clip_dir
            for cf in ent.clip_files:
                try:
                    ent.mtime = max(float(ent.mtime or 0.0), cf.stat().st_mtime)
                except OSError:
                    pass

    # 最後補收「原片已刪、僅剩 clips/ 切片」且未被任何場次認領的歷史切片資料夾
    if clips_base_dir.is_dir():
        for cd in sorted(clips_base_dir.iterdir(), key=lambda p: p.name.casefold()):
            if not cd.is_dir() or cd.name.startswith("ext_"):
                continue
            cname = cd.name
            if cname in external_keys or cname.casefold() in claimed_clip_dirs_cf or cname.casefold() in all_dl_names_cf:
                continue
            orphan_clips = sorted(cd.glob("*.mp4"))
            if not orphan_clips:
                continue
            o_mtime = 0.0
            for cf in orphan_clips:
                try:
                    o_mtime = max(o_mtime, cf.stat().st_mtime)
                except OSError:
                    pass
            override = entry_overrides.get(cname, {})
            o_title = str(override.get("custom_title") or cname) if isinstance(override, Mapping) else cname
            o_uploader = str(override.get("custom_uploader") or "") if isinstance(override, Mapping) else ""
            o_note = str(override.get("note") or "") if isinstance(override, Mapping) else ""
            entries.append(
                LocalVodEntry(
                    folder_name=cname,
                    title=o_title,
                    video_path=None,
                    chat_path=None,
                    clip_dir=cd,
                    clip_files=orphan_clips,
                    mtime=o_mtime,
                    size_bytes=0,
                    uploader=o_uploader,
                    note=o_note,
                    info_path=None,
                    stream_key="",
                    source_url="",
                    segments=[],
                )
            )

    entries.sort(key=lambda e: e.mtime, reverse=True)
    return entries


def _entry_media_file_keys(entry: LocalVodEntry) -> set[str]:
    keys: set[str] = set()
    if entry.video_path is not None:
        keys.add(_norm_file_key(entry.video_path))
    for seg in entry.segments or []:
        if isinstance(seg, Mapping):
            raw_p = str(seg.get("path") or "").strip()
            if raw_p:
                keys.add(_norm_file_key(Path(raw_p)))
    return keys


def _entry_live_marker_digests(entry: LocalVodEntry, downloads_dir: Path) -> set[str]:
    digests: set[str] = set()
    if entry.stream_key:
        digests.add(hashlib.sha256(entry.stream_key.strip().encode("utf-8", errors="ignore")).hexdigest()[:16])
    cand_dirs: List[Path] = []
    if entry.folder_name:
        cand_dirs.append(downloads_dir / entry.folder_name)
    if entry.video_path is not None:
        cand_dirs.append(entry.video_path.parent)
    for seg in entry.segments or []:
        if isinstance(seg, Mapping) and str(seg.get("path") or "").strip():
            cand_dirs.append(Path(str(seg["path"])).parent)
    for d in cand_dirs:
        try:
            marker = d / ".vtpulse_live_stream"
            if marker.is_file():
                val = marker.read_text(encoding="ascii", errors="ignore").strip()
                if val:
                    digests.add(val)
        except OSError:
            continue
    return digests


def _merge_two_vod_entries(base: LocalVodEntry, other: LocalVodEntry) -> LocalVodEntry:
    """將同場直播的兩筆 LocalVodEntry 安全合併為單一卡片，保留所有分段、原片、彈幕與切片。"""
    merged_clips_map: dict[str, Path] = {}
    for cf in list(base.clip_files or []) + list(other.clip_files or []):
        merged_clips_map[_norm_file_key(cf)] = cf
    merged_clips = sorted(merged_clips_map.values(), key=lambda p: p.name.casefold())

    raw_segs: List[dict[str, Any]] = []
    for ent in (base, other):
        if ent.segments:
            raw_segs.extend(ent.segments)
        elif ent.video_path is not None and ent.video_path.is_file():
            raw_segs.append({
                "path": str(ent.video_path),
                "kind": "live_record" if ent.is_external else "vod_download",
                "recorded_at": ent.mtime,
                "duration_sec": 0.0,
                "start_sec": None,
                "end_sec": None,
                "label": "",
            })
        if ent.video_path is not None and ent.video_path.is_file():
            vp_key = _norm_file_key(ent.video_path)
            if not any(
                isinstance(s, Mapping) and str(s.get("path") or "").strip() and _norm_file_key(Path(str(s["path"]))) == vp_key
                for s in raw_segs
            ):
                raw_segs.append({
                    "path": str(ent.video_path),
                    "kind": "live_record" if ent.is_external else "vod_download",
                    "recorded_at": ent.mtime,
                    "duration_sec": 0.0,
                    "start_sec": None,
                    "end_sec": None,
                    "label": "",
                })
    merged_segs = normalize_vod_segments(raw_segs)

    base_vp_ok = bool(base.video_path and base.video_path.is_file())
    other_vp_ok = bool(other.video_path and other.video_path.is_file())
    chosen_vp = base.video_path
    if not base_vp_ok and other_vp_ok:
        chosen_vp = other.video_path
    elif base_vp_ok and other_vp_ok and base.video_path is not None and other.video_path is not None:
        # 若另一筆為完整下載的 .mp4（例如一條龍 VOD）而原筆為 .mkv 側錄，優先以完整 .mp4 為主影片，.mkv 完整保留於 segments
        if base.video_path.suffix.lower() == ".mkv" and other.video_path.suffix.lower() == ".mp4":
            chosen_vp = other.video_path

    chosen_clip_dir = base.clip_dir
    if (not base.clip_files and other.clip_files) or (not base.clip_dir.is_dir() and other.clip_dir.is_dir()):
        chosen_clip_dir = other.clip_dir

    chosen_title = base.title
    if (not chosen_title or chosen_title == base.folder_name) and other.title:
        chosen_title = other.title

    return LocalVodEntry(
        folder_name=base.folder_name,
        title=chosen_title,
        video_path=chosen_vp,
        chat_path=base.chat_path if (base.chat_path and base.chat_path.is_file()) else (other.chat_path or base.chat_path),
        clip_dir=chosen_clip_dir,
        clip_files=merged_clips,
        mtime=max(float(base.mtime or 0.0), float(other.mtime or 0.0)),
        size_bytes=max(int(base.size_bytes or 0), int(other.size_bytes or 0)),
        uploader=base.uploader or other.uploader,
        is_external=base.is_external,
        note=base.note or other.note,
        subtitle_path=base.subtitle_path if (base.subtitle_path and base.subtitle_path.is_file()) else (other.subtitle_path or base.subtitle_path),
        info_path=base.info_path if (base.info_path and base.info_path.is_file()) else (other.info_path or base.info_path),
        stream_key=base.stream_key or other.stream_key,
        source_url=base.source_url or other.source_url,
        segments=merged_segs,
    )


def _merge_duplicate_vod_entries(
    entries: List[LocalVodEntry],
    *,
    downloads_dir: Path,
) -> List[LocalVodEntry]:
    """彙整端去重合併：將具備相同正規化 stream_key、重疊實體媒體檔或同側錄標記的重複項目收斂為單一卡片。"""
    merged: List[LocalVodEntry] = []
    stream_key_index: dict[str, int] = {}
    file_key_index: dict[str, int] = {}
    marker_index: dict[str, int] = {}

    def _register_indices(idx: int, ent: LocalVodEntry) -> None:
        sk = str(ent.stream_key or "").strip().casefold()
        if sk:
            stream_key_index[sk] = idx
        for fk in _entry_media_file_keys(ent):
            file_key_index[fk] = idx
        for md in _entry_live_marker_digests(ent, downloads_dir):
            marker_index[md] = idx

    for ent in entries:
        target_idx: Optional[int] = None
        sk = str(ent.stream_key or "").strip().casefold()
        if sk and sk in stream_key_index:
            target_idx = stream_key_index[sk]
        if target_idx is None:
            for fk in _entry_media_file_keys(ent):
                if fk in file_key_index:
                    target_idx = file_key_index[fk]
                    break
        if target_idx is None:
            for md in _entry_live_marker_digests(ent, downloads_dir):
                if md in marker_index:
                    target_idx = marker_index[md]
                    break

        if target_idx is None:
            new_idx = len(merged)
            merged.append(ent)
            _register_indices(new_idx, ent)
        else:
            merged[target_idx] = _merge_two_vod_entries(merged[target_idx], ent)
            _register_indices(target_idx, merged[target_idx])

    return merged

def _hhmmss_to_sec(hhmmss: str) -> int:
    return int(hhmmss[0:2]) * 3600 + int(hhmmss[2:4]) * 60 + int(hhmmss[4:6])

def scan_existing_clips(clip_dir: Path) -> tuple[List[Path], List[tuple[int, int]], int]:
    """
    掃描既有精華資料夾中的 .mp4 檔案，解析已切出的 (起始秒, 結束秒) 時間區間與下一個可用序號。
    回傳：(mp4 檔案清單, 既有時間區間清單, 下一個序號)
    """
    if not clip_dir.is_dir():
        return [], [], 1
    mp4_files = sorted(clip_dir.glob("*.mp4"))
    intervals: List[tuple[int, int]] = []
    max_idx = 0
    for f in mp4_files:
        m = _CLIP_TS_RANGE_RE.match(f.name)
        if m:
            idx = int(m.group(1))
            s_sec = _hhmmss_to_sec(m.group(2))
            e_sec = _hhmmss_to_sec(m.group(3))
            max_idx = max(max_idx, idx)
            if e_sec > s_sec:
                intervals.append((s_sec, e_sec))
        else:
            # 相容舊版檔名格式 01_1234s_...
            m_old = re.match(r"^\s*(\d+)_(\d+)s_", f.name)
            if m_old:
                max_idx = max(max_idx, int(m_old.group(1)))
                s_sec = int(m_old.group(2))
                intervals.append((s_sec, s_sec + 90))
    next_idx = max(max_idx + 1, len(mp4_files) + 1)
    return mp4_files, intervals, next_idx

def filter_new_hotspots(
    clusters: List[HotspotCluster],
    existing_intervals: List[tuple[int, int]],
    margin_sec: int = 15,
) -> tuple[List[HotspotCluster], List[HotspotCluster]]:
    """
    在送交 Whisper 與 Gemini 之前，過濾掉已被既有 clip 涵蓋的熱點，
    讓 AI 專心處理這次新發現的候選片段。
    回傳：(新熱點清單, 被跳過的既有熱點清單)
    """
    if not existing_intervals:
        return list(clusters), []
    new_list: List[HotspotCluster] = []
    skipped_list: List[HotspotCluster] = []
    for c in clusters:
        covered = False
        for s_sec, e_sec in existing_intervals:
            if (s_sec - margin_sec) <= c.peak_sec <= (e_sec + margin_sec):
                covered = True
                break
            if min(c.end_sec, e_sec) - max(c.start_sec, s_sec) >= 0:
                covered = True
                break
        if covered:
            skipped_list.append(c)
        else:
            new_list.append(c)
    return new_list, skipped_list

def is_clip_overlapping_existing(
    clip: HighlightClip,
    existing_intervals: List[tuple[int, int]],
    min_overlap_sec: float = 12.0,
    min_overlap_ratio: float = 0.25,
) -> bool:
    """檢查 Gemini 產出的新片段是否與既有 clip 時間高度重疊"""
    clip_dur = max(1.0, clip.end_time - clip.start_time)
    for s_sec, e_sec in existing_intervals:
        overlap = min(clip.end_time, float(e_sec)) - max(clip.start_time, float(s_sec))
        shorter = min(clip_dur, max(1.0, float(e_sec - s_sec)))
        if overlap >= min_overlap_sec or (overlap > 0 and (overlap / shorter) >= min_overlap_ratio):
            return True
    return False

def delete_existing_clips(mp4_files: List[Path]) -> int:
    """刪除既有資料夾內的舊精華 .mp4，回傳實際刪除數量"""
    deleted = 0
    for f in mp4_files:
        try:
            if f.is_file():
                f.unlink()
                deleted += 1
        except Exception:
            pass
    return deleted

def format_filename_timestamp(sec: float) -> str:
    """將秒數轉為 6 碼 HHMMSS 格式（如 001200），方便快速對照原片起訖時間"""
    total = max(0, int(sec))
    mins, s = divmod(total, 60)
    hrs, m = divmod(mins, 60)
    return f"{hrs:02d}{m:02d}{s:02d}"

_SILENCE_START_RE = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?)")

_SILENCE_END_RE = re.compile(r"silence_end:\s*(-?\d+(?:\.\d+)?)")

def snap_end_to_silence(
    video_path: Path,
    target_end: float,
    video_duration: Optional[float] = None,
    lookback_sec: float = 0.4,
    lookahead_sec: float = 4.5,
    fallback_tail_sec: float = 1.5,
) -> float:
    """
    透過 FFmpeg silencedetect 掃描結尾附近約 5 秒音軌，
    將切尾點自動對齊至主播講完話後的自然停頓氣口，避免把最後一個字切斷。
    """
    scan_start = max(0.0, target_end - lookback_sec)
    scan_end = target_end + lookahead_sec
    if video_duration is not None and video_duration > 0:
        scan_end = min(scan_end, video_duration)
    scan_dur = scan_end - scan_start
    if scan_dur < 0.6:
        return min(target_end + fallback_tail_sec, video_duration) if (video_duration and video_duration > 0) else (target_end + fallback_tail_sec)

    cmd = [
        get_ffmpeg_bin(),
        "-hide_banner",
        "-ss", f"{scan_start:.2f}",
        "-i", str(video_path),
        "-t", f"{scan_dur:.2f}",
        "-vn",
        "-af", "silencedetect=noise=-32dB:d=0.22",
        "-f", "null",
        "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, **_no_win_popen_kwargs())
        stderr = proc.stderr or ""
    except Exception:
        out = target_end + fallback_tail_sec
        return min(out, video_duration) if (video_duration and video_duration > 0) else out

    intervals: List[tuple[float, float]] = []
    cur_start: Optional[float] = None
    for line in stderr.splitlines():
        m_s = _SILENCE_START_RE.search(line)
        if m_s:
            cur_start = scan_start + float(m_s.group(1))
            continue
        m_e = _SILENCE_END_RE.search(line)
        if m_e and cur_start is not None:
            intervals.append((cur_start, scan_start + float(m_e.group(1))))
            cur_start = None
    if cur_start is not None:
        intervals.append((cur_start, scan_end))

    # 挑選 target_end 附近或之後的第一個自然停頓，在停頓開始後留 0.25~0.35 秒餘韻（避免腰斬尾字）
    for s_start, s_end in intervals:
        if s_end >= target_end - 0.1 and s_start <= target_end + lookahead_sec - 0.2:
            mid = (s_start + s_end) / 2.0
            snapped = max(target_end + 0.2, min(s_start + 0.35, mid))
            # 額外補 0.25 秒給 -c copy 音訊封包收尾
            snapped += 0.25
            if video_duration is not None and video_duration > 0:
                snapped = min(snapped, video_duration)
            return round(snapped, 2)

    # 若主播連續講話找不到停頓，則自動多留 fallback_tail_sec 秒緩衝
    fallback_end = target_end + fallback_tail_sec
    if video_duration is not None and video_duration > 0:
        fallback_end = min(fallback_end, video_duration)
    return round(fallback_end, 2)

def build_clip_comment(clip: HighlightClip, ui_language: Optional[str] = None) -> str:
    """組合寫入 MP4 影片註解（Windows 詳細資料／剪輯軟體皆可檢視）的前因與爆點摘要（隨語系輸出）"""
    from models import format_clip_comment_localized
    return format_clip_comment_localized(clip, ui_language=ui_language)

def estimate_clips_output_bytes(
    video_path: Path,
    clips: List[HighlightClip],
    video_duration: Optional[float] = None,
) -> int:
    """依原始影片平均位元率估算切出指定精華清單所需的磁碟空間（bytes）"""
    if not clips:
        return 0
    total_clip_sec = sum(max(5.0, abs(c.end_time - c.start_time) + 6.0) for c in clips)
    try:
        vid_size = video_path.stat().st_size if video_path.is_file() else 0
    except OSError:
        vid_size = 0
    if vid_size > 0 and video_duration and video_duration > 1.0:
        est = int(vid_size * (total_clip_sec / video_duration) * 1.15)
    else:
        est = int(total_clip_sec * 1_000_000)  # 預設約 1 MB/s (~8 Mbps)
    return max(30 * 1024 * 1024, est)

def _is_same_file_path(a: Path, b: Path) -> bool:
    """跨平台判斷兩路徑是否指向同一檔案（含 Windows 大小寫不敏感與符號連結正規化）。"""
    try:
        if os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b))):
            return True
    except OSError:
        pass
    try:
        if os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve())):
            return True
    except OSError:
        pass
    return False


def _extract_ffmpeg_error_line(stderr_text: str, max_len: int = 180) -> str:
    """從 FFmpeg stderr 擷取最關鍵的精簡錯誤行，避免日誌被冗長橫幅洗版。"""
    lines = [ln.strip() for ln in (stderr_text or "").splitlines() if ln.strip()]
    if not lines:
        return "unknown FFmpeg error"
    for ln in reversed(lines):
        low = ln.lower()
        if any(tok in low for tok in ("error", "failed", "invalid", "cannot", "unable", "unsupported", "no capable")):
            return ln[:max_len]
    return lines[-1][:max_len]


def cut_clip_lossless(
    video_path: Path,
    output_dir: Path,
    clip: HighlightClip,
    global_offset_sec: float = 0.0,
    padding_sec: float = 0.0,
    index: int = 1,
    video_duration: Optional[float] = None,
    max_clip_sec: float = 600.0,
    use_silence_snap: bool = True,
    accurate_reencode: bool = False,
    segment_tag: str = "",
    log: Optional[Callable[[str], None]] = None,
    encoder_state: Optional[dict[str, Any]] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
) -> Path:
    """
    使用 FFmpeg `-c copy` 進行無損切片（內建時間碼防呆檢查、句尾氣口對齊與 MP4 註解寫入）。
    - global_offset_sec（總共微調(秒)）：整體起訖時間平移量（正數往後、負數往前）
    - padding_sec（疊算秒數）：起點往前多切、終點往後多切的緩衝秒數
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    final_start, final_end = compute_clip_bounds(
        clip=clip,
        global_offset_sec=global_offset_sec,
        padding_sec=padding_sec,
        video_duration=video_duration,
        max_clip_sec=max_clip_sec,
    )

    # 自動對齊主播講完話後的自然停頓氣口，避免把最後一個字切斷
    if use_silence_snap:
        final_end = snap_end_to_silence(
            video_path=video_path,
            target_end=final_end,
            video_duration=video_duration,
        )
        if final_end - final_start > max_clip_sec:
            final_end = final_start + max_clip_sec

    eff_index = clip.original_index if (clip.original_index is not None and clip.source_clip_path is not None) else index
    export_title = format_clip_export_title(clip)
    safe_title = sanitize_filename(export_title)
    start_ts = format_filename_timestamp(final_start)
    end_ts = format_filename_timestamp(final_end)
    seg_suffix = f"_{sanitize_filename(segment_tag)}" if (segment_tag or "").strip() else ""
    out_path = output_dir / f"{eff_index:02d}_({start_ts}-{end_ts}){safe_title}{seg_suffix}.mp4"
    if _is_same_file_path(video_path, out_path):
        raise ValueError(
            tr_log(f"輸出檔案路徑與來源影片相同（{out_path.name}），已攔截以防止覆蓋原檔。")
        )

    comment_text = build_clip_comment(clip)
    duration = max(1.0, final_end - final_start)
    cpu_x264_args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]

    def _build_cut_cmd(use_accurate: bool, v_enc_args: Sequence[str]) -> List[str]:
        if use_accurate:
            # 雙段 seek：先快速跳到目標前 10 秒，再精準定格，兼顧極速與 0.1 秒級幀精準
            coarse_ss = max(0.0, final_start - 10.0)
            fine_ss = max(0.0, final_start - coarse_ss)
            c = [
                get_ffmpeg_bin(), "-y",
                "-threads", "0",
                "-ss", f"{coarse_ss:.3f}",
                "-i", str(video_path),
                "-ss", f"{fine_ss:.3f}",
                "-t", f"{duration:.3f}",
                "-fps_mode", "cfr",
                *v_enc_args,
                "-af", "aresample=async=1:first_pts=0",
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart",
                "-metadata", f"title={export_title}",
            ]
        else:
            c = [
                get_ffmpeg_bin(), "-y",
                "-ss", f"{final_start:.2f}",
                "-i", str(video_path),
                "-t", f"{duration:.2f}",
                "-c", "copy",
                "-avoid_negative_ts", "make_zero",
                "-movflags", "+faststart",
                "-metadata", f"title={export_title}",
            ]
        if comment_text:
            c.extend([
                "-metadata", f"comment={comment_text}",
                "-metadata", f"description={comment_text}",
            ])
        c.append(str(out_path))
        return c

    enc_name = "copy"
    if accurate_reencode:
        # 精準影格切片：以輸入後精準定格＋硬體加速 H.264 編碼（NVENC/AMF/QSV/VideoToolbox/libx264）消除 GOP 2~5s 偏移
        if encoder_state is not None and encoder_state.get("force_cpu"):
            enc_name = "libx264"
            enc_args = list(cpu_x264_args)
        else:
            from bot import detect_best_h264_encoder

            enc_name, enc_args, _enc_lbl = detect_best_h264_encoder()
        cmd = _build_cut_cmd(True, enc_args)
    else:
        cmd = _build_cut_cmd(False, [])

    def _run_ffmpeg_cut(target_cmd: List[str]) -> tuple[int, str, str]:
        if not (accurate_reencode and progress_cb is not None):
            p_res = subprocess.run(
                target_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                **_no_win_popen_kwargs(),
            )
            return p_res.returncode, p_res.stdout or "", p_res.stderr or ""
        prog_cmd = list(target_cmd[:-1]) + ["-nostats", "-progress", "pipe:1", target_cmd[-1]]
        ff_proc = subprocess.Popen(
            prog_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_no_win_popen_kwargs(),
        )
        stderr_chunks: List[str] = []

        def _drain_stderr() -> None:
            if ff_proc.stderr is None:
                return
            try:
                for sln in ff_proc.stderr:
                    stderr_chunks.append(sln)
            except Exception:
                pass

        t_err = threading.Thread(target=_drain_stderr, daemon=True)
        t_err.start()
        stdout_lines: List[str] = []
        last_pct = -2.0
        try:
            assert ff_proc.stdout is not None
            for raw_ln in ff_proc.stdout:
                ln = raw_ln.strip()
                if not ln:
                    continue
                stdout_lines.append(ln)
                if ln.startswith(("out_time_ms=", "out_time_us=")):
                    val_s = ln.split("=", 1)[1].strip()
                    if val_s.lstrip("-").isdigit():
                        out_sec = max(0.0, int(val_s) / 1_000_000.0)
                        pct = min(99.0, (out_sec / duration) * 100.0)
                        if pct - last_pct >= 2.0:
                            last_pct = pct
                            progress_cb(pct, tr_log(f"精準重編碼中... {pct:.0f}%"))
                elif ln == "progress=end":
                    progress_cb(99.0, tr_log("精準重編碼封裝中..."))
            rc_code = ff_proc.wait(timeout=180)
        except Exception:
            try:
                ff_proc.kill()
            except Exception:
                pass
            raise
        finally:
            t_err.join(timeout=3.0)
            for strm in (ff_proc.stdout, ff_proc.stderr):
                if strm is not None:
                    try:
                        strm.close()
                    except Exception:
                        pass
        return rc_code, "\n".join(stdout_lines), "".join(stderr_chunks)

    rc_main, out_main, err_main = _run_ffmpeg_cut(cmd)
    if rc_main != 0:
        if accurate_reencode and enc_name != "libx264":
            err_tail = _extract_ffmpeg_error_line(err_main)
            if encoder_state is not None:
                encoder_state["force_cpu"] = True
            warn_msg = t("log.ffmpeg_hw_encode_fallback", encoder=enc_name, err=err_tail)
            if log:
                log(warn_msg)
            else:
                import logging

                logging.getLogger("vtpulse").warning("%s", warn_msg)
            try:
                out_path.unlink(missing_ok=True)
            except OSError:
                pass
            retry_cmd = _build_cut_cmd(True, cpu_x264_args)
            rc_retry, out_retry, err_retry = _run_ffmpeg_cut(retry_cmd)
            if rc_retry != 0:
                raise subprocess.CalledProcessError(
                    rc_retry,
                    retry_cmd,
                    output=out_retry,
                    stderr=err_retry,
                )
        else:
            raise subprocess.CalledProcessError(
                rc_main,
                cmd,
                output=out_main,
                stderr=err_main,
            )
    if progress_cb:
        progress_cb(100.0, tr_log("切片完成"))

    # 若為「修改既有 Clip 並覆蓋」且新檔名（起訖時間或標題）與舊檔不同，自動移除舊檔避免重複殘留（嚴禁誤刪來源原片）
    old_path = clip.source_clip_path
    if old_path is not None and old_path.is_file():
        try:
            if not _is_same_file_path(old_path, out_path) and not _is_same_file_path(old_path, video_path):
                old_path.unlink()
        except Exception:
            pass
    clip.source_clip_path = out_path
    clip.original_index = eff_index
    return out_path


def cut_audio_clip_lossless(
    audio_path: Path,
    output_dir: Path,
    clip: HighlightClip,
    global_offset_sec: float = 0.0,
    padding_sec: float = 0.0,
    index: int = 1,
    audio_duration: Optional[float] = None,
    segment_tag: str = "",
) -> Path:
    """依影片切片相同的時間範圍規則，將純音訊精華輸出為 MP3。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    final_start, final_end = compute_clip_bounds(
        clip=clip,
        global_offset_sec=global_offset_sec,
        padding_sec=padding_sec,
        video_duration=audio_duration,
    )
    eff_index = clip.original_index if (clip.original_index is not None and clip.source_clip_path is not None) else index
    seg_suffix = f"_{sanitize_filename(segment_tag)}" if (segment_tag or "").strip() else ""
    out_path = output_dir / (
        f"{eff_index:02d}_({format_filename_timestamp(final_start)}-"
        f"{format_filename_timestamp(final_end)}){sanitize_filename(format_clip_export_title(clip))}{seg_suffix}.mp3"
    )
    if _is_same_file_path(audio_path, out_path):
        raise ValueError(
            tr_log(f"輸出音訊路徑與來源檔案相同（{out_path.name}），已攔截以防止覆蓋原檔。")
        )
    duration = max(0.5, final_end - final_start)
    cmd = [
        get_ffmpeg_bin(), "-y", "-ss", f"{final_start:.3f}", "-i", str(audio_path),
        "-t", f"{duration:.3f}", "-vn", "-c:a", "libmp3lame", "-q:a", "2",
        "-metadata", f"title={format_clip_export_title(clip)}",
        "-metadata", f"comment={build_clip_comment(clip)}", str(out_path),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180, **_no_win_popen_kwargs())
    old_path = clip.source_clip_path
    if old_path is not None and old_path.is_file():
        try:
            if not _is_same_file_path(old_path, out_path) and not _is_same_file_path(old_path, audio_path):
                old_path.unlink()
        except OSError:
            pass
    clip.source_clip_path = out_path
    clip.original_index = eff_index
    return out_path

def extract_waveform_peaks(
    video_path: Path,
    start_sec: float,
    duration_sec: float,
    num_bars: int = 220,
) -> List[float]:
    """透過 FFmpeg 快速抽取局部音軌 4kHz PCM 振幅，回傳 0.0~1.0 正規化波形柱狀值"""
    if duration_sec <= 0.1 or num_bars <= 0:
        return []
    sample_rate = 4000
    ffmpeg_bin = get_ffmpeg_bin() or "ffmpeg"
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel", "error",
        "-ss", f"{max(0.0, start_sec):.2f}",
        "-i", str(video_path),
        "-t", f"{duration_sec:.2f}",
        "-vn",
        "-ac", "1",
        "-ar", str(sample_rate),
        "-f", "s16le",
        "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=20, **_no_win_popen_kwargs())
        raw = proc.stdout or b""
    except Exception as exc:
        import logging

        logging.getLogger("vtpulse").warning("[波形預覽] FFmpeg 抽取音訊波形失敗（%s）：%s", video_path.name, exc)
        return []

    total_samples = len(raw) // 2
    if total_samples < num_bars:
        return [0.0] * num_bars

    try:
        import rust_core as _rc  # type: ignore[import-not-found]
        if hasattr(_rc, "compute_pcm_waveform_peaks"):
            rs_peaks = _rc.compute_pcm_waveform_peaks(raw, num_bars, True)
            if rs_peaks:
                return list(rs_peaks)
    except Exception:
        pass

    samples_per_bar = max(1, total_samples // num_bars)
    bytes_per_bar = samples_per_bar * 2
    peaks: List[float] = []
    max_rms = 1
    for i in range(num_bars):
        chunk = raw[i * bytes_per_bar : (i + 1) * bytes_per_bar]
        rms = compute_pcm16_rms(chunk) if len(chunk) >= 2 else 0
        peaks.append(float(rms))
        if rms > max_rms:
            max_rms = rms
    return [min(1.0, v / max_rms) for v in peaks]

def compute_pcm16_rms(chunk: bytes, *, use_numpy: bool = True) -> int:
    """計算 16-bit signed little-endian PCM 片段之 RMS 能量（與 audioop.rms(chunk, 2) 等價，相容 Python 3.13+）。"""
    if not chunk:
        return 0
    usable = len(chunk) - (len(chunk) % 2)
    if usable < 2:
        return 0
    view = memoryview(chunk)[:usable]
    if use_numpy:
        try:
            import numpy as np

            samples = np.frombuffer(view, dtype="<i2").astype(np.float64, copy=False)
            if samples.size == 0:
                return 0
            return int(math.sqrt(float(np.mean(samples * samples))))
        except Exception:
            pass
    arr = array.array("h")
    arr.frombytes(view)
    if sys.byteorder != "little":
        arr.byteswap()
    if not arr:
        return 0
    total_sq = sum(s * s for s in arr)
    return int(math.sqrt(total_sq / len(arr)))


def _no_win_popen_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}

def _find_ffplay_bin() -> Optional[str]:
    p = shutil.which("ffplay")
    if p:
        return p
    ff = get_ffmpeg_bin()
    if ff and Path(ff).is_file():
        cand = Path(ff).with_name("ffplay.exe" if os.name == "nt" else "ffplay")
        if cand.is_file():
            return str(cand)
    return None

def grab_video_frame_ppm(video_path: Path, sec: float, width: int = 520, height: int = 292) -> Optional[bytes]:
    """透過 FFmpeg 快速擷取指定時間點單幀 PPM 畫面（免裝 Pillow／OpenCV，直接供 tk.PhotoImage 顯示）"""
    if not video_path.is_file():
        return None
    cmd = [
        get_ffmpeg_bin(),
        "-y", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-ss", f"{max(0.0, sec):.3f}",
        "-i", str(video_path),
        "-vframes", "1", "-an", "-sn",
        "-vf", f"scale=w={max(160, width)}:h={max(90, height)}:force_original_aspect_ratio=decrease",
        "-f", "image2pipe", "-vcodec", "ppm", "-",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=8, **_no_win_popen_kwargs())
        if proc.returncode == 0 and proc.stdout and proc.stdout.startswith(b"P6"):
            return proc.stdout
    except Exception:
        pass
    return None


_LIB_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|;,)\]]+")
_LIB_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|;,)\]]+")
_LIB_UNIX_HOME_RE = re.compile(r"(?i)(/(?:Users|home)/[^\s\"'<>|;,)\]]+)")
_LIB_RANGE_NAME_RE = re.compile(r"(?:\[\d{1,2}-\d{2}-\d{2}|_range_)", re.IGNORECASE)


def _clean_library_text(value: Any, max_len: int) -> str:
    """移除控制字元、遮罩任何意外夾帶的本機實體路徑，並截斷長度。"""
    if value is None:
        return ""
    s = "".join(ch for ch in str(value) if ord(ch) >= 32 and ord(ch) != 127)
    s = _LIB_WIN_PATH_RE.sub("", s)
    s = _LIB_UNC_PATH_RE.sub("", s)
    s = _LIB_UNIX_HOME_RE.sub("", s)
    return s.strip()[:max_len]


def _clean_library_public_url(value: Any, max_len: int = 300) -> str:
    """僅保留合法公開 http/https 網址（移除控制字元與截斷），非 HTTP 網址回傳空字串。"""
    s = "".join(ch for ch in str(value or "") if ord(ch) >= 32 and ord(ch) != 127).strip()
    if not s:
        return ""
    low = s.lower()
    if not (low.startswith("http://") or low.startswith("https://")):
        return ""
    return s[:max_len]


def _format_library_date(mtime: float) -> str:
    try:
        ts = float(mtime)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(ts) or ts <= 0.0:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return ""


def _infer_entry_kind(entry: LocalVodEntry) -> str:
    segs = entry.segments if isinstance(entry.segments, list) else []
    has_live = False
    has_range = False
    for seg in segs:
        if not isinstance(seg, Mapping):
            continue
        k = str(seg.get("kind") or "").strip().lower()
        if k == "live_record":
            has_live = True
        elif k == "range_clip":
            has_range = True
        sp = str(seg.get("path") or "").lower()
        if "_live_" in sp:
            has_live = True
    if not has_live and entry.video_path is not None:
        if "_live_" in entry.video_path.name.lower():
            has_live = True
        elif _LIB_RANGE_NAME_RE.search(entry.video_path.name):
            has_range = True
    if has_live:
        return "live_recording"
    if has_range:
        return "range"
    if entry.is_external:
        return "external"
    return "vod"


def collect_library_summary(
    downloads_dir: Path,
    clips_base_dir: Path,
    *,
    external_records: Optional[Mapping[str, Mapping[str, Any]]] = None,
    entry_overrides: Optional[Mapping[str, Mapping[str, Any]]] = None,
    download_history_path: Optional[Path] = None,
    query: str = "",
    limit: int = 50,
) -> dict[str, Any]:
    """
    唯讀彙整本機直播庫索引與 cache/download_history.json 的已下載／已側錄場次：
    - 依 stream_key／來源網址／檔案路徑去重，並依最新時間由新到舊排序。
    - 嚴格只回傳白名單摘要欄位，絕不回傳任何本機實體硬碟路徑。
    """
    try:
        eff_limit = int(limit)
    except (TypeError, ValueError):
        eff_limit = 50
    eff_limit = max(1, min(eff_limit, 200))

    clean_query = _clean_library_text(query, 200).casefold()
    entries = scan_local_vod_library(
        Path(downloads_dir),
        Path(clips_base_dir),
        external_records=external_records,
        entry_overrides=entry_overrides,
    )

    records: List[tuple[float, dict[str, Any]]] = []
    seen_stream_keys: set[str] = set()
    seen_urls: set[str] = set()
    seen_paths: set[str] = set()

    def _norm_path_internal(raw_p: Any) -> str:
        s = str(raw_p or "").strip()
        if not s:
            return ""
        try:
            return os.path.normcase(str(Path(s).resolve()))
        except OSError:
            return os.path.normcase(s)

    for ent in entries:
        src_url = _clean_library_public_url(ent.source_url, 300)
        skey = _clean_library_text(ent.stream_key, 200)
        if not skey and src_url:
            skey = _clean_library_text(compute_stream_key(src_url), 200)
        title_raw = ent.title or ent.folder_name
        title_clean = _clean_library_text(title_raw, 200)
        streamer_clean = _clean_library_text(ent.uploader, 100)
        kind = _infer_entry_kind(ent)
        segs = ent.segments if isinstance(ent.segments, list) else []
        seg_count = len(segs) if segs else (1 if ent.video_path is not None else 0)
        clip_count = len(ent.clip_files) if isinstance(ent.clip_files, list) else 0
        mtime = float(ent.mtime or 0.0)

        if skey:
            seen_stream_keys.add(skey.casefold())
        if src_url:
            seen_urls.add(src_url.casefold())
        if ent.video_path is not None:
            np = _norm_path_internal(ent.video_path)
            if np:
                seen_paths.add(np)
        for seg in segs:
            if isinstance(seg, Mapping) and seg.get("path"):
                np = _norm_path_internal(seg.get("path"))
                if np:
                    seen_paths.add(np)

        records.append(
            (
                mtime,
                {
                    "stream_key": skey,
                    "title": title_clean,
                    "streamer": streamer_clean,
                    "source_url": src_url,
                    "date": _format_library_date(mtime),
                    "kind": kind,
                    "segment_count": max(0, int(seg_count)),
                    "clip_count": max(0, int(clip_count)),
                },
            )
        )

    hist_path = (
        Path(download_history_path)
        if download_history_path is not None
        else (Path(downloads_dir).resolve().parent / "cache" / "download_history.json")
    )
    if hist_path.is_file():
        try:
            raw_hist = json.loads(hist_path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            raw_hist = None
        if isinstance(raw_hist, dict):
            generic_list = raw_hist.get("generic")
            if isinstance(generic_list, list):
                for item in reversed(generic_list):
                    if not isinstance(item, Mapping):
                        continue
                    if str(item.get("status") or "").strip() == "_deleted":
                        continue
                    raw_file = str(item.get("file") or "").strip()
                    src_url = _clean_library_public_url(item.get("url"), 300)
                    if not raw_file and not src_url:
                        continue
                    np = _norm_path_internal(raw_file)
                    if np and np in seen_paths:
                        continue
                    skey = _clean_library_text(compute_stream_key(src_url) if src_url else "", 200)
                    if skey and skey.casefold() in seen_stream_keys:
                        continue
                    if src_url and src_url.casefold() in seen_urls:
                        continue

                    file_name = ""
                    title_from_file = ""
                    mtime = 0.0
                    if raw_file:
                        try:
                            p_obj = Path(raw_file)
                            file_name = p_obj.name
                            title_from_file = p_obj.stem or p_obj.name
                            if p_obj.exists():
                                mtime = float(p_obj.stat().st_mtime)
                        except OSError:
                            file_name = os.path.basename(raw_file.replace("\\", "/"))
                            title_from_file = os.path.splitext(file_name)[0] or file_name

                    title_clean = _clean_library_text(
                        title_from_file or (extract_video_id(src_url) if src_url else ""),
                        200,
                    )
                    if not title_clean and not skey and not src_url:
                        continue

                    fn_low = file_name.lower()
                    if "_live_" in fn_low:
                        kind = "live_recording"
                    elif _LIB_RANGE_NAME_RE.search(file_name):
                        kind = "range"
                    else:
                        kind = "vod"

                    if skey:
                        seen_stream_keys.add(skey.casefold())
                    if src_url:
                        seen_urls.add(src_url.casefold())
                    if np:
                        seen_paths.add(np)

                    records.append(
                        (
                            mtime,
                            {
                                "stream_key": skey,
                                "title": title_clean,
                                "streamer": "",
                                "source_url": src_url,
                                "date": _format_library_date(mtime),
                                "kind": kind,
                                "segment_count": 1 if raw_file else 0,
                                "clip_count": 0,
                            },
                        )
                    )

    records.sort(key=lambda pair: pair[0], reverse=True)
    all_items = [item for _mt, item in records]
    if clean_query:
        filtered: List[dict[str, Any]] = []
        for it in all_items:
            vid_id = ""
            if it["source_url"]:
                try:
                    vid_id = str(extract_video_id(it["source_url"]) or "")
                except Exception:
                    vid_id = ""
            haystack = " ".join(
                (
                    it["title"],
                    it["streamer"],
                    it["stream_key"],
                    it["source_url"],
                    vid_id,
                )
            ).casefold()
            if clean_query in haystack:
                filtered.append(it)
    else:
        filtered = all_items

    sliced = filtered[:eff_limit]
    return {
        "ok": True,
        "count": len(sliced),
        "total": len(filtered),
        "items": sliced,
    }


TAB4_MOVED_TO_TAB1_STATUS = "已搬至分頁1"

_TAB4_IN_PROGRESS_STATUSES = frozenset({
    "下載中",
    "探測中",
    "排隊中",
    "進行中",
    "轉檔中",
    "合併中",
})

_TAB4_COMPANION_EXTS = frozenset({
    ".json",
    ".jsonl",
    ".srt",
    ".vtt",
    ".ass",
    ".ssa",
    ".xml",
    ".lrc",
    ".description",
})


def _is_same_volume(src: Path, dst_dir: Path) -> bool:
    """判斷來源檔案與目標資料夾是否位於同一磁碟區（同磁碟可走原子 move，跨磁碟走複製驗證後刪源）。"""
    try:
        s_stat = os.stat(src)
        d_stat = os.stat(dst_dir)
        if s_stat.st_dev and d_stat.st_dev:
            return s_stat.st_dev == d_stat.st_dev
    except OSError:
        pass
    try:
        s_drv = os.path.splitdrive(os.path.abspath(str(src)))[0].casefold()
        d_drv = os.path.splitdrive(os.path.abspath(str(dst_dir)))[0].casefold()
        if s_drv and d_drv:
            return s_drv == d_drv
    except OSError:
        pass
    return False


def _files_have_identical_content(path_a: Path, path_b: Path) -> bool:
    """比對兩檔案大小與 SHA-256 內容是否完全一致。"""
    try:
        st_a = path_a.stat()
        st_b = path_b.stat()
        if st_a.st_size != st_b.st_size:
            return False
        h_a = hashlib.sha256()
        h_b = hashlib.sha256()
        with open(path_a, "rb") as fa, open(path_b, "rb") as fb:
            while True:
                ca = fa.read(65536)
                cb = fb.read(65536)
                if not ca and not cb:
                    break
                h_a.update(ca)
                h_b.update(cb)
        return h_a.digest() == h_b.digest()
    except OSError:
        return False


def _safe_move_single_file(src: Path, dst: Path) -> str:
    """
    安全搬移單一檔案（絕不靜默覆蓋既有目標檔）：
    - 同磁碟優先使用 shutil.move。
    - 跨磁碟（或遇 EXDEV）時先複製至同目錄暫存檔、比對大小一致後再轉正並刪除來源檔；
      若過程中失敗或大小不符，清理暫存檔並完整保留來源檔。
    回傳實際方式："move" 或 "copy_verify_delete"。
    """
    if dst.exists():
        raise FileExistsError(t("tab4.move_err_target_exists", filename=dst.name))
    dst.parent.mkdir(parents=True, exist_ok=True)

    if _is_same_volume(src, dst.parent):
        try:
            shutil.move(str(src), str(dst))
            return "move"
        except OSError as exc:
            if getattr(exc, "errno", None) != errno.EXDEV:
                raise

    expected_size = src.stat().st_size
    tmp_dst = dst.parent / f".{dst.name}.{os.getpid()}.{threading.get_ident()}.moving.tmp"
    finalized = False
    try:
        shutil.copy2(str(src), str(tmp_dst))
        if not tmp_dst.is_file() or tmp_dst.stat().st_size != expected_size:
            raise OSError(t("tab4.move_err_size_mismatch", filename=src.name))
        if dst.exists():
            raise FileExistsError(t("tab4.move_err_target_exists", filename=dst.name))
        os.replace(str(tmp_dst), str(dst))
        finalized = True
        if not dst.is_file() or dst.stat().st_size != expected_size:
            raise OSError(t("tab4.move_err_size_mismatch", filename=dst.name))
        try:
            src.unlink()
        except OSError:
            # 無法移除來源檔時回滾新建立的目標檔，維持單一完整狀態
            try:
                if dst.exists():
                    dst.unlink()
            except OSError:
                pass
            raise
        return "copy_verify_delete"
    except Exception:
        if not finalized:
            try:
                if tmp_dst.exists():
                    tmp_dst.unlink()
            except OSError:
                pass
        raise


def _has_in_progress_download_artifact(source_path: Path) -> bool:
    """檢查來源檔本身或同目錄是否存在對應的 .part / .ytdl 進行中暫存標記。"""
    low_name = source_path.name.casefold()
    if low_name.endswith((".part", ".ytdl")) or ".part." in low_name or ".ytdl." in low_name:
        return True
    parent = source_path.parent
    if not parent.is_dir():
        return False
    stem_low = source_path.stem.casefold()
    exact_markers = {
        f"{low_name}.part",
        f"{low_name}.ytdl",
        f"{stem_low}.part",
        f"{stem_low}.ytdl",
    }
    try:
        for entry in parent.iterdir():
            ename = entry.name.casefold()
            if ename in exact_markers:
                return True
            if stem_low and ename.startswith(f"{stem_low}.") and ename.endswith((".part", ".ytdl")):
                return True
    except OSError:
        pass
    return False


def _collect_stem_companion_files(source_path: Path) -> List[Path]:
    """收集與來源檔同資料夾、同 stem 的伴隨檔（.info.json、.srt、.ass、.vtt、聊天室／熱力圖 .json 等）。"""
    parent = source_path.parent
    if not parent.is_dir():
        return []
    prefix_cf = f"{source_path.stem}.".casefold()
    companions: List[Path] = []
    try:
        for cand in sorted(parent.iterdir(), key=lambda p: p.name.casefold()):
            if not cand.is_file() or _is_same_file_path(cand, source_path):
                continue
            cname_cf = cand.name.casefold()
            if cname_cf.endswith((".part", ".ytdl")):
                continue
            if not cname_cf.startswith(prefix_cf):
                continue
            if cand.suffix.lower() in _TAB4_COMPANION_EXTS:
                companions.append(cand)
    except OSError:
        pass
    return companions


def _pick_non_overwriting_path(target_dir: Path, filename: str) -> tuple[Path, bool]:
    """產生目標目錄內不覆蓋既有檔案的路徑，回傳 (dest_path, was_renamed)。"""
    cand = target_dir / filename
    if not cand.exists():
        return cand, False
    stem = cand.stem
    suffix = cand.suffix
    idx = 2
    while True:
        alt = target_dir / f"{stem}_{idx}{suffix}"
        if not alt.exists():
            return alt, True
        idx += 1


def move_download_file_to_tab1(
    source_path: Path,
    tab1_downloads_dir: Path,
    *,
    source_status: str = "",
    source_url: str = "",
    use_vod_subfolder: bool = True,
    folder_name_hint: str = "",
) -> dict[str, Any]:
    """
    將分頁 4 已下載完成的媒體檔（連同同 stem 伴隨檔）安全搬移至分頁 1 素材目錄（免重抓）：
    - 攔截進行中（.part / .ytdl 或進行中狀態）、缺檔與資料夾項目。
    - 同磁碟優先 shutil.move；跨磁碟複製至暫存檔、比對大小一致後才移除來源檔，失敗清理暫存並保留來源。
    - 目標已存在同名檔時自動採用不覆蓋命名（_<序號>），絕不靜默覆寫。
    - 同 stem 伴隨檔（.info.json、.srt、.ass、聊天室／熱力圖 .json 等）一併搬移，若目標已存在不同內容檔案則保留不覆蓋。
    """
    src = Path(source_path)
    st_clean = str(source_status or "").strip()
    if st_clean in _TAB4_IN_PROGRESS_STATUSES or _has_in_progress_download_artifact(src):
        return {
            "ok": False,
            "status": "blocked_in_progress",
            "source_path": src,
            "dest_path": None,
            "renamed": False,
            "method": "",
            "moved_companions": [],
            "skipped_companions": [],
            "error": "",
        }
    if not src.exists():
        return {
            "ok": False,
            "status": "missing",
            "source_path": src,
            "dest_path": None,
            "renamed": False,
            "method": "",
            "moved_companions": [],
            "skipped_companions": [],
            "error": "",
        }
    if not src.is_file():
        return {
            "ok": False,
            "status": "not_file",
            "source_path": src,
            "dest_path": None,
            "renamed": False,
            "method": "",
            "moved_companions": [],
            "skipped_companions": [],
            "error": "",
        }

    try:
        src_resolved = src.resolve()
    except OSError:
        src_resolved = Path(os.path.abspath(str(src)))

    tab1_root = Path(tab1_downloads_dir)
    tab1_root.mkdir(parents=True, exist_ok=True)
    try:
        tab1_root_resolved = tab1_root.resolve()
    except OSError:
        tab1_root_resolved = Path(os.path.abspath(str(tab1_root)))

    try:
        rel = src_resolved.relative_to(tab1_root_resolved)
        if (not use_vod_subfolder) or len(rel.parts) >= 2:
            return {
                "ok": True,
                "status": "already_in_tab1",
                "source_path": src_resolved,
                "dest_path": src_resolved,
                "renamed": False,
                "method": "",
                "moved_companions": [],
                "skipped_companions": [],
                "error": "",
            }
    except ValueError:
        pass

    if use_vod_subfolder:
        folder_seed = str(folder_name_hint or "").strip()
        if not folder_seed:
            info_cand = src_resolved.parent / f"{src_resolved.stem}.info.json"
            if info_cand.is_file():
                try:
                    info_d = json.loads(info_cand.read_text(encoding="utf-8", errors="ignore"))
                    if isinstance(info_d, dict):
                        folder_seed = str(info_d.get("title") or "").strip()
                except Exception:
                    folder_seed = ""
        safe_folder = (
            sanitize_download_title(folder_seed)
            or sanitize_download_title(src_resolved.stem)
            or "vod"
        )
        target_dir = tab1_root_resolved / safe_folder
    else:
        target_dir = tab1_root_resolved

    target_dir.mkdir(parents=True, exist_ok=True)
    dest_path, renamed = _pick_non_overwriting_path(target_dir, src_resolved.name)
    companions = _collect_stem_companion_files(src_resolved)

    try:
        method = _safe_move_single_file(src_resolved, dest_path)
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "source_path": src_resolved,
            "dest_path": None,
            "renamed": False,
            "method": "",
            "moved_companions": [],
            "skipped_companions": [],
            "error": str(exc),
        }

    src_stem = src_resolved.stem
    dst_stem = dest_path.stem
    moved_companions: List[tuple[Path, Path]] = []
    skipped_companions: List[tuple[Path, Path, str]] = []

    for comp_src in companions:
        tail = comp_src.name[len(src_stem):]
        comp_dst = target_dir / f"{dst_stem}{tail}"
        if comp_dst.exists():
            if _files_have_identical_content(comp_src, comp_dst):
                try:
                    comp_src.unlink()
                except OSError:
                    pass
                skipped_companions.append((comp_src, comp_dst, "identical_deduped"))
            else:
                skipped_companions.append((comp_src, comp_dst, "conflict_different"))
            continue
        try:
            _safe_move_single_file(comp_src, comp_dst)
            moved_companions.append((comp_src, comp_dst))
        except Exception as exc:
            skipped_companions.append((comp_src, comp_dst, f"error:{exc}"))

    return {
        "ok": True,
        "status": "moved",
        "source_path": src_resolved,
        "dest_path": dest_path,
        "renamed": renamed,
        "method": method,
        "moved_companions": moved_companions,
        "skipped_companions": skipped_companions,
        "error": "",
    }


def sync_moved_path_in_records(
    old_path: Path,
    new_path: Path,
    *,
    generic_history: Optional[List[tuple[str, str, Path]]] = None,
    url_map_by_path: Optional[dict[str, str]] = None,
    external_vod_records: Optional[dict[str, dict[str, Any]]] = None,
    source_url: str = "",
    moved_status: str = TAB4_MOVED_TO_TAB1_STATUS,
    remove_from_history: bool = True,
) -> dict[str, Any]:
    """
    搬家完成後同步更新分頁 4 歷史清單、URL 對照表與本機直播庫 external_vod_records 路徑，
    預設將已搬至分頁 1 的項目自原分頁 4 歷史移除，同時保留目標路徑之 URL 對照與直播庫有效路徑。
    """
    old_key = _norm_file_key(old_path)
    new_key = _norm_file_key(new_path)
    effective_url = str(source_url or "").strip()

    if url_map_by_path is not None:
        popped_url = ""
        for k in list(url_map_by_path.keys()):
            if _norm_file_key(Path(k)) == old_key:
                val = str(url_map_by_path.pop(k, "") or "").strip()
                if val and not popped_url:
                    popped_url = val
        if not effective_url and popped_url:
            effective_url = popped_url
        if effective_url:
            url_map_by_path[new_key] = effective_url

    history_updated = False
    if generic_history is not None:
        new_rows: List[tuple[str, str, Path]] = []
        if remove_from_history:
            for status, url, fpath in generic_history:
                if status == "_deleted" or str(fpath) in ("", "."):
                    new_rows.append((status, url, fpath))
                    continue
                cur_key = _norm_file_key(fpath)
                if cur_key in (old_key, new_key):
                    history_updated = True
                    continue
                new_rows.append((status, url, fpath))
        else:
            matched = False
            seen_new = False
            for status, url, fpath in generic_history:
                if status == "_deleted" or str(fpath) in ("", "."):
                    new_rows.append((status, url, fpath))
                    continue
                cur_key = _norm_file_key(fpath)
                if cur_key == old_key:
                    matched = True
                    history_updated = True
                    if not seen_new:
                        seen_new = True
                        new_rows.append((moved_status, url or effective_url, new_path))
                elif cur_key == new_key:
                    if not seen_new:
                        seen_new = True
                        new_rows.append((moved_status, url or effective_url, new_path))
                    else:
                        history_updated = True
                else:
                    new_rows.append((status, url, fpath))
            if not matched and not seen_new:
                new_rows.insert(0, (moved_status, effective_url, new_path))
                history_updated = True
        generic_history[:] = new_rows

    external_updated = False
    if external_vod_records is not None:
        for rec in external_vod_records.values():
            if not isinstance(rec, dict):
                continue
            vp_raw = str(rec.get("video_path") or "").strip()
            if vp_raw and _norm_file_key(Path(vp_raw)) == old_key:
                rec["video_path"] = str(new_path)
                external_updated = True
            segs = rec.get("segments")
            if isinstance(segs, list):
                for seg in segs:
                    if isinstance(seg, dict):
                        sp_raw = str(seg.get("path") or "").strip()
                        if sp_raw and _norm_file_key(Path(sp_raw)) == old_key:
                            seg["path"] = str(new_path)
                            external_updated = True

    return {
        "history_updated": history_updated,
        "external_updated": external_updated,
        "effective_url": effective_url,
    }

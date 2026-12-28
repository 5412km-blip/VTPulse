"""
converter.py - VTuber 直播精華自動擷取系統主程式：
1. 優先讀取 YouTube CC 字幕 (.vtt/.srt)，若無字幕則自動擷取片段音訊並呼叫 Whisper 轉錄
2. 透過 Gemini API (環境變數 GEMINI_API_KEY) 判斷是否為真精華並定出精準起訖時間與標題
3. 提供 Tkinter UI（含「儲存位置」、「總共微調(秒)」、「疊算秒數」等參數）
4. 派發 FFmpeg `-c copy` 指令產出無損精華毛片
"""

from __future__ import annotations

import concurrent.futures
import copy
import hashlib
import json
import math
import os
import queue
import re
import unicodedata
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, scrolledtext, ttk
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

# 必須在 UI 對話框類別定義前安裝，讓 Toplevel 子類別也能使用隱藏建構流程。
from live_scheduler import (
    LiveScheduleManager,
    MODE_CHANNEL_WINDOW,
    MODE_WAITING_ROOM,
    PROJECT_TYPE_RELAY,
    ScheduledLiveItem,
    _clean_strict_text as _sched_clean_text,
    _format_local_iso as _sched_format_iso,
    _is_channel_page_url as _sched_is_channel_url,
    clamp_max_concurrent_live_records,
    collect_known_channels,
    compute_collab_member_offset,
    format_relay_leg_title,
    parse_schedule_time_input,
    probe_channel_streams,
    resolve_channel_target,
    save_channel_alias,
)
from ui_theme import install_toplevel_auto_prepare as _install_toplevel_auto_prepare
_install_toplevel_auto_prepare()

from bot import (
    GENERIC_QUALITY_MAP,
    DownloadCancelToken,
    DownloadCancelledError,
    DownloadPausedForLiveError,
    HotspotCluster,
    check_disk_space,
    check_runtime_dependencies,
    check_segments_exceed_duration,
    cleanup_stale_temp_dirs,
    count_chat_lines,
    detect_yt_collection_url,
    download_generic_video,
    download_image_or_gif,
    extract_twitch_channel_name,
    normalize_live_quality_preset,
    resolve_twitch_avatar_high_res_url,
    resolve_twitch_channel_avatar_url,
    resolve_video_thumbnail_url,
    download_missing_vod_assets,
    download_remote_clip_segment,
    download_vod_assets,
    download_vod_audio_only,
    find_vod_audio_fallback,
    cleanup_vod_audio_fallback,
    estimate_vod_download_bytes,
    extract_first_url,
    extract_mmdd_from_info,
    extract_urls_from_text,
    extract_video_id,
    find_existing_downloaded_vod,
    find_overlapping_segments,
    format_bytes_human,
    format_merged_range_prefix,
    format_range_prefix,
    format_seconds,
    fuse_heatmap_into_clusters,
    get_ffmpeg_bin,
    get_ffprobe_bin,
    is_cdp_browser_mode,
    is_non_live_social_post_url,
    launch_cdp_login_browser,
    LiveRangeBlockedError,
    load_youtube_heatmap,
    merge_audio_fallback_clusters,
    merge_hotspots,
    merge_overlapping_segments,
    parse_multi_time_ranges,
    parse_time_to_sec,
    probe_is_live_stream,
    probe_vod_metadata,
    rerank_clusters_with_audio,
    sanitize_download_title,
    scan_audio_hotspots,
    scan_hotspots_dynamic,
    strip_yt_playlist_param,
    test_browser_yt_login,
)
from keyword_search import (
    SearchHit,
    search_vod_source,
)
from env_check import EnvCheckDialog, collect_env_health_report
from mcp_client import test_mcp_connection
from sheet_sync import (
    SAMPLE_APPS_SCRIPT_WEBHOOK,
    SheetTaskRow,
    build_timestamp_jump_url,
    classify_sheet_timeline,
    create_sample_sheet_csv,
    export_rows_to_csv,
    load_rows_from_file,
    load_rows_from_google_sheet,
    load_sheet_profiles,
    load_sheet_state,
    push_rows_to_webhook,
    save_sheet_profiles,
    save_sheet_state,
)
from streamer_memory import (
    StreamerMemoryStore,
    detect_collab_streamers,
    extract_game_type_tags_from_title,
    resolve_streamer_name,
)
from whisper_engine import (
    COHERE_ENGINES,
    COHERE_MODELS_REPO_URL,
    ENGINE_AUTO,
    ENGINE_KEY_TO_LABEL,
    ENGINE_LABEL_TO_KEY,
    FASTER_WHISPER_MODELS,
    GGML_MODELS_DOWNLOAD_URL,
    GGML_RECOMMENDED_MODELS,
    LANGUAGE_CODE_TO_LABEL,
    LANGUAGE_LABEL_TO_CODE,
    TARGET_LANG_CODE_TO_LABEL,
    TARGET_LANG_LABEL_TO_CODE,
    TARGET_LANG_NONE,
    _is_known_asr_engine_label,
    _resolve_asr_engine_key,
    _resolve_asr_lang_code,
    apply_text_replacements,
    detect_cohere_capabilities,
    detect_whisper_capabilities,
    find_untranslated_srt_indices,
    format_segment_index_ranges,
    get_nvidia_cuda_runtime_status,
    download_ggml_model,
    format_srt_timestamp,
    infer_target_lang_from_srt_path,
    install_cohere_isolated_backend,
    install_cuda_runtime,
    make_unique_srt_path,
    parse_glossary_entries,
    parse_srt_text,
    retranslate_residual_srt_file,
    sync_custom_asr_engines,
    prepare_cohere_install_dir,
    transcribe_media_to_segments,
    translate_srt_segments,
    write_segments_to_srt,
)
from trim_shortcuts import (
    ALL_PRESET_NAMES,
    PRESET_CUSTOM,
    PRESET_DAVINCI,
    SHORTCUT_PRESETS,
    TRIM_ACTIONS,
    WinImeGuard,
    format_hms_clock,
    format_shortcut_hint,
    get_effective_keymap,
    match_shortcut_action,
    normalize_event_to_combo,
    clamp_trim_range,
    correct_live_segment_marker_time,
    marker_belongs_to_live_segment,
    align_live_marker_interval,
    partition_bridge_markers_for_segment,
)
from auth_cdp import find_chromium_executable


def _download_history_path_key(path: Path) -> str:
    try:
        return str(path.resolve()).lower()
    except OSError:
        return str(path).lower()


def _mark_deleted_download_history(
    history: List[tuple[str, str, Path]], deleted_keys: set[str]
) -> None:
    """依目前路徑標記刪除，避免確認視窗開啟期間清單索引改變。"""
    for idx, (status, _url, path) in enumerate(history):
        if status != "_deleted" and str(path) not in ("", ".") and _download_history_path_key(path) in deleted_keys:
            history[idx] = ("_deleted", "", Path())


def _atomic_write_text(target: Path, content: str) -> None:
    """以同目錄暫存檔＋flush/fsync＋os.replace 原子寫入文字檔，遇 Windows 暫時鎖檔自動短間隔重試，異常時清理殘留 .tmp。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        max_attempts = 4
        for attempt in range(max_attempts):
            try:
                os.replace(tmp_path, target)
                break
            except (PermissionError, OSError):
                if attempt >= max_attempts - 1:
                    raise
                time.sleep(0.05)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        raise


def _safe_parse_int(
    raw: Any,
    default: int,
    min_val: Optional[int] = None,
    max_val: Optional[int] = None,
) -> int:
    """安全解析整數，排除 bool／空字串／異常型別並套用上下限。"""
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        val = int(str(raw).strip()) if isinstance(raw, str) else int(raw)
    except (TypeError, ValueError):
        return default
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val


def _safe_parse_float(
    raw: Any,
    default: float,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
) -> float:
    """安全解析有限浮點數，排除 bool／NaN／Inf／空字串並套用上下限。"""
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        val = float(str(raw).strip()) if isinstance(raw, str) else float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    if min_val is not None:
        val = max(min_val, val)
    if max_val is not None:
        val = min(max_val, val)
    return val


def _safe_get_tk_int(
    var: Any,
    default: int,
    min_val: Optional[int] = None,
    max_val: Optional[int] = None,
) -> int:
    """安全讀取 Tkinter 整數／字串變數，避免空數值輸入框拋出 TclError／ValueError。"""
    try:
        raw = var.get()
    except (tk.TclError, ValueError, TypeError, AttributeError):
        return default
    return _safe_parse_int(raw, default, min_val=min_val, max_val=max_val)


def _safe_get_tk_float(
    var: Any,
    default: float,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
) -> float:
    """安全讀取 Tkinter 浮點／字串變數，避免空數值輸入框拋出 TclError／ValueError。"""
    try:
        raw = var.get()
    except (tk.TclError, ValueError, TypeError, AttributeError):
        return default
    return _safe_parse_float(raw, default, min_val=min_val, max_val=max_val)


def _backup_corrupt_file(path: Path) -> Optional[Path]:
    """將損毀的設定／狀態檔備份為同目錄 .corrupt.<timestamp>.bak，防止後續自動存檔覆寫原檔。"""
    if not path.is_file():
        return None
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    cand = path.with_name(f"{path.name}.corrupt.{ts}.bak")
    seq = 1
    while cand.exists() and seq < 1000:
        cand = path.with_name(f"{path.name}.corrupt.{ts}_{seq}.bak")
        seq += 1
    try:
        shutil.copy2(path, cand)
        return cand
    except Exception:
        try:
            cand.write_bytes(path.read_bytes())
            return cand
        except Exception:
            return None


def normalize_webp_action(raw: str) -> str:
    """將任意語系的 WebP 轉檔設定文字正規化為內部代碼：'png' | 'jpg' | 'keep'。"""
    canon = to_canonical_zh(str(raw or "").strip())
    low = canon.lower()
    if canon == "自動轉為 PNG" or "png" in low:
        return "png"
    if canon == "自動轉為 JPEG" or "jpeg" in low or "jpg" in low:
        return "jpg"
    return "keep"



# --- Stage 1 拆出的核心模組（保留全符號匯出，維持既有呼叫與測試相容）---
from models import (  # noqa: F401,E402
    API_KEY_LOCAL_PATH,
    AUTO_GROUP_PRIORITY_HINTS,
    AUTO_GROUP_PRIORITY_KEY_TO_LABEL,
    AUTO_GROUP_PRIORITY_LABEL_TO_KEY,
    BATCH_PRESET_AUTO,
    BATCH_PRESET_CURRENT,
    BatchJob,
    CONFIG_PATH,
    DEFAULT_VOD_GROUPS,
    DEFAULT_WHISPER_GLOSSARY_GROUPS,
    DOWNLOAD_HISTORY_MAX_PER_TAB,
    DOWNLOAD_HISTORY_PATH,
    GLOSSARY_SCOPE_DAILY,
    GLOSSARY_SCOPE_GAME,
    GLOSSARY_SCOPE_KEY_TO_LABEL,
    GLOSSARY_SCOPE_LABEL_TO_KEY,
    GLOSSARY_SCOPE_MANUAL,
    GLOSSARY_SCOPE_SHORT_LABEL,
    GLOSSARY_SCOPE_STREAMER,
    GLOSSARY_SCOPE_TOPIC,
    GenericDownloadTask,
    HighlightClip,
    LocalVodEntry,
    PRESETS,
    SONG_SPLIT_MODES,
    TRANSCRIPT_CACHE_MAX_ENTRIES,
    TRANSCRIPT_CACHE_PATH,
    VOD_GROUP_PALETTE,
    VOD_GROUP_SEP,
    YT_LOGIN_BROWSER_TO_LABEL,
    YT_LOGIN_LABEL_TO_BROWSER,
    _BUILTIN_GENERIC_GROUP_NAMES,
    _GAME_TITLE_KEYWORDS,
    _TALK_TITLE_KEYWORDS,
    _pick_contrast_fg,
    _resolve_portable_dir,
    _rule_match_glossary_group,
    clip_from_draft_dict,
    clip_to_draft_dict,
    detect_preset_by_title,
    extract_streamer_from_group_key,
    format_clip_export_title,
    format_clip_summary,
    format_song_display_title,
    format_vod_group_key,
    localized_ai_skipped_tag,
    make_batch_output_dir,
    parse_urls_from_text,
    resolve_clip_subfolder,
    resolve_glossary_scope,
    resolve_vod_group_color,
    split_vod_group_key,
    vod_group_matches_filter,
)
from llm_client import (  # noqa: F401,E402
    BATCH_SYSTEM_PROMPT,
    DEFAULT_OPENAI_BASE_URL,
    FALLBACK_MODELS,
    GEMINI_MODEL_CHOICES,
    LLM_PROVIDER_GEMINI,
    LLM_PROVIDER_OPENAI,
    OPENAI_MODEL_CHOICES,
    is_cloud_proxy_model_name,
    is_local_only_privacy_enabled,
    is_strict_loopback_url,
    _DATE_SNAPSHOT_RE,
    _DEPRECATED_GEMINI_MODELS,
    _FALLBACK_GREETING_KW,
    _FATAL_AUTH_MARKERS,
    _GEMINI_EXCLUDE_HINTS,
    _NON_CHAT_MODEL_HINTS,
    _SLOW_OPENAI_HINTS,
    _TRANSIENT_OVERLOAD_MARKERS,
    _build_model_order,
    _call_openai_compat_chat,
    _extract_json_text,
    _extract_version_tuple,
    _pick_diverse_by_peak,
    _score_cluster_for_fallback,
    analyze_batch_with_gemini,
    test_llm_connection,
    apply_graceful_fallback,
    fetch_gemini_models,
    fetch_openai_compat_models,
    get_env_secret,
    get_gemini_api_key,
    get_openai_api_key,
    match_vod_group_auto,
    save_env_secret,
    save_gemini_api_key,
    save_openai_api_key,
    select_relevant_glossary_groups,
)
from media_ops import (  # noqa: F401,E402
    CLIPPER_HISTORY_FILENAME,
    _CLIP_TS_RANGE_RE,
    _MP4_TAGS_CACHE,
    _SILENCE_END_RE,
    _SILENCE_START_RE,
    _TIME_RE,
    _VIDEO_DURATION_CACHE,
    _WHISPER_LOCK,
    _WHISPER_MODEL_CACHE,
    _WIN_NO_WINDOW,
    _find_ffplay_bin,
    _get_cached_faster_whisper,
    _get_cached_openai_whisper,
    _hhmmss_to_sec,
    _no_win_popen_kwargs,
    _parse_timestamp,
    build_clip_comment,
    clear_skipped_history,
    compute_clip_bounds,
    compute_stream_key,
    cut_audio_clip_lossless,
    cut_clip_lossless,
    delete_existing_clips,
    estimate_clips_output_bytes,
    extract_waveform_peaks,
    filter_new_hotspots,
    find_source_vod_for_clip,
    format_filename_timestamp,
    get_transcript_for_window,
    get_video_duration,
    has_video_stream,
    grab_video_frame_ppm,
    is_clip_overlapping_existing,
    load_clip_from_mp4,
    load_clips_from_mp4_batch,
    load_skipped_history,
    normalize_vod_segments,
    register_stream_recording_to_library,
    make_transcript_cache_key,
    merge_overlapping_clips,
    read_mp4_metadata_tags,
    read_subtitle_window,
    sanitize_filename,
    save_skipped_history,
    scan_existing_clips,
    scan_local_vod_library,
    snap_end_to_silence,
    transcribe_with_whisper,
)
from duplicate_guard import (  # noqa: E402
    _FULLWIDTH_TO_UNDER,
    _RANGE_PREFIX_RE,
    _canonical_stem_key,
    _extract_range_prefix,
    _normalize_range_prefix,
    find_existing_generic_file,
    find_existing_media_file,
    next_compound_prefix,
    predict_media_ext,
    suggest_non_colliding_stem,
)
from nle_export import (  # noqa: E402
    _sec_to_fcpxml_rational,
    _sec_to_smpte,
    build_clip_comment,
    compute_clip_bounds,
    export_clips_to_edl,
    export_clips_to_fcpxml,
    probe_video_stream_info,
    read_video_range_offset_sec,
)



# --- Stage 2 拆出的 7 個獨立 UI 子視窗模組（保留全符號匯出，維持既有相容）---
from ui_trim_tk import (  # noqa: F401,E402
    ClipTrimDialog,
    ShortcutConfigDialog,
)
from ui_tags_groups import (  # noqa: F401,E402
    VodGroupManagerDialog,
    VodTagsEditDialog,
    _FolderTreeDragHelper,
    is_group_descendant_or_self,
    move_group_subtree,
    remap_group_subtree_paths,
)
from ui_glossary import (  # noqa: F401,E402
    WhisperGlossaryDialog,
)
from ui_dialogs import (  # noqa: F401,E402
    AdvancedMcpDialog,
    AppSettingsDialog,
    BatchQueueWindow,
    SHEET_APPROX_POLICY_KEY_TO_LABEL,
    SHEET_APPROX_POLICY_LABEL_TO_KEY,
    SHEET_EXACT_POLICY_KEY_TO_LABEL,
    SHEET_EXACT_POLICY_LABEL_TO_KEY,
    SHEET_INVALID_POLICY_KEY_TO_LABEL,
    SHEET_INVALID_POLICY_LABEL_TO_KEY,
    StreamerMemoryDialog,
)
from ui_sheet_batch import (  # noqa: F401,E402
    SheetBatchWindow,
)
from ui_vod_library import (  # noqa: F401,E402
    VodLibraryWindow,
)
from ui_keyword_search import (  # noqa: F401,E402
    KeywordSearchWindow,
)
from ui_vocal_sep import (  # noqa: F401,E402
    VocalSeparatorTab,
)
from lyrics_aligner import (  # noqa: F401,E402
    LyricsAlignDialog,
    align_lyrics_lines_to_segments,
)
from local_bridge import (
    DEFAULT_BRIDGE_PORT,
    LocalBridgeServer,
    allow_any_process_foreground_window,
    focus_browser_window,
    generate_bridge_token,
    ensure_desktop_shortcut_once,
    preflight_video_download_url,
    register_vtpulse_url_protocol,
    write_bridge_pairing_config,
    acquire_single_instance_mutex,
    release_single_instance_mutex,
    wake_existing_instance,
    check_browser_extension_fingerprint_change,
    compute_browser_extension_fingerprint,
    save_browser_extension_fingerprint,
)

EXTENSION_FINGERPRINT_CACHE_PATH = TRANSCRIPT_CACHE_PATH.parent / "extension_fingerprint.json"
_SHORT_SEGMENT_VIDEO_EXTS = {
    ".mp4", ".mkv", ".webm", ".mov", ".m4v", ".ts", ".flv", ".avi", ".mpg", ".mpeg", ".m2ts",
}


def find_longer_vod_sibling(
    video_path: Path,
    current_dur: Optional[float] = None,
    external_vod_records: Optional[Mapping[str, Any]] = None,
    downloads_dir: Optional[Path] = None,
) -> Optional[tuple[Path, float, float, bool]]:
    """
    檢查目前載入的影片是否為較短的分段／側錄檔，且同直播庫索引或同資料夾另有顯著較長的完整檔。
    若無同場候選檔，直接 O(1) 回傳 None（不額外呼叫 ffprobe）。
    回傳：(longer_path, current_dur_sec, longer_dur_sec, is_live_segment) 或 None。
    """
    vp = Path(video_path)
    if not vp.is_file():
        return None
    try:
        cur_norm = os.path.normcase(str(vp.resolve())).casefold()
    except OSError:
        cur_norm = os.path.normcase(str(vp)).casefold()

    is_live_segment = "_live_" in vp.stem.lower()
    candidates: dict[str, tuple[Path, Optional[float]]] = {}

    def _add_candidate(cand_path: Path, cached_dur: Optional[float] = None) -> None:
        if not cand_path.is_file() or cand_path.suffix.lower() not in _SHORT_SEGMENT_VIDEO_EXTS:
            return
        try:
            norm = os.path.normcase(str(cand_path.resolve())).casefold()
        except OSError:
            norm = os.path.normcase(str(cand_path)).casefold()
        if norm == cur_norm:
            return
        prev = candidates.get(norm)
        if prev is None or (prev[1] is None and cached_dur is not None):
            candidates[norm] = (cand_path, cached_dur)

    if isinstance(external_vod_records, Mapping):
        for rec in external_vod_records.values():
            if not isinstance(rec, Mapping):
                continue
            matched = False
            rec_vp_str = str(rec.get("video_path") or "").strip()
            if rec_vp_str:
                try:
                    if os.path.normcase(str(Path(rec_vp_str).resolve())).casefold() == cur_norm:
                        matched = True
                except OSError:
                    pass
            segs = rec.get("segments") if isinstance(rec.get("segments"), list) else []
            for seg in segs:
                if not isinstance(seg, Mapping):
                    continue
                seg_p_str = str(seg.get("path") or "").strip()
                if not seg_p_str:
                    continue
                try:
                    if os.path.normcase(str(Path(seg_p_str).resolve())).casefold() == cur_norm:
                        matched = True
                        if str(seg.get("kind") or "").strip() == "live_record":
                            is_live_segment = True
                except OSError:
                    pass
            if not matched:
                continue
            if rec_vp_str:
                _add_candidate(Path(rec_vp_str), None)
            for seg in segs:
                if not isinstance(seg, Mapping):
                    continue
                seg_p_str = str(seg.get("path") or "").strip()
                if not seg_p_str:
                    continue
                seg_dur: Optional[float] = None
                try:
                    raw_d = float(seg.get("duration_sec") or 0.0)
                    if math.isfinite(raw_d) and raw_d > 0.0:
                        seg_dur = raw_d
                except (TypeError, ValueError):
                    seg_dur = None
                _add_candidate(Path(seg_p_str), seg_dur)

    try:
        parent_dir = vp.parent
        if parent_dir.is_dir():
            for child in parent_dir.iterdir():
                if child.is_file() and child.suffix.lower() in _SHORT_SEGMENT_VIDEO_EXTS:
                    _add_candidate(child, None)
    except OSError:
        pass

    if not candidates:
        return None

    cur_d = 0.0
    if current_dur is not None:
        try:
            cand_cur = float(current_dur)
            if math.isfinite(cand_cur) and cand_cur > 0.0:
                cur_d = cand_cur
        except (TypeError, ValueError):
            cur_d = 0.0
    if cur_d <= 0.0:
        probed_cur = get_video_duration(vp)
        if probed_cur is not None and math.isfinite(float(probed_cur)) and float(probed_cur) > 0.0:
            cur_d = float(probed_cur)
    if cur_d <= 0.0:
        return None

    best_path: Optional[Path] = None
    best_dur = 0.0
    min_longer_dur = max(cur_d * 1.5, cur_d + 60.0)
    for cand_path, cached_dur in candidates.values():
        sib_dur = cached_dur
        if sib_dur is None or sib_dur <= 0.0:
            probed_sib = get_video_duration(cand_path)
            if probed_sib is not None and math.isfinite(float(probed_sib)) and float(probed_sib) > 0.0:
                sib_dur = float(probed_sib)
        if sib_dur is not None and sib_dur >= min_longer_dur and sib_dur > best_dur:
            best_dur = sib_dur
            best_path = cand_path

    if best_path is None:
        return None
    return best_path, cur_d, best_dur, is_live_segment
from windows_tray import WindowsTrayIcon
from i18n import (
    DEFAULT_LANGUAGE,
    UI_LANGUAGE_LABELS,
    UI_LANGUAGE_LABEL_TO_CODE,
    apply_i18n_to_widget_tree,
    detect_default_ui_language,
    get_language,
    normalize_language_code,
    normalize_song_split_code,
    resolve_startup_ui_language,
    set_language,
    t,
    t_for_lang,
    to_canonical_zh,
    tr_log,
    tr_text,
)
from ui_theme import (
    DEFAULT_THEME_NAME,
    THEME_ORDER,
    apply_theme,
    bind_tree_standard_shortcuts,
    enable_drag_multi_select,
    get_screen_work_area,
    install_toplevel_auto_prepare,
    apply_window_icon,
    center_window_on_parent,
    resolve_theme_name,
    set_windows_app_user_model_id,
    style_toplevel_window,
    create_scrollable_frame,
    create_scrollable_readonly_text,
)

BRIDGE_STREAM_MODE_LABELS = {
    "assets_analyze": "免載完整直播檔（僅抓素材／音訊＋自動分析）",
    "full_assets": "下載完整原片＋彈幕",
    "full_analyze": "下載完整原片＋彈幕＋自動分析",
}


def _map_generic_quality_to_live_preset(label: Any) -> str:
    """將系統設定／分頁 4 預設下載畫質標籤對應為 LIVE_QUALITY_PRESETS 鍵值（無效則退回 best）。"""
    raw = to_canonical_zh(str(label or "").strip())
    low = raw.lower()
    if low in ("best", "1080p", "720p", "480p", "audio_only"):
        return low
    if "1080" in low:
        return "1080p"
    if "720" in low:
        return "720p"
    if "480" in low:
        return "480p"
    if "音訊" in raw or "audio" in low or "mp3" in low:
        return "audio_only"
    return "best"


def parse_cloud_trim_time(raw: str) -> Optional[float]:
    """解析空降微調時間，支援標準格式、秒數及 3–6 位數字簡碼。"""
    value = (raw or "").strip().replace("：", ":")
    if not value:
        return None
    if value.isdigit():
        if len(value) in (3, 4, 5, 6):
            value = value.zfill(6)
            return float(int(value[:2]) * 3600 + int(value[2:4]) * 60 + int(value[4:]))
        return float(value)
    try:
        return float(parse_time_to_sec(value))
    except Exception:
        return None

_UI_CRASH_LOG_PATH = Path(__file__).resolve().parent / "cache" / "ui_crash.log"
_CRASH_LOG_LOCK = threading.Lock()
_ACTIVE_APP_REF: Optional["ClipperApp"] = None
_GLOBAL_EXCEPTHOOKS_INSTALLED = False


def _log_uncaught_exception(source: str, exc_type: Any, exc_value: Any, exc_tb: Any) -> None:
    """集中記錄未捕獲例外至 cache/ui_crash.log，並安全回報至主程式日誌區。"""
    if exc_type is not None and issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
        return
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    entry = (
        f"\n================ [{ts}] {source} ================\n"
        f"{tb_text}"
    )
    try:
        with _CRASH_LOG_LOCK:
            _UI_CRASH_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with _UI_CRASH_LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(entry)
    except Exception:
        pass
    try:
        sys.stderr.write(entry)
        sys.stderr.flush()
    except Exception:
        pass
    app = _ACTIVE_APP_REF
    if app is not None and not getattr(app, "_shutdown_started", False):
        err_name = getattr(exc_type, "__name__", str(exc_type))
        short_msg = f"[系統異常]（{source}）{err_name}：{exc_value}（完整追蹤已寫入 cache/ui_crash.log）"
        try:
            app.log(short_msg)
        except Exception:
            pass


def _install_global_exception_hooks() -> None:
    """安裝 sys.excepthook 與 threading.excepthook（只安裝一次）。"""
    global _GLOBAL_EXCEPTHOOKS_INSTALLED
    if _GLOBAL_EXCEPTHOOKS_INSTALLED:
        return
    _GLOBAL_EXCEPTHOOKS_INSTALLED = True

    def _sys_hook(exc_type: Any, exc_value: Any, exc_tb: Any) -> None:
        _log_uncaught_exception(tr_log("主執行緒未捕獲例外"), exc_type, exc_value, exc_tb)

    def _thread_hook(args: Any) -> None:
        th_name = getattr(getattr(args, "thread", None), "name", "Thread")
        _log_uncaught_exception(tr_log(f"背景執行緒（{th_name}）未捕獲例外"), args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = _sys_hook
    if hasattr(threading, "excepthook"):
        threading.excepthook = _thread_hook


def should_prompt_nvidia_cuda_install(
    status: Optional[dict[str, Any]],
    whisper_device: str,
    local_only: bool,
    dismissed: bool,
) -> bool:
    """Pure startup-prompt gate, kept separate so the safety conditions are offline-testable."""
    return bool(
        status
        and status.get("has_nvidia")
        and not status.get("runtime_ready")
        and str(whisper_device).lower() != "cpu"
        and not local_only
        and not dismissed
    )


def build_hotspot_only_clips(
    clusters: Sequence[HotspotCluster],
    before_sec: float = 40.0,
    after_sec: float = 30.0,
    merge_gap_sec: float = 0.0,
    video_duration: Optional[float] = None,
    existing_intervals: Optional[Sequence[tuple[int, int]]] = None,
    song_exclude_intervals: Optional[Sequence[tuple[int, int]]] = None,
    ui_language: Optional[str] = None,
) -> List[HighlightClip]:
    """
    免 AI 純熱點模式：將第一關熱點掃描結果（彈幕突波／YouTube 熱力圖／音訊突波）
    套用合併間隔、前抓／後抓並夾限於有效片長內，直接轉為四語候選 HighlightClip 清單。
    """
    if not clusters:
        return []

    lang = normalize_language_code(ui_language) if ui_language else get_language()
    tag = t_for_lang("hotspot_only.tag", lang)
    sep_src = " + " if lang in ("en", "ko") else "＋"
    sep_met = " | " if lang in ("en", "ko") else "｜"
    eff_before = max(0.0, float(before_sec or 0.0))
    eff_after = max(0.0, float(after_sec or 0.0))
    eff_gap = max(0.0, float(merge_gap_sec or 0.0))
    max_dur = float(video_duration) if (video_duration is not None and float(video_duration) > 0.0) else None

    # 1. 先對相鄰原始熱點群組依 merge_gap_sec 合併（保留較高熱度與合併指標）
    sorted_clusters = sorted(clusters, key=lambda c: (int(c.start_sec), int(c.end_sec)))
    merged_groups: List[dict[str, Any]] = []
    for cl in sorted_clusters:
        cs = max(0, int(cl.start_sec))
        ce = max(cs, int(cl.end_sec))
        samples = list(getattr(cl, "sample_chats", None) or [])
        hm_val = float(cl.heatmap_score) if getattr(cl, "heatmap_score", None) is not None else None
        aud_peak = float(cl.audio_peak_db) if getattr(cl, "audio_peak_db", None) is not None else None
        aud_mean = float(cl.audio_mean_db) if getattr(cl, "audio_mean_db", None) is not None else None
        if merged_groups and (cs - merged_groups[-1]["end_sec"]) <= eff_gap:
            g = merged_groups[-1]
            g["end_sec"] = max(g["end_sec"], ce)
            if int(cl.peak_count or 0) > g["peak_count"]:
                g["peak_count"] = int(cl.peak_count or 0)
                g["peak_sec"] = int(cl.peak_sec)
            g["total_count"] += int(cl.total_count or 0)
            g["samples"].extend(samples)
            if hm_val is not None:
                g["heatmap_score"] = max(g["heatmap_score"], hm_val) if g["heatmap_score"] is not None else hm_val
            if aud_peak is not None:
                g["audio_peak_db"] = max(g["audio_peak_db"], aud_peak) if g["audio_peak_db"] is not None else aud_peak
            if aud_mean is not None:
                g["audio_mean_db"] = max(g["audio_mean_db"], aud_mean) if g["audio_mean_db"] is not None else aud_mean
        else:
            merged_groups.append(
                {
                    "start_sec": cs,
                    "end_sec": ce,
                    "peak_sec": int(cl.peak_sec),
                    "peak_count": int(cl.peak_count or 0),
                    "total_count": int(cl.total_count or 0),
                    "samples": samples,
                    "heatmap_score": hm_val,
                    "audio_peak_db": aud_peak,
                    "audio_mean_db": aud_mean,
                }
            )

    # 2. 展開前抓／後抓並夾限於有效片長內，若展開後相鄰重疊則合併避免重複候選
    expanded: List[dict[str, Any]] = []
    for g in merged_groups:
        s_sec = max(0.0, float(g["start_sec"]) - eff_before)
        e_sec = float(g["end_sec"]) + eff_after
        if max_dur is not None:
            s_sec = min(s_sec, max(0.0, max_dur - 1.0))
            e_sec = min(max_dur, max(e_sec, s_sec + 1.0))
            if e_sec <= s_sec:
                e_sec = max_dur
        elif e_sec <= s_sec:
            e_sec = s_sec + 1.0
        g_item = dict(g)
        g_item["win_start"] = round(s_sec, 2)
        g_item["win_end"] = round(e_sec, 2)
        if expanded and g_item["win_start"] <= expanded[-1]["win_end"]:
            prev = expanded[-1]
            prev["win_end"] = max(prev["win_end"], g_item["win_end"])
            if g_item["peak_count"] > prev["peak_count"]:
                prev["peak_count"] = g_item["peak_count"]
                prev["peak_sec"] = g_item["peak_sec"]
            prev["total_count"] += g_item["total_count"]
            prev["samples"].extend(g_item["samples"])
            if g_item["heatmap_score"] is not None:
                prev["heatmap_score"] = (
                    max(prev["heatmap_score"], g_item["heatmap_score"])
                    if prev["heatmap_score"] is not None
                    else g_item["heatmap_score"]
                )
            if g_item["audio_peak_db"] is not None:
                prev["audio_peak_db"] = (
                    max(prev["audio_peak_db"], g_item["audio_peak_db"])
                    if prev["audio_peak_db"] is not None
                    else g_item["audio_peak_db"]
                )
        else:
            expanded.append(g_item)

    # 3. 轉換為帶四語標題與來源指標摘要的 HighlightClip，並套用既有切片／歌曲互斥過濾
    out_clips: List[HighlightClip] = []
    for g in expanded:
        samples = g["samples"]
        hm_score = g["heatmap_score"]
        aud_peak = g["audio_peak_db"]
        has_hm = bool(hm_score is not None and hm_score >= 0.45) or any(
            ("[YouTube" in str(s)) and ("重播" in str(s) or "熱點" in str(s)) for s in samples
        )
        has_aud = any("音軌音量突波" in str(s) or "音量突波" in str(s) for s in samples)
        has_chat = any(
            str(s).strip()
            and not str(s).startswith("[YouTube")
            and not str(s).startswith("[音軌音量突波")
            for s in samples
        )

        sources: List[str] = []
        if has_chat:
            sources.append(t_for_lang("hotspot_only.src_chat", lang))
        if has_hm:
            sources.append(t_for_lang("hotspot_only.src_heatmap", lang))
        if has_aud or (not sources and aud_peak is not None):
            sources.append(t_for_lang("hotspot_only.src_audio", lang))
        if not sources:
            sources.append(t_for_lang("hotspot_only.src_chat", lang))

        metrics: List[str] = [
            t_for_lang("hotspot_only.metric_heat", lang, score=int(g["peak_count"]))
        ]
        if hm_score is not None and hm_score > 0.0:
            metrics.append(t_for_lang("hotspot_only.metric_replay", lang, pct=int(round(hm_score * 100.0))))
        if aud_peak is not None:
            metrics.append(t_for_lang("hotspot_only.metric_audio", lang, peak=float(aud_peak)))

        sources_str = sep_src.join(sources)
        metrics_str = sep_met.join(metrics)
        pk_sec = int(max(0, g["peak_sec"]))
        title = f"{tag} {sources[0]} {format_seconds(pk_sec)}"
        reason = t_for_lang("hotspot_only.reason_fmt", lang, sources=sources_str, metrics=metrics_str)

        clip = HighlightClip(
            is_highlight=True,
            start_time=float(g["win_start"]),
            end_time=float(g["win_end"]),
            title=title,
            reason=reason,
            peak_sec=pk_sec,
            setup=sources_str,
            punchline=metrics_str,
            selected=True,
        )
        if existing_intervals and is_clip_overlapping_existing(clip, existing_intervals):
            continue
        if song_exclude_intervals and is_clip_overlapping_existing(
            clip, song_exclude_intervals, min_overlap_sec=20.0, min_overlap_ratio=0.35
        ):
            continue
        out_clips.append(clip)

    out_clips.sort(key=lambda c: (c.start_time, c.end_time))
    return out_clips


def build_chat_density_curve(
    chat_path: Path,
    bins: int = 120,
    total_duration_hint: Optional[float] = None,
) -> List[dict[str, float]]:
    """快速解析彈幕檔時間分布，產出正規化熱度曲線供全片總覽條即時預覽。"""
    if not chat_path or not chat_path.is_file():
        return []
    try:
        from bot import _py_extract_chat_events
        events = _py_extract_chat_events(chat_path)
    except Exception:
        return []
    if not events:
        return []
    max_t = max((float(ev[0]) for ev in events), default=0.0)
    if total_duration_hint is not None and float(total_duration_hint) > max_t:
        max_t = float(total_duration_hint)
    if max_t <= 0.0:
        return []
    n_bins = max(24, min(240, int(bins)))
    counts = [0.0] * n_bins
    for ev in events:
        t_sec = max(0.0, float(ev[0]))
        w = max(1.0, float(ev[2]) if len(ev) >= 3 else 1.0)
        idx = int(min(n_bins - 1, (t_sec / max_t) * n_bins))
        counts[idx] += w
    peak = max(counts) if counts else 0.0
    if peak <= 0.0:
        return []
    step = max_t / float(n_bins)
    curve: List[dict[str, float]] = []
    for i, val in enumerate(counts):
        curve.append(
            {
                "start_time": round(i * step, 3),
                "end_time": round((i + 1) * step, 3),
                "value": round(min(1.0, val / peak), 4),
            }
        )
    return curve


def overview_x_to_sec(
    x: float,
    canvas_width: float,
    total_sec: float,
    pad_x: float = 8.0,
    range_offset_sec: float = 0.0,
) -> tuple[float, float]:
    """將熱點總覽條 Canvas X 座標換算為 (片內相對秒數, 含 _range_offset_sec 原片絕對秒數)。"""
    offset = max(0.0, float(range_offset_sec or 0.0))
    dur = float(total_sec or 0.0)
    bar_w = float(canvas_width) - float(pad_x) * 2.0
    if dur <= 0.0 or bar_w <= 0.0:
        return 0.0, offset
    ratio = (float(x) - float(pad_x)) / bar_w
    ratio = max(0.0, min(1.0, ratio))
    rel_sec = round(ratio * dur, 2)
    return rel_sec, round(rel_sec + offset, 2)


def build_overview_click_range(
    center_sec: float,
    before_sec: float,
    after_sec: float,
    total_sec: float,
    min_duration_sec: float = 3.0,
    range_offset_sec: float = 0.0,
    apply_offset: bool = False,
) -> tuple[float, float]:
    """以點擊時間點為中心，套用前抓／後抓秒數並夾限於 [0, total_sec]（可選套用 _range_offset_sec）。"""
    dur = max(0.0, float(total_sec or 0.0))
    if dur <= 0.0:
        return 0.0, 0.0
    c = max(0.0, min(dur, float(center_sec)))
    s = max(0.0, c - max(0.0, float(before_sec or 0.0)))
    e = min(dur, c + max(0.0, float(after_sec or 0.0)))
    min_d = max(1.0, float(min_duration_sec or 3.0))
    if (e - s) < min_d:
        if dur <= min_d:
            s, e = 0.0, dur
        else:
            half = min_d * 0.5
            s = max(0.0, c - half)
            e = min(dur, s + min_d)
            if (e - s) < min_d:
                s = max(0.0, e - min_d)
    offset = max(0.0, float(range_offset_sec or 0.0)) if apply_offset else 0.0
    return round(s + offset, 2), round(e + offset, 2)


def build_overview_drag_range(
    x1: float,
    x2: float,
    canvas_width: float,
    total_sec: float,
    pad_x: float = 8.0,
    min_duration_sec: float = 3.0,
    range_offset_sec: float = 0.0,
    apply_offset: bool = False,
) -> tuple[float, float]:
    """將熱點總覽條拖曳起訖 X 座標換算為有效區間 [start_sec, end_sec]（含最小片長防呆與 _range_offset_sec）。"""
    dur = max(0.0, float(total_sec or 0.0))
    if dur <= 0.0:
        return 0.0, 0.0
    lo_x, hi_x = (float(x1), float(x2)) if float(x1) <= float(x2) else (float(x2), float(x1))
    s, _ = overview_x_to_sec(lo_x, canvas_width, dur, pad_x=pad_x, range_offset_sec=0.0)
    e, _ = overview_x_to_sec(hi_x, canvas_width, dur, pad_x=pad_x, range_offset_sec=0.0)
    min_d = max(1.0, float(min_duration_sec or 3.0))
    if (e - s) < min_d:
        if dur <= min_d:
            s, e = 0.0, dur
        else:
            mid = (s + e) * 0.5
            s = max(0.0, mid - min_d * 0.5)
            e = min(dur, s + min_d)
            if (e - s) < min_d:
                s = max(0.0, e - min_d)
    offset = max(0.0, float(range_offset_sec or 0.0)) if apply_offset else 0.0
    return round(s + offset, 2), round(e + offset, 2)


OPENAI_COMPAT_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "ollama",
        "label_key": "ai.preset_ollama",
        "url": "http://localhost:11434/v1",
        "btn_key": "ai.preset_btn_ollama",
        "hint_key": "ai.preset_hint_ollama",
        "action_url": "https://ollama.com/download",
    },
    {
        "id": "lmstudio",
        "label_key": "ai.preset_lmstudio",
        "url": "http://localhost:1234/v1",
        "btn_key": "ai.preset_btn_lmstudio",
        "hint_key": "ai.preset_hint_lmstudio",
        "action_url": "https://lmstudio.ai/",
    },
    {
        "id": "openai",
        "label_key": "ai.preset_openai",
        "url": "https://api.openai.com/v1",
        "btn_key": "ai.preset_btn_openai",
        "hint_key": "ai.preset_hint_openai",
        "action_url": "https://platform.openai.com/api-keys",
    },
    {
        "id": "deepseek",
        "label_key": "ai.preset_deepseek",
        "url": "https://api.deepseek.com/v1",
        "btn_key": "ai.preset_btn_deepseek",
        "hint_key": "ai.preset_hint_deepseek",
        "action_url": "https://platform.deepseek.com/api-keys",
    },
)


def detect_openai_preset_id(base_url: str) -> str:
    """依 Base URL 對應常用 OpenAI 相容／本機服務預設，無符合則回傳 'custom'。"""
    norm = (base_url or "").strip().rstrip("/").lower()
    if norm in ("http://localhost:11434/v1", "http://127.0.0.1:11434/v1"):
        return "ollama"
    if norm in ("http://localhost:1234/v1", "http://127.0.0.1:1234/v1"):
        return "lmstudio"
    for item in OPENAI_COMPAT_PRESETS:
        if norm == item["url"].rstrip("/").lower():
            return str(item["id"])
    return "custom"


def is_ollama_installed_locally() -> bool:
    """純標準庫檢查本機是否已安裝 Ollama。"""
    if shutil.which("ollama"):
        return True
    if os.name == "nt":
        candidates = [
            Path(os.environ.get("LOCALAPPDATA") or "") / "Programs" / "Ollama" / "ollama.exe",
            Path(os.environ.get("ProgramFiles") or r"C:\Program Files") / "Ollama" / "ollama.exe",
        ]
        for cand in candidates:
            try:
                if cand.is_file():
                    return True
            except OSError:
                pass
    return False


class ClipperApp(tk.Tk):
    BRIDGE_STREAM_MODE_LABELS = BRIDGE_STREAM_MODE_LABELS
    GENERIC_QUALITY_MAP = GENERIC_QUALITY_MAP

    def report_callback_exception(self, exc: Any, val: Any, tb: Any) -> None:
        """覆寫 Tkinter 預設錯誤處理，確保所有 UI 回呼例外皆寫入 cache/ui_crash.log。"""
        _log_uncaught_exception(tr_log("Tkinter UI 回呼"), exc, val, tb)

    def __init__(self) -> None:
        global _ACTIVE_APP_REF
        _install_global_exception_hooks()
        # 優先於建立任何 UI 與印出第一行啟動日誌前，先讀取 config.json 套用儲存的介面語系；
        # 若 config.json 不存在或未指定合法 ui_language，則自動偵測作業系統語系（首次啟動即顯示對應母語）
        set_language(resolve_startup_ui_language(Path(__file__).resolve().parent / "config.json"))
        set_windows_app_user_model_id("VTPulse.DesktopApp.1")
        super().__init__()
        install_toplevel_auto_prepare()
        _ACTIVE_APP_REF = self
        # 建立所有 UI 元件期間先隱藏視窗，避免 Windows 逐元件重繪拖慢啟動 2 秒以上
        self.withdraw()
        self.title(tr_text("VTPulse - VTuber 直播精華自動擷取 & 全平台影片下載系統"))
        sw = self.winfo_screenwidth()
        sh = self.winfo_screenheight()
        win_w = min(max(1120, int(sw * 0.78)), max(920, sw - 40))
        win_h = min(max(860, int(sh * 0.86)), max(720, sh - 60))
        pos_x = max(0, (sw - win_w) // 2)
        pos_y = max(0, (sh - win_h) // 2)
        self.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")
        self.minsize(920, 720)

        self.clusters: List[HotspotCluster] = []
        self.clips: List[HighlightClip] = []
        self._clip_undo_stack: List[List[HighlightClip]] = []
        self._clip_redo_stack: List[List[HighlightClip]] = []
        self._generic_undo_stack: List[List[GenericDownloadTask]] = []
        self._srt_undo_stack: List[List[dict[str, Any]]] = []
        self.transcript_cache: dict[str, list[str]] = {}
        self._selected_clip_idx: Optional[int] = None
        self.batch_jobs: List[BatchJob] = []
        self._batch_window: Optional[BatchQueueWindow] = None
        self._library_window: Optional[VodLibraryWindow] = None
        self._trim_launch_in_progress: bool = False
        self._trim_last_launch_ts: float = 0.0
        self._trim_launch_timeout_id: Optional[str] = None
        self._trim_ready_poll_id: Optional[str] = None
        self._active_qt_trim_proc: Optional[subprocess.Popen] = None
        self._active_qt_trim_key: Optional[tuple[Any, ...]] = None
        self._replaced_qt_trim_pids: set[int] = set()
        self._active_tk_trim_dialog: Optional[ClipTrimDialog] = None
        self._active_tk_trim_key: Optional[tuple[Any, ...]] = None
        self._search_window: Optional[KeywordSearchWindow] = None
        self._batch_stop_event = threading.Event()
        self._batch_running = False
        self.background_run_var = tk.BooleanVar(value=False)
        self._shutdown_started = False
        self._tray_icon: Optional[WindowsTrayIcon] = None
        self._single_instance_mutex_handle: Optional[int] = None
        self._generic_dl_running = False
        self._generic_bridge_restart_requested = False
        self._media_dl_running = False
        self._vod_cancel_token: Optional[DownloadCancelToken] = None
        self._generic_cancel_token: Optional[DownloadCancelToken] = None
        self.MAX_CONCURRENT_LIVE_RECORDS: int = 3
        self._event_planner_window: Optional[Any] = None
        self.live_scheduler = LiveScheduleManager(
            on_trigger_record=self._on_scheduled_live_triggered,
            is_local_only=lambda: bool(getattr(self, "local_only_privacy_var", tk.BooleanVar(value=False)).get())
            or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"),
            get_max_concurrent=lambda: int(getattr(self, "MAX_CONCURRENT_LIVE_RECORDS", 3) or 3),
            get_active_live_count=lambda: len(self._active_live_records_snapshot()),
            on_change=self._notify_event_planner_refresh,
        )
        from relay_pipeline import RelayPipelineManager
        self._relay_stop_evt = threading.Event()
        self.relay_pipeline = RelayPipelineManager(
            scan_entries=self._bridge_scan_library_entries,
            get_downloads_dir=self._bridge_get_downloads_dir,
            get_video_downloads_dir=self._bridge_get_video_downloads_dir,
            get_download_history_path=lambda: DOWNLOAD_HISTORY_PATH,
            get_active_download_keys=self._bridge_get_active_download_keys,
            is_srt_busy=lambda: bool(getattr(self, "_srt_running", False)),
            is_local_only=self._bridge_is_local_only,
            transcribe_media=self._relay_transcribe_media_sync,
            log=self._relay_safe_log,
        )
        self._live_record_lock = threading.Lock()
        self._live_record_pool: dict[str, dict[str, Any]] = {}
        self._vod_paused_for_live: bool = False
        self._generic_tasks: List[GenericDownloadTask] = []
        self._generic_queue_lock = threading.Lock()
        self._generic_prepare_lock = threading.Lock()
        self._generic_preempt_target_id: Optional[str] = None
        self._generic_drag_idx: Optional[int] = None
        self._generic_drag_start_xy: tuple[int, int] = (0, 0)
        self._generic_dragging: bool = False
        self._media_cancel_token: Optional[DownloadCancelToken] = None
        self._generic_dl_history: List[tuple[str, str, Path]] = []
        self._media_dl_history: List[tuple[str, str, Path]] = []
        self._folder_sig_cache: dict[str, tuple[tuple[str, int], ...]] = {}
        self._last_folder_sync_ts: float = 0.0
        self._current_vod_url: str = ""
        self._last_cut_count = 0
        self._current_vod_folder = ""
        self._current_vod_mmdd = ""
        self._existing_clip_intervals: List[tuple[int, int]] = []
        self._detected_song_clips: List[HighlightClip] = []
        self._song_exclude_intervals: List[tuple[int, int]] = []
        self._step1_cancel_event = threading.Event()
        self._step1_running: bool = False
        self._step2_running: bool = False
        self._clip_start_index: int = 1
        self._batch_dup_download_choice: Optional[str] = None
        self._batch_dup_clip_choice: Optional[tuple[str, bool]] = None
        self.batch_video_only_var = tk.BooleanVar(value=False)
        self.cloud_cut_mode_var = tk.BooleanVar(value=False)
        self.live_from_start_var = tk.BooleanVar(value=False)
        self._cloud_cut_active: bool = False
        self._last_download_video_only = False
        self._cached_video_duration: Optional[float] = None
        self._range_offset_sec: float = 0.0
        self._timeline_rects: List[tuple[float, float, int]] = []
        self._current_heatmap: List[dict[str, float]] = []
        self._chat_preview_curve: List[dict[str, float]] = []
        self._overview_curve_gen: int = 0
        self._overview_drag_state: Optional[dict[str, Any]] = None
        self._overview_skip_next_release: bool = False
        self._discovered_gemini_models: List[str] = []
        self._discovered_openai_models: List[str] = []
        self.trim_shortcut_preset: str = PRESET_DAVINCI
        self.trim_custom_shortcuts: dict[str, str] = dict(SHORTCUT_PRESETS[PRESET_DAVINCI])
        self.vod_groups: List[dict[str, str]] = [dict(g) for g in DEFAULT_VOD_GROUPS]
        self.vod_group_map: dict[str, str] = {}
        self.external_vod_records: dict[str, dict[str, Any]] = {}
        self.vod_library_overrides: dict[str, dict[str, str]] = {}
        self.vod_tags_map: dict[str, dict[str, List[str]]] = {}
        self.custom_game_tags: List[str] = [
            "雜談", "歌回", "恐遊", "3D", "聯動", "企劃", "凸待", "會限", "快打旋風6", "工作台",
        ]
        self.auto_group_enabled_var = tk.BooleanVar(value=True)
        self.auto_group_priority_var = tk.StringVar(value="uploader_first")
        self.auto_group_create_streamer_var = tk.BooleanVar(value=True)
        self.auto_group_streamer_root_var = tk.StringVar(value="主播")
        self.whisper_glossary_groups: List[dict[str, Any]] = [dict(g) for g in DEFAULT_WHISPER_GLOSSARY_GROUPS]
        self.glossary_ai_select_var = tk.BooleanVar(value=True)
        self._glossary_window: Optional[WhisperGlossaryDialog] = None
        self._memory_window: Optional[StreamerMemoryDialog] = None
        self._settings_window: Optional[AppSettingsDialog] = None
        self._advanced_mcp_window: Optional[AdvancedMcpDialog] = None
        self._sheet_window: Optional[SheetBatchWindow] = None
        self._sheet_window_running: bool = False
        self._bridge_live_probe_lock = threading.Lock()
        self._bridge_live_probe_cache: dict[str, tuple[float, bool]] = {}
        self.streamer_memory = StreamerMemoryStore()
        self.streamer_memory_enabled_var = tk.BooleanVar(value=True)
        self.skip_download_confirm_var = tk.BooleanVar(value=False)
        self.prefer_streamlink_twitch_var = tk.BooleanVar(value=True)
        self.youtube_sponsorblock_var = tk.BooleanVar(value=False)
        self.auto_check_updates_var = tk.BooleanVar(value=True)
        self.skipped_update_version: str = ""
        self.last_update_check_ts: float = 0.0
        self._startup_update_checked: bool = False
        self._manual_update_checking: bool = False
        self._update_dialog_window: Optional[Any] = None
        self.mcp_enabled_var = tk.BooleanVar(value=False)
        self.mcp_allow_pipeline_var = tk.BooleanVar(value=False)
        self.mcp_transport_var = tk.StringVar(value="http")
        self.mcp_endpoint_var = tk.StringVar(value="http://127.0.0.1:8000/mcp")
        self.ai_chunk_size_var = tk.IntVar(value=5)
        self.ai_timeout_sec_var = tk.IntVar(value=90)
        self.song_lyrics_fallback_var = tk.BooleanVar(value=True)
        self.auto_sync_models_on_startup_var = tk.BooleanVar(value=False)
        self.local_only_privacy_var = tk.BooleanVar(value=False)
        self.whisper_device_var = tk.StringVar(value="auto")
        self.cuda_runtime_prompt_dismissed = False
        self._cuda_startup_prompt_checked = False
        self._cuda_runtime_prompt_shown = False
        self.env_check_dismissed = False
        self._env_check_startup_checked = False
        self._env_check_prompt_shown = False
        self._env_check_window: Optional[EnvCheckDialog] = None
        self._cuda_install_in_progress = False
        self._cuda_runtime_status: Optional[dict[str, Any]] = None
        self._cuda_install_buttons: List[ttk.Button] = []
        self.sheet_google_url_var = tk.StringVar(value="")
        self.sheet_webhook_url_var = tk.StringVar(value="")
        self.sheet_exact_policy_var = tk.StringVar(value="only_specified")
        self.sheet_approx_policy_var = tk.StringVar(value="ai_around_only")
        self.sheet_invalid_policy_var = tk.StringVar(value="ai_full")
        self._current_vod_uploader: str = ""
        self.bridge_enabled_var = tk.BooleanVar(value=True)
        self.bridge_port_var = tk.StringVar(value=str(DEFAULT_BRIDGE_PORT))
        self.bridge_token_var = tk.StringVar(value=generate_bridge_token())
        self.bridge_pending_markers: dict[str, List[dict[str, Any]]] = {}
        self.bridge_stream_mode_var = tk.StringVar(value="full_analyze")
        self.bridge_video_quality_var = tk.StringVar(value="最高畫質 MP4（預設）")
        self._bridge_stream_queue: List[dict[str, Any]] = []
        self._bridge_stream_running = False
        self._bridge_stream_current_url = ""
        self._bridge_stream_current_title = ""
        self._active_vod_task_url = ""
        self._active_vod_task_title = ""
        self._active_analysis_url = ""
        self._active_analysis_title = ""
        self._bridge_stream_lock = threading.Lock()
        self._bridge_media_pending: set[str] = set()
        self._bridge_media_tokens: dict[str, DownloadCancelToken] = {}
        self._bridge_media_lock = threading.Lock()
        self._bridge_media_worker_lock = threading.Lock()
        self._bridge_media_active = 0
        self._bridge_server: Optional[LocalBridgeServer] = None
        self._bridge_snapshot: dict[str, Any] = {}
        self._bridge_status_after_id: Optional[str] = None
        self._bridge_prompted_marker_keys: set[str] = set()
        self._bridge_settings_window: Optional[tk.Toplevel] = None
        self._srt_items: List[dict[str, Any]] = []
        self._srt_running: bool = False
        self._srt_stop_evt = threading.Event()
        self.srt_engine_lbl_var = tk.StringVar(value=ENGINE_KEY_TO_LABEL[ENGINE_AUTO])
        self.tab1_asr_engine_lbl_var = tk.StringVar(value=ENGINE_KEY_TO_LABEL[ENGINE_AUTO])
        self.srt_model_var = tk.StringVar(value="large-v3-turbo")
        # 分頁一／關鍵字秒搜專用臨時模型（獨立於分頁二，不覆蓋分頁二設定）
        self.tab1_temp_asr_engine_lbl_var = tk.StringVar(value=ENGINE_KEY_TO_LABEL[ENGINE_AUTO])
        self.tab1_temp_whisper_model_var = tk.StringVar(value="small")
        self.srt_lang_lbl_var = tk.StringVar(value=LANGUAGE_CODE_TO_LABEL[""])
        self._srt_lang_choices: List[tuple[str, str]] = [
            (TARGET_LANG_NONE, "原文"),
            ("zh-TW", "繁中"),
            ("zh-CN", "簡中"),
            ("ja", "日文"),
            ("en", "英文"),
            ("ko", "韓文"),
            ("yue", "粵語"),
            ("id", "印尼文"),
            ("de", "德文"),
            ("fr", "法文"),
        ]
        self.srt_out_lang_vars: dict[str, tk.BooleanVar] = {
            code: tk.BooleanVar(value=(code == TARGET_LANG_NONE))
            for code, _lbl in self._srt_lang_choices
        }
        self.srt_ai_proofread_var = tk.BooleanVar(value=False)
        self.srt_disable_vad_var = tk.BooleanVar(value=False)
        self.srt_diarize_enabled_var = tk.BooleanVar(value=False)
        self.srt_diarize_speakers_key: str = "2"
        self.srt_diarize_speakers_var = tk.StringVar(value="")
        self.srt_diarize_output_mode_key: str = "merged"
        self.srt_diarize_output_mode_var = tk.StringVar(value="")
        self._srt_vad_tip: Optional[tk.Toplevel] = None
        self.srt_ggml_model_var = tk.StringVar(value="")
        self.srt_ggml_cli_var = tk.StringVar(value="")
        self.srt_same_dir_var = tk.BooleanVar(value=True)
        self.srt_out_dir_var = tk.StringVar(value=str(Path(__file__).resolve().parent / "clips"))
        self.srt_use_glossary_var = tk.BooleanVar(value=True)
        self.srt_glossary_group_override = ""
        self.srt_hw_info_var = tk.StringVar(value="硬體偵測中...")
        self.ui_theme_var = tk.StringVar(value=DEFAULT_THEME_NAME)
        self.ui_language_var = tk.StringVar(
            value=UI_LANGUAGE_LABELS.get(get_language(), UI_LANGUAGE_LABELS[DEFAULT_LANGUAGE])
        )
        self._pending_ui_language: Optional[str] = None
        self._i18n_applied_once: bool = False
        self._draft_restore_generation: int = 0
        self._styled_toplevels: set[int] = set()

        self._config_load_failed_io: bool = False
        self._build_ui()
        self._load_config()
        os.environ["VTCLIP_LOCAL_ONLY_PRIVACY"] = "1" if bool(self.local_only_privacy_var.get()) else "0"
        apply_window_icon(self, Path(__file__).resolve().parent)
        self._apply_ui_theme(save=False)
        self._apply_ui_language(save=False)
        self.bind_class("Toplevel", "<Map>", self._on_toplevel_mapped, add="+")
        if not self.bridge_token_var.get().strip():
            self.bridge_token_var.set(generate_bridge_token())
        if not self._config_load_failed_io:
            self._save_config()
        self._refresh_model_choices()
        self._update_cdp_login_btn_state()
        self._update_batch_button_label()
        self._sync_ui_button_states()
        self._refresh_bridge_snapshot(schedule_next=False)
        if self.bridge_enabled_var.get():
            self._start_local_bridge(silent=True)
        self._refresh_bridge_snapshot(schedule_next=True)
        try:
            self.deiconify()
            self.state("normal")
            apply_window_icon(self, Path(__file__).resolve().parent)
        except Exception:
            pass
        # 將草稿還原、磁碟快取與下載歷史載入延後至視窗顯示後於背景執行，讓啟動速度秒開見主畫面
        self.after(0, self._restore_last_clips_draft_async)
        self.after(20, self._deferred_startup_loads)
        self.after(250, self._run_startup_housekeeping)
        self.after_idle(self._schedule_cuda_runtime_startup_prompt)
        self.after_idle(self._schedule_env_check_startup_prompt)
        self.after(2500, self._schedule_startup_update_check)
        self.after(600, self._schedule_browser_extension_update_check)
        self.after(800, self._start_live_scheduler_if_allowed)
        self._last_clip_prune_ts: float = 0.0
        self.bind("<FocusIn>", self._on_main_focus_in)
        self.bind("<Control-z>", self._undo_clips)
        self.bind("<Control-Z>", self._undo_clips)
        self.bind("<Control-y>", self._redo_clips)
        self.bind("<Control-Y>", self._redo_clips)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _deferred_startup_loads(self) -> None:
        """視窗顯示後於背景載入逐字稿快取與下載歷史，避免磁碟 I/O 阻塞主執行緒。"""
        if getattr(self, "_shutdown_started", False):
            return

        def _safe_after0(fn: Any) -> None:
            if getattr(self, "_shutdown_started", False):
                return
            try:
                self.after(0, fn)
            except (tk.TclError, RuntimeError):
                pass

        def _bg_load_cache() -> None:
            if getattr(self, "_shutdown_started", False):
                return
            if not TRANSCRIPT_CACHE_PATH.is_file():
                return
            try:
                data = json.loads(TRANSCRIPT_CACHE_PATH.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    def _apply_cache(loaded: dict[str, Any] = data) -> None:
                        if getattr(self, "_shutdown_started", False):
                            return
                        if self.transcript_cache:
                            merged = dict(loaded)
                            merged.update(self.transcript_cache)
                            self.transcript_cache = merged
                        else:
                            self.transcript_cache = loaded
                        self.log(tr_log(f"[快取] 已載入 {len(self.transcript_cache)} 筆本機 Whisper 逐字稿快取。"))
                    _safe_after0(_apply_cache)
            except Exception as exc:
                _safe_after0(lambda e=exc: self.log(tr_log(f"[警告] 讀取逐字稿快取失敗：{e}")))

        self._run_in_thread(_bg_load_cache)
        try:
            self._load_download_history()
        except Exception:
            pass

    def _on_notebook_tab_changed(self, _event: Any = None) -> None:
        """切換分頁時按需觸發延遲初始化，並即時同步分頁 1／4／5 的實體檔案存在狀態。"""
        if getattr(self, "_shutdown_started", False):
            return
        try:
            sel = str(self.notebook.select() or "")
            if sel == str(getattr(self, "vocal_sep_tab", "")):
                if hasattr(self, "vocal_sep_tab") and hasattr(self.vocal_sep_tab, "ensure_env_status_loaded"):
                    self.vocal_sep_tab.ensure_env_status_loaded()
            elif sel == str(getattr(self, "_dl_tab", "")):
                self._sync_folder_history("generic", force=False)
            elif sel == str(getattr(self, "_media_tab", "")):
                self._sync_folder_history("media", force=False)
            elif sel == str(getattr(self, "_vod_tab", "")):
                self._check_loaded_media_existence()
        except Exception:
            pass

    def _run_startup_housekeeping(self) -> None:
        """背景啟動維護：清理斷電殘留的隱藏暫存資料夾、檢查本機依賴，並靜默同步最新 AI 模型清單"""
        # 於主執行緒先取出 StringVar 內容，避免背景執行緒存取 Tk 變數
        generic_dir_str = self.generic_out_dir_var.get().strip()
        cur_provider = self.llm_provider_var.get().strip() or LLM_PROVIDER_GEMINI
        cur_base_url = self.llm_base_url_var.get().strip() or DEFAULT_OPENAI_BASE_URL
        local_only = bool(self.local_only_privacy_var.get())
        auto_sync_models = bool(self.auto_sync_models_on_startup_var.get())

        def _bg() -> None:
            dirs = [
                Path(generic_dir_str or (Path(__file__).resolve().parent / "video_downloads")),
                Path(__file__).resolve().parent / "downloads",
            ]
            cleaned = cleanup_stale_temp_dirs(dirs, max_age_hours=24.0)
            if cleaned > 0:
                self.log_generic(tr_log(f"[啟動維護] 已自動清理 {cleaned} 個殘留暫存資料夾。"))
            missing = check_runtime_dependencies()
            for tip in missing:
                self.log(tr_log(f"[環境提醒] {tip}"))
                self.log_generic(tr_log(f"[環境提醒] {tip}"))

            # 預設關閉啟動聯網；僅在使用者明確開啟「開程式背景同步最新模型清單」時執行
            if not auto_sync_models:
                return

            # 靜默向官方 API 同步最新可用 LLM 模型清單（僅本機隱私模式下禁止連往雲端 API）
            gem_key = get_gemini_api_key()
            if gem_key and not local_only:
                try:
                    gem_models = fetch_gemini_models(gem_key)
                    if gem_models:
                        def _apply_gem(models: List[str] = gem_models) -> None:
                            changed = (models != self._discovered_gemini_models)
                            self._discovered_gemini_models = models
                            if changed:
                                self._refresh_model_choices()
                                if self.llm_provider_var.get().strip() == LLM_PROVIDER_GEMINI and not self.model_var.get().strip():
                                    self.model_var.set(models[0])
                                self._save_config()
                                self.log(tr_log(f"[AI 設定] 已背景同步 Gemini 最新可用模型（共 {len(models)} 個，首選：{models[0]}）。"))
                        self.after(0, _apply_gem)
                except Exception:
                    pass

            if cur_provider == LLM_PROVIDER_OPENAI and cur_base_url:
                oai_key = get_openai_api_key()
                is_local = is_strict_loopback_url(cur_base_url)
                if (oai_key or is_local) and (is_local or not local_only):
                    try:
                        oai_models = fetch_openai_compat_models(cur_base_url, api_key=oai_key)
                        if oai_models:
                            def _apply_oai(models: List[str] = oai_models) -> None:
                                changed = (models != self._discovered_openai_models)
                                self._discovered_openai_models = models
                                if changed:
                                    self._refresh_model_choices()
                                    if self.llm_provider_var.get().strip() == LLM_PROVIDER_OPENAI and not self.model_var.get().strip():
                                        self.model_var.set(models[0])
                                    self._save_config()
                                    self.log(tr_log(f"[AI 設定] 已背景同步 OpenAI 相容端點最新模型（共 {len(models)} 個，首選：{models[0]}）。"))
                            self.after(0, _apply_oai)
                    except Exception:
                        pass

        self._run_in_thread(_bg)

    def _build_ui(self) -> None:
        pad = {"padx": 8, "pady": 4}

        # 頂部共用瀏覽器登入管理列（全分頁共用：僅留選擇瀏覽器、登入帳號、測試登入）
        self.cookies_browser_var = tk.StringVar(value="chrome（專屬登入，免裝其他瀏覽器）")
        top_auth_bar = ttk.Frame(self)
        top_auth_bar.pack(fill="x", padx=10, pady=(6, 2))
        ttk.Label(top_auth_bar, text="瀏覽器登入：").pack(side="left")
        browser_cb = ttk.Combobox(
            top_auth_bar,
            textvariable=self.cookies_browser_var,
            values=list(YT_LOGIN_LABEL_TO_BROWSER.keys()),
            state="readonly",
            width=32,
        )
        browser_cb.pack(side="left", padx=(4, 0))
        browser_cb.bind("<<ComboboxSelected>>", self._on_browser_mode_changed)
        self.cdp_login_btn = ttk.Button(top_auth_bar, text="登入帳號", command=self.run_open_cdp_login)
        self.cdp_login_btn.pack(side="left", padx=(6, 0))
        ttk.Button(top_auth_bar, text="測試登入", command=self.run_test_yt_login).pack(side="left", padx=(6, 8))
        ttk.Button(top_auth_bar, text="⚙ 系統設定", command=self.open_settings_dialog).pack(side="right")
        self.theme_cb = ttk.Combobox(
            top_auth_bar,
            textvariable=self.ui_theme_var,
            values=THEME_ORDER,
            state="readonly",
            width=24,
        )
        self.theme_cb.pack(side="right", padx=(0, 6))
        self.theme_cb.bind("<<ComboboxSelected>>", lambda _e: self._apply_ui_theme(save=True))
        ttk.Label(top_auth_bar, text="🎨 主題：", style="Muted.TLabel").pack(side="right", padx=(0, 2))
        self.ui_lang_cb = ttk.Combobox(
            top_auth_bar,
            textvariable=self.ui_language_var,
            values=list(UI_LANGUAGE_LABELS.values()),
            state="readonly",
            width=10,
        )
        setattr(self.ui_lang_cb, "_vtp_i18n_skip", True)
        self.ui_lang_cb.pack(side="right", padx=(0, 6))
        self.ui_lang_cb.bind("<<ComboboxSelected>>", lambda _e: self._apply_ui_language(save=True))
        self.ui_lang_cb.bind("<Enter>", lambda ev: self._show_lang_lock_tooltip(ev.widget))
        self.ui_lang_cb.bind("<Leave>", lambda _ev: self._hide_lang_lock_tooltip())
        self.after(1000, self._poll_ui_language_lock)
        ttk.Label(top_auth_bar, text="🌐 語言：", style="Muted.TLabel").pack(side="right", padx=(0, 2))
        ttk.Button(top_auth_bar, text="🧩 瀏覽器插件", command=self.open_browser_bridge_dialog).pack(side="right", padx=(0, 6))
        self.sheet_batch_btn = ttk.Button(top_auth_bar, text="📊 表格批次", command=self.open_sheet_batch_window)
        self.sheet_batch_btn.pack(side="right", padx=(0, 6))
        self.event_planner_btn = ttk.Button(top_auth_bar, text=t("planner.toolbar_btn"), command=self.open_event_planner_window)
        self.event_planner_btn.pack(side="right", padx=(0, 6))
        local_help = ttk.Label(top_auth_bar, text="？", foreground="#1769aa", cursor="question_arrow", font=("Microsoft JhengHei UI", 10, "bold"))
        local_help.pack(side="right", padx=(2, 8))
        local_help.bind("<Enter>", lambda event: self._show_local_privacy_tooltip(event.widget))
        local_help.bind("<Leave>", lambda _event: self._hide_local_privacy_tooltip())
        ttk.Checkbutton(
            top_auth_bar,
            text="🔒 僅本機模式",
            variable=self.local_only_privacy_var,
            command=self._on_toggle_local_only_privacy,
        ).pack(side="right", padx=(0, 2))

        # 網頁分頁式頂部頁籤
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=8, pady=(2, 6))

        vod_tab = ttk.Frame(self.notebook)
        srt_tab = ttk.Frame(self.notebook)
        self.vocal_sep_tab = VocalSeparatorTab(self.notebook, self)
        dl_tab = ttk.Frame(self.notebook)
        media_tab = ttk.Frame(self.notebook)
        self._vod_tab = vod_tab
        self._srt_tab = srt_tab
        self._dl_tab = dl_tab
        self._vod_tab = vod_tab
        self._media_tab = media_tab
        self.notebook.add(vod_tab, text=tr_text("  🎬 直播精華剪輯  "))
        self.notebook.add(self.vocal_sep_tab, text=tr_text("  🎙️ 人聲 / 背景分離  "))
        self.notebook.add(srt_tab, text=tr_text("  📝 影片轉 SRT 字幕  "))
        self.notebook.add(dl_tab, text=tr_text("  📥 全平台純下載影片  "))
        self.notebook.add(media_tab, text=tr_text("  🖼️ 圖片 / GIF 下載  "))
        self.notebook.bind("<<NotebookTabChanged>>", self._on_notebook_tab_changed, add="+")

        # ========================================
        # 分頁 1：🎬 直播精華剪輯
        # ========================================
        dl_frame = ttk.LabelFrame(vod_tab, text="0. 直播網址下載與批次排程（支援 YouTube / B站 / Twitch）")
        dl_frame.pack(fill="x", padx=12, pady=(8, 6))

        self.url_var = tk.StringVar()
        self.vod_range_start_var = tk.StringVar()
        self.vod_range_end_var = tk.StringVar()
        self._vod_ranges: List[tuple[int, int]] = []

        ttk.Label(dl_frame, text="直播網址：").grid(row=0, column=0, sticky="e", padx=6, pady=(6, 4))
        vod_url_entry = ttk.Entry(dl_frame, textvariable=self.url_var, width=64)
        vod_url_entry.grid(row=0, column=1, sticky="ew", padx=4, pady=(6, 4))
        self._bind_auto_extract_urls(vod_url_entry, log_fn=self.log)
        self.vod_dl_btn = ttk.Button(dl_frame, text="下載並自動載入", command=self.run_download_and_load, style="Primary.TButton")
        self.vod_dl_btn.grid(row=0, column=2, sticky="ew", padx=(6, 3), pady=(6, 4))
        self.vod_stop_dl_btn = ttk.Button(dl_frame, text="⏹ 停止下載", command=self.stop_vod_download, state="disabled", style="Danger.TButton")
        self.vod_stop_dl_btn.grid(row=0, column=3, sticky="ew", padx=(3, 3), pady=(6, 4))
        self.batch_btn = ttk.Button(dl_frame, text="批次排程佇列 (0)", command=self.open_batch_queue_window)
        self.batch_btn.grid(row=0, column=4, sticky="ew", padx=(3, 6), pady=(6, 4))

        ttk.Label(dl_frame, text="下載範圍(選填)：").grid(row=1, column=0, sticky="e", padx=6, pady=(0, 6))
        rng_row = ttk.Frame(dl_frame)
        rng_row.grid(row=1, column=1, sticky="w", padx=4, pady=(0, 6))
        ttk.Label(rng_row, text="開始").pack(side="left")
        ttk.Entry(rng_row, textvariable=self.vod_range_start_var, width=10).pack(side="left", padx=(4, 4))
        ttk.Label(rng_row, text="~ 結束").pack(side="left")
        ttk.Entry(rng_row, textvariable=self.vod_range_end_var, width=10).pack(side="left", padx=(4, 8))
        ttk.Button(rng_row, text="清空範圍", width=10, command=self._clear_vod_ranges).pack(side="left", padx=(0, 4))
        self.vod_ranges_btn = ttk.Button(
            rng_row,
            text="📋 多段區間 (0)",
            command=self.open_vod_ranges_dialog,
        )
        self.vod_ranges_btn.pack(side="left", padx=(0, 8))
        ttk.Checkbutton(
            rng_row,
            text="免載完整直播檔",
            variable=self.cloud_cut_mode_var,
            command=self._on_toggle_cloud_cut_mode,
        ).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(
            rng_row,
            text="直播時嘗試從開台起點錄製（僅部分 YouTube 直播支援）",
            variable=self.live_from_start_var,
            command=self._save_config,
        ).pack(side="left", padx=(0, 8))
        self.auto_group_badge_lbl = tk.Label(
            rng_row,
            text="● 自動分類",
            bg="#dcfce7",
            fg="#166534",
            font=("Microsoft JhengHei UI", 8, "bold"),
            padx=7,
            pady=1,
            relief="flat",
            cursor="hand2",
        )
        self.auto_group_badge_lbl.pack(side="left", padx=(0, 8))
        self.auto_group_badge_lbl.bind("<Button-1>", lambda _e: self._toggle_auto_group_from_badge())
        self.auto_group_badge_lbl.bind("<Button-3>", lambda _e: self.open_vod_library_window())
        ttk.Label(dl_frame, text="（留空＝整場｜點燈切換自動分類，右鍵開直播庫）", style="Muted.TLabel").grid(
            row=2, column=1, columnspan=4, sticky="w", padx=4, pady=(0, 4)
        )
        ttk.Button(
            dl_frame,
            text="★ 一條龍全自動（下載→分析→切片）",
            command=self.run_full_pipeline,
            style="Primary.TButton",
        ).grid(row=1, column=2, columnspan=3, sticky="ew", padx=(6, 6), pady=(0, 6))
        dl_frame.columnconfigure(0, minsize=122)
        dl_frame.columnconfigure(1, weight=1)

        # --- 素材來源區 ---
        src_frame = ttk.LabelFrame(vod_tab, text="1. 素材與路徑設定")
        src_frame.pack(fill="x", padx=12, pady=6)

        self.video_var = tk.StringVar()
        self.chat_var = tk.StringVar()
        self.sub_var = tk.StringVar()
        self.video_var.trace_add("write", lambda *_: self._sync_ui_button_states())
        self.chat_var.trace_add("write", lambda *_: self._sync_ui_button_states())
        self.sub_var.trace_add("write", lambda *_: self._sync_ui_button_states())
        self.out_dir_var = tk.StringVar(value=str((Path(__file__).resolve().parent / "clips").resolve()))
        self.vod_title_var = tk.StringVar()
        self.asset_status_var = tk.StringVar(value="（選擇直播影片後將自動配對同資料夾彈幕與字幕；無彈幕時自動使用音軌突波）")

        ttk.Label(src_frame, text="直播影片 (.mp4)：").grid(row=0, column=0, sticky="e", padx=6, pady=4)
        ttk.Entry(src_frame, textvariable=self.video_var, width=72).grid(row=0, column=1, sticky="ew", padx=4, pady=4)
        ttk.Button(src_frame, text="📚 本機直播庫", command=self.open_vod_library_window).grid(row=0, column=2, sticky="ew", padx=(6, 4), pady=4)
        ttk.Button(src_frame, text="🔍 關鍵字搜尋", command=self.open_keyword_search_window).grid(row=0, column=3, sticky="ew", padx=(0, 4), pady=4)
        self.vod_more_btn = ttk.Button(src_frame, text="⋮", width=3, command=self._on_vod_more_click)
        self.vod_more_btn.grid(row=0, column=4, padx=(0, 6), pady=4)
        ttk.Label(src_frame, text="自動配對狀態：").grid(row=1, column=0, sticky="e", padx=6, pady=3)
        ttk.Label(src_frame, textvariable=self.asset_status_var, style="Muted.TLabel").grid(
            row=1, column=1, columnspan=4, sticky="w", padx=4, pady=3
        )
        self._add_file_row(src_frame, 2, "儲存位置：", self.out_dir_var, self._pick_out_dir)
        src_frame.columnconfigure(0, minsize=122)
        src_frame.columnconfigure(1, weight=1)

        # --- 參數設定區 ＋ 執行日誌並排區（日誌吃滿右側寬度） ---
        param_log_row = ttk.Frame(vod_tab)
        param_log_row.pack(fill="x", padx=12, pady=6)
        param_log_row.columnconfigure(0, weight=0)
        param_log_row.columnconfigure(1, weight=1, minsize=280)

        param_frame = ttk.LabelFrame(param_log_row, text="2. 預篩與切片參數")
        param_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        vod_log_frame = ttk.LabelFrame(param_log_row, text="執行日誌（直播精華剪輯）")
        vod_log_frame.grid(row=0, column=1, sticky="nsew")
        self.log_box = scrolledtext.ScrolledText(vod_log_frame, state="disabled", height=5, width=36, font=("Consolas", 9))
        self.log_box.pack(fill="both", expand=True, padx=6, pady=4)

        self.multiplier_var = tk.DoubleVar(value=2.5)
        self.top_k_var = tk.IntVar(value=8)
        self.merge_gap_var = tk.IntVar(value=90)
        self.before_sec_var = tk.IntVar(value=210)
        self.after_sec_var = tk.IntVar(value=45)
        self.offset_var = tk.DoubleVar(value=0.0)
        self.padding_var = tk.DoubleVar(value=3.0)
        self.model_var = tk.StringVar(value="gemini-3.5-flash-lite")
        self.llm_provider_var = tk.StringVar(value=LLM_PROVIDER_GEMINI)
        self.llm_base_url_var = tk.StringVar(value=DEFAULT_OPENAI_BASE_URL)

        ttk.Label(param_frame, text="突波倍數(動態基線)：").grid(row=0, column=0, sticky="e", **pad)
        _e_mult = ttk.Entry(param_frame, textvariable=self.multiplier_var, width=8)
        _e_mult.grid(row=0, column=1, sticky="w", **pad)

        ttk.Label(param_frame, text="Top-K 上限：").grid(row=0, column=2, sticky="e", **pad)
        _e_topk = ttk.Entry(param_frame, textvariable=self.top_k_var, width=8)
        _e_topk.grid(row=0, column=3, sticky="w", **pad)

        ttk.Label(param_frame, text="熱點合併間隔(秒)：").grid(row=0, column=4, sticky="e", **pad)
        _e_mgap = ttk.Entry(param_frame, textvariable=self.merge_gap_var, width=8)
        _e_mgap.grid(row=0, column=5, sticky="w", **pad)

        ttk.Label(param_frame, text="總共微調(秒)：").grid(row=1, column=0, sticky="e", **pad)
        _e_off = ttk.Entry(param_frame, textvariable=self.offset_var, width=8)
        _e_off.grid(row=1, column=1, sticky="w", **pad)

        ttk.Label(param_frame, text="疊算秒數：").grid(row=1, column=2, sticky="e", **pad)
        _e_pad = ttk.Entry(param_frame, textvariable=self.padding_var, width=8)
        _e_pad.grid(row=1, column=3, sticky="w", **pad)

        ttk.Label(param_frame, text="前抓 / 後抓(秒)：").grid(row=1, column=4, sticky="e", **pad)
        win_box = ttk.Frame(param_frame)
        win_box.grid(row=1, column=5, sticky="w", **pad)
        _e_bef = ttk.Entry(win_box, textvariable=self.before_sec_var, width=5)
        _e_bef.pack(side="left")
        ttk.Label(win_box, text="/").pack(side="left", padx=2)
        _e_aft = ttk.Entry(win_box, textvariable=self.after_sec_var, width=5)
        _e_aft.pack(side="left")
        for _num_ent in (_e_mult, _e_topk, _e_mgap, _e_off, _e_pad, _e_bef, _e_aft):
            _num_ent.bind("<FocusOut>", lambda _e: self._schedule_save_config(), add="+")
            _num_ent.bind("<Return>", lambda _e: self._schedule_save_config(), add="+")

        ttk.Label(param_frame, text="AI 模型：").grid(row=2, column=0, sticky="e", **pad)
        model_box = ttk.Frame(param_frame)
        model_box.grid(row=2, column=1, columnspan=2, sticky="w", **pad)
        self.model_cb = ttk.Combobox(
            model_box,
            textvariable=self.model_var,
            values=GEMINI_MODEL_CHOICES,
            width=25,
        )
        self.model_cb.pack(side="left")
        self.model_cb.bind("<<ComboboxSelected>>", lambda _e: self._schedule_save_config(), add="+")
        self.model_cb.bind("<FocusOut>", lambda _e: self._schedule_save_config(), add="+")
        self.model_cb.bind("<Return>", lambda _e: self._schedule_save_config(), add="+")
        ttk.Button(model_box, text="🤖 AI 設定", command=self.open_api_key_dialog).pack(side="left", padx=(6, 0))
        ttk.Button(model_box, text="📖 專名詞庫", command=self.open_whisper_glossary_dialog).pack(side="left", padx=(4, 0))
        ttk.Button(model_box, text="🧠 主播記憶", command=self.open_streamer_memory_dialog).pack(side="left", padx=(4, 0))

        ttk.Label(param_frame, text="情境預設：").grid(row=2, column=3, sticky="e", **pad)
        preset_box = ttk.Frame(param_frame)
        preset_box.grid(row=2, column=4, columnspan=2, sticky="w", **pad)
        self.preset_var = tk.StringVar(value=BATCH_PRESET_AUTO)
        preset_cb = ttk.Combobox(
            preset_box,
            textvariable=self.preset_var,
            values=[BATCH_PRESET_AUTO] + list(PRESETS.keys()),
            state="readonly",
            width=22,
        )
        preset_cb.pack(side="left")
        preset_cb.bind("<<ComboboxSelected>>", self._apply_preset)
        self._song_split_unlocked: bool = False
        self.song_split_mode_var = tk.StringVar(value="🔒 一般精華（拆歌已鎖定）")
        ttk.Label(preset_box, text="拆歌：").pack(side="left", padx=(6, 2))
        self.song_split_cb = ttk.Combobox(
            preset_box,
            textvariable=self.song_split_mode_var,
            values=["一般精華（不拆歌）", "歌曲 ＋ 雜談精華", "僅拆歌曲"],
            state="disabled",
            width=23,
        )
        self.song_split_cb.pack(side="left")
        self.song_split_cb.bind("<<ComboboxSelected>>", lambda _e: self._save_config())
        self.song_split_lock_btn = ttk.Button(
            preset_box,
            text="🔓 解鎖拆歌",
            command=self._toggle_song_split_lock,
            style="Compact.TButton",
        )
        self.song_split_lock_btn.pack(side="left", padx=(6, 0), pady=0)
        self.song_split_unlock_hint = ttk.Label(
            preset_box,
            text="",
            foreground="#b45309",
            font=("Microsoft JhengHei UI", 8, "bold"),
        )

        # --- 操作按鈕區 ---
        btn_frame = ttk.Frame(vod_tab)
        btn_frame.pack(fill="x", padx=12, pady=6)

        self.step1_btn = ttk.Button(btn_frame, text="Step 1: 掃描熱點並 AI 分析", command=self.run_scan_and_analyze, style="Primary.TButton")
        self.step1_btn.pack(side="left", padx=(0, 6))
        self.step1_stop_btn = ttk.Button(
            btn_frame,
            text="⏹ 停止分析",
            command=self.stop_step1_analysis,
            state="disabled",
            style="Danger.TButton",
        )
        self.step1_stop_btn.pack(side="left", padx=(0, 8))
        self.step2_btn = ttk.Button(btn_frame, text="Step 2: 開始無損切片", command=self.run_ffmpeg_cut, style="Primary.TButton")
        self.step2_btn.pack(side="left", padx=(0, 8))
        self.accurate_cut_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            btn_frame,
            text="精準影格切片（硬體加速）",
            variable=self.accurate_cut_var,
            command=self._save_config,
        ).pack(side="left", padx=(4, 6))

        # --- 進度條區 ---
        prog_frame = ttk.Frame(vod_tab)
        prog_frame.pack(fill="x", padx=10, pady=(2, 4))

        self.status_var = tk.StringVar(value="待命")
        self.progress_var = tk.DoubleVar(value=0.0)

        self.status_label = ttk.Label(prog_frame, textvariable=self.status_var, width=36, anchor="w")
        self.status_label.pack(side="left", padx=(0, 8))

        self.progress_bar = ttk.Progressbar(
            prog_frame,
            variable=self.progress_var,
            maximum=100.0,
            mode="determinate",
        )
        self.progress_bar.pack(side="left", fill="x", expand=True)

        # --- 3. 候選精華清單與試聽剪裁區 ---
        clip_frame = ttk.LabelFrame(
            vod_tab,
            text="3. 候選精華清單（左鍵拖曳或 Ctrl/Shift 多選｜雙擊試聽剪裁｜Delete/BackSpace 移除不要的片段）",
        )
        clip_frame.pack(fill="both", expand=True, padx=8, pady=4)

        # 整場直播熱點總覽條（Source Timeline）
        overview_hdr = ttk.Frame(clip_frame)
        overview_hdr.pack(fill="x", padx=6, pady=(4, 1))
        self.overview_info_var = tk.StringVar(value=t("overview.info_empty"))
        ttk.Label(overview_hdr, textvariable=self.overview_info_var, foreground="#444", font=("Microsoft JhengHei UI", 8)).pack(side="left")

        self.overview_canvas = tk.Canvas(clip_frame, height=34, bg="#1e1e1e", highlightthickness=1, highlightbackground="#444")
        self.overview_canvas.pack(fill="x", padx=6, pady=(0, 4))
        self.overview_canvas.bind("<Configure>", lambda _e: self._redraw_overview_timeline())
        self.overview_canvas.bind("<Button-1>", self._on_overview_press)
        self.overview_canvas.bind("<B1-Motion>", self._on_overview_drag)
        self.overview_canvas.bind("<ButtonRelease-1>", self._on_overview_release)
        self.overview_canvas.bind("<Double-1>", self._on_overview_double_click)
        self.overview_canvas.bind("<Motion>", self._on_overview_hover)
        self.overview_canvas.bind("<Leave>", self._on_overview_leave)

        tree_box = ttk.Frame(clip_frame)
        tree_box.pack(fill="both", expand=True, padx=6, pady=(0, 2))

        cols = ("idx", "start", "end", "dur", "cast", "title", "summary")
        self.clip_tree = ttk.Treeview(tree_box, columns=cols, show="headings", height=6, selectmode="extended")
        enable_drag_multi_select(self.clip_tree)
        self.clip_tree.heading("idx", text="#")
        self.clip_tree.heading("start", text="起點")
        self.clip_tree.heading("end", text="終點")
        self.clip_tree.heading("dur", text="片長")
        self.clip_tree.heading("cast", text="主播")
        self.clip_tree.heading("title", text="精華標題")
        self.clip_tree.heading("summary", text="前因 / 爆點摘要")

        self.clip_tree.column("idx", width=36, anchor="center", stretch=False)
        self.clip_tree.column("start", width=72, anchor="center", stretch=False)
        self.clip_tree.column("end", width=72, anchor="center", stretch=False)
        self.clip_tree.column("dur", width=54, anchor="center", stretch=False)
        self.clip_tree.column("cast", width=112, anchor="center", stretch=False)
        self.clip_tree.column("title", width=250, anchor="w")
        self.clip_tree.column("summary", width=340, anchor="w")
        self.clip_tree.tag_configure("song", background="#fdf2f8")

        tree_scroll = ttk.Scrollbar(tree_box, orient="vertical", command=self.clip_tree.yview)
        self.clip_tree.configure(yscrollcommand=tree_scroll.set)
        self.clip_tree.pack(side="left", fill="both", expand=True)
        tree_scroll.pack(side="right", fill="y")

        self._clip_drag_anchor: Optional[int] = None
        self._clip_drag_start_xy: tuple[int, int] = (0, 0)
        self._clip_drag_ctrl = False
        self.clip_tree.bind("<<TreeviewSelect>>", self._on_clip_select)
        self.clip_tree.bind("<Double-1>", self._on_clip_double_click)
        self.clip_tree.bind("<Button-3>", self._on_clip_tree_right_click)
        self.clip_tree.bind("<Delete>", lambda _e: (self._remove_selected_clips_from_list(), "break")[1])
        self.clip_tree.bind("<BackSpace>", lambda _e: (self._remove_selected_clips_from_list(), "break")[1])
        self._bind_tree_select_all(self.clip_tree)

        edit_bar = ttk.Frame(clip_frame)
        edit_bar.pack(fill="x", padx=6, pady=(2, 6))

        self.trim_btn = ttk.Button(edit_bar, text="▶ 試聽與剪裁", command=self.open_trim_dialog)
        self.trim_btn.pack(side="left", padx=(0, 6))
        self.export_timeline_btn = ttk.Button(edit_bar, text="匯出時間軸", command=self.export_timeline_dialog)
        self.export_timeline_btn.pack(side="left", padx=(0, 6))
        self.vod_tags_btn = ttk.Button(edit_bar, text="管理標籤", command=self.open_vod_tags_dialog)
        self.vod_tags_btn.pack(side="left", padx=(0, 6))
        self.write_memory_btn = ttk.Button(edit_bar, text="寫入主播記憶", command=self.save_picked_clips_to_memory)
        self.write_memory_btn.pack(side="left", padx=(0, 6))
        ttk.Button(edit_bar, text="清空候選", command=self._clear_candidate_clips).pack(side="left", padx=(0, 6))
        ttk.Button(edit_bar, text=t("ui.clear_loaded_media"), command=self._clear_loaded_media).pack(side="left", padx=(0, 6))
        ttk.Button(edit_bar, text="📂 開啟切片資料夾", command=self._open_current_clip_dir).pack(side="left", padx=(0, 8))
        ttk.Label(edit_bar, text="（保留於清單的片段將一併輸出｜支援 Ctrl+A 全選／Ctrl+Z 復原）", style="Muted.TLabel").pack(side="left")

        # ========================================
        # 分頁 2：📥 全平台純下載影片
        # ========================================
        self._build_generic_download_tab(dl_tab)

        # ========================================
        # 分頁 3：🖼️ 圖片 / GIF 與 WebP 轉檔
        # ========================================
        self._build_media_tools_tab(media_tab)
        self._build_srt_tab(srt_tab)

    def _bind_auto_extract_urls(
        self,
        widget: tk.Widget,
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> None:
        """貼上抖音／小紅書／B站等含前後文案的分享文字時，自動擷取純網址填回輸入框"""

        def _clean_after_paste() -> None:
            try:
                if isinstance(widget, tk.Text):
                    raw = widget.get("1.0", "end-1c")
                    urls = parse_urls_from_text(raw)
                    if not urls:
                        return
                    cleaned = "\n".join(urls)
                    norm_raw = "\n".join(ln.strip() for ln in raw.splitlines() if ln.strip())
                    if norm_raw != cleaned:
                        widget.delete("1.0", "end")
                        widget.insert("1.0", cleaned + "\n")
                        if log_fn:
                            log_fn(tr_log(f"[自動擷取網址] 已濾除分享文案，保留 {len(urls)} 筆網址：{urls[0]}"))
                elif isinstance(widget, (tk.Entry, ttk.Entry)):
                    raw = widget.get()
                    first = extract_first_url(raw)
                    if first and raw.strip() != first:
                        self.url_var.set(first)
                        if log_fn:
                            log_fn(tr_log(f"[自動擷取網址] 已濾除分享文案，保留網址：{first}"))
            except Exception:
                pass

        widget.bind("<<Paste>>", lambda _e: self.after_idle(_clean_after_paste), add="+")

    def _build_generic_download_tab(self, parent: ttk.Frame) -> None:
        """分頁 2：全平台純下載影片（YouTube / B站 / Twitch / FB / X / IG / Threads / 微博 / 抖音）"""
        self.generic_out_dir_var = tk.StringVar(value=str((Path(__file__).resolve().parent / "video_downloads").resolve()))
        self.generic_quality_var = tk.StringVar(value="最高畫質 MP4（預設）")
        self.generic_range_start_var = tk.StringVar()
        self.generic_range_end_var = tk.StringVar()
        self._generic_segments: List[tuple[Optional[int], Optional[int]]] = []
        self.generic_segments_var = tk.StringVar(value="（尚未加入多段；單段可直接填上方開始／結束即可）")
        self.generic_status_var = tk.StringVar(value="待命")
        self.generic_progress_var = tk.DoubleVar(value=0.0)

        url_frame = ttk.LabelFrame(
            parent,
            text="1. 貼上影片網址（支援 YouTube / B站 / Twitch / FB / X / IG / Threads / 微博 / 抖音；下載中可隨時貼新網址加入佇列）",
        )
        url_frame.pack(fill="x", padx=8, pady=(6, 3))

        self.generic_url_text = scrolledtext.ScrolledText(url_frame, height=3, font=("Consolas", 10))
        self.generic_url_text.pack(fill="x", padx=8, pady=(4, 4))
        self._bind_auto_extract_urls(self.generic_url_text, log_fn=self.log_generic)

        # 操作列與進度條（緊接於網址輸入區正下方，貼完即可按）
        act_bar = ttk.Frame(parent)
        act_bar.pack(fill="x", padx=8, pady=(2, 4))
        self.generic_dl_btn = ttk.Button(act_bar, text="★ 加入並開始下載", command=self.run_generic_download, style="Primary.TButton")
        self.generic_dl_btn.pack(side="left", padx=(2, 6))
        self.generic_stop_btn = ttk.Button(act_bar, text="⏹ 停止下載", command=self.stop_generic_download, state="disabled", style="Danger.TButton")
        self.generic_stop_btn.pack(side="left", padx=(0, 8))
        ttk.Button(act_bar, text="清空網址", command=lambda: self.generic_url_text.delete("1.0", "end")).pack(side="left", padx=(0, 12))
        self.generic_progress_bar = ttk.Progressbar(act_bar, variable=self.generic_progress_var, maximum=100.0, mode="determinate")
        self.generic_progress_bar.pack(
            side="left", fill="x", expand=True
        )

        ttk.Label(parent, textvariable=self.generic_status_var, anchor="w", wraplength=700).pack(
            fill="x", padx=10, pady=(0, 3)
        )

        opt_frame = ttk.LabelFrame(parent, text="2. 下載設定（範圍、畫質與儲存位置）")
        opt_frame.pack(fill="x", padx=8, pady=3)

        # Row 0: 下載範圍（支援 30→000030、0100→000100、開始留空→000000、複數分段）
        ttk.Label(opt_frame, text="下載範圍(選填)：").grid(row=0, column=0, sticky="e", padx=6, pady=3)
        g_rng = ttk.Frame(opt_frame)
        g_rng.grid(row=0, column=1, columnspan=2, sticky="w", padx=4, pady=3)
        ttk.Label(g_rng, text="開始").pack(side="left")
        ttk.Entry(g_rng, textvariable=self.generic_range_start_var, width=14).pack(side="left", padx=(4, 4))
        ttk.Label(g_rng, text="~ 結束").pack(side="left")
        ttk.Entry(g_rng, textvariable=self.generic_range_end_var, width=10).pack(side="left", padx=(4, 6))
        ttk.Button(g_rng, text="＋ 加入分段", command=self._add_generic_range_segment).pack(side="left", padx=(0, 4))
        ttk.Button(g_rng, text="清空範圍", width=10, command=self._clear_generic_ranges).pack(side="left", padx=(0, 8))
        ttk.Label(
            g_rng,
            text="（例 30→000030、0100→000100；開始留空＝000000；可按「＋ 加入分段」或打 30-0100,0200-0330）",
            foreground="#555",
        ).pack(side="left")

        # Row 1: 已加入多段清單
        ttk.Label(opt_frame, text="複數分段清單：").grid(row=1, column=0, sticky="e", padx=6, pady=(0, 3))
        seg_row = ttk.Frame(opt_frame)
        seg_row.grid(row=1, column=1, columnspan=2, sticky="w", padx=4, pady=(0, 3))
        ttk.Label(seg_row, textvariable=self.generic_segments_var, foreground="#1a5fb4").pack(side="left", padx=(0, 8))
        self.generic_rem_seg_btn = ttk.Button(
            seg_row, text="移除最後一段", width=13, state="disabled", command=self._remove_last_generic_segment
        )
        self.generic_rem_seg_btn.pack(side="left")

        # Row 2: 畫質（純影片／音訊，不抓彈幕；檔名於加入佇列前即確認完成）
        ttk.Label(opt_frame, text="畫質 / 格式：").grid(row=2, column=0, sticky="e", padx=6, pady=3)
        q_row = ttk.Frame(opt_frame)
        q_row.grid(row=2, column=1, columnspan=2, sticky="w", padx=4, pady=3)
        _gq_cb = ttk.Combobox(
            q_row,
            textvariable=self.generic_quality_var,
            values=list(GENERIC_QUALITY_MAP.keys()),
            state="readonly",
            width=24,
        )
        _gq_cb.pack(side="left", padx=(0, 10))
        _gq_cb.bind("<<ComboboxSelected>>", lambda _e: self._schedule_save_config(), add="+")
        ttk.Label(q_row, text="（純影片／純音訊不含彈幕；加入佇列前先確認檔名，排隊後自動連下不打斷）", foreground="#555").pack(side="left")

        # Row 3: 儲存位置
        self._add_file_row(opt_frame, 3, "儲存位置：", self.generic_out_dir_var, self._pick_generic_out_dir)

        # 動態下載佇列（滑鼠按住上下拖曳排序；拖到第 1 列或點「⚡ 優先下載此項」立刻停掉慢的改下它）
        q_frame = ttk.LabelFrame(
            parent,
            text=t("ui.queue_drag_hint"),
        )
        q_frame.pack(fill="both", expand=True, padx=8, pady=3)
        qb_box = ttk.Frame(q_frame)
        qb_box.pack(fill="both", expand=True, padx=6, pady=(4, 2))

        q_cols = ("idx", "status", "name", "quality", "note")
        self.generic_queue_tree = ttk.Treeview(qb_box, columns=q_cols, show="headings", height=4, selectmode="extended")
        enable_drag_multi_select(self.generic_queue_tree, exclude_drag=lambda ev: self.generic_queue_tree.identify_column(ev.x) == "#1")
        self.generic_queue_tree.heading("idx", text="#")
        self.generic_queue_tree.heading("status", text="狀態")
        self.generic_queue_tree.heading("name", text="檔案名稱")
        self.generic_queue_tree.heading("quality", text="畫質 / 格式")
        self.generic_queue_tree.heading("note", text="備註")
        self.generic_queue_tree.column("idx", width=34, anchor="center", stretch=False)
        self.generic_queue_tree.column("status", width=72, anchor="center", stretch=False)
        self.generic_queue_tree.column("name", width=410, anchor="w")
        self.generic_queue_tree.column("quality", width=155, anchor="center", stretch=False)
        self.generic_queue_tree.column("note", width=180, anchor="w")

        q_scroll = ttk.Scrollbar(qb_box, orient="vertical", command=self.generic_queue_tree.yview)
        self.generic_queue_tree.configure(yscrollcommand=q_scroll.set)
        self.generic_queue_tree.pack(side="left", fill="both", expand=True)
        q_scroll.pack(side="right", fill="y")
        self.generic_queue_tree.bind("<ButtonPress-1>", self._on_generic_queue_press)
        self.generic_queue_tree.bind("<B1-Motion>", self._on_generic_queue_drag)
        self.generic_queue_tree.bind("<ButtonRelease-1>", self._on_generic_queue_release)
        self.generic_queue_tree.bind("<Button-3>", self._on_generic_queue_right_click)
        bind_tree_standard_shortcuts(
            self.generic_queue_tree,
            on_delete=self._remove_selected_generic_task,
        )

        q_ctrl = ttk.Frame(q_frame)
        q_ctrl.pack(fill="x", padx=6, pady=(0, 4))
        ttk.Button(q_ctrl, text="⚡ 立即改下此項（先停目前）", command=self._prioritize_selected_generic_task).pack(side="left", padx=(0, 6))
        ttk.Button(q_ctrl, text="▶ 接續剩餘 / 重試", command=self._retry_failed_generic_tasks).pack(side="left", padx=(0, 6))
        ttk.Button(q_ctrl, text="移除選取", command=self._remove_selected_generic_task).pack(side="left", padx=(0, 6))
        ttk.Button(q_ctrl, text="🧹 清除剩餘進度", command=self._clear_pending_generic_tasks).pack(side="left")

        # 下載歷史紀錄與執行日誌並排顯示（省垂直空間且同時好觀看）
        g_bottom_row = ttk.Frame(parent)
        g_bottom_row.pack(fill="both", expand=True, padx=12, pady=(4, 6))
        g_bottom_row.columnconfigure(0, weight=4)
        g_bottom_row.columnconfigure(1, weight=3, minsize=380)
        g_bottom_row.rowconfigure(0, weight=1)

        hist_frame = ttk.LabelFrame(g_bottom_row, text="4. 下載歷史紀錄（重開保留｜Ctrl/Shift 多選｜雙擊開啟，右鍵或 ⋮ 操作）")
        hist_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        h_box = ttk.Frame(hist_frame)
        h_box.pack(fill="both", expand=True, padx=6, pady=4)

        h_cols = ("idx", "status", "file", "url", "more")
        self.generic_tree = ttk.Treeview(h_box, columns=h_cols, show="headings", height=4, selectmode="extended")
        enable_drag_multi_select(self.generic_tree)
        self.generic_tree.heading("idx", text="#")
        self.generic_tree.heading("status", text="狀態")
        self.generic_tree.heading("file", text="儲存檔案 / 資料夾")
        self.generic_tree.heading("url", text="來源網址")
        self.generic_tree.heading("more", text="⋮")
        self.generic_tree.column("idx", width=36, anchor="center", stretch=False)
        self.generic_tree.column("status", width=78, anchor="center", stretch=False)
        self.generic_tree.column("file", width=340, anchor="w")
        self.generic_tree.column("url", width=380, anchor="w")
        self.generic_tree.column("more", width=34, anchor="center", stretch=False)

        h_scroll = ttk.Scrollbar(h_box, orient="vertical", command=self.generic_tree.yview)
        self.generic_tree.configure(yscrollcommand=h_scroll.set)
        self.generic_tree.pack(side="left", fill="both", expand=True)
        h_scroll.pack(side="right", fill="y")
        self.generic_tree.bind("<Double-1>", self._on_generic_tree_double_click)
        self.generic_tree.bind("<Button-1>", self._on_generic_tree_click)
        self.generic_tree.bind("<Button-3>", self._on_generic_tree_right_click)
        self.generic_tree.bind("<Delete>", lambda _e: self._generic_sel_delete())
        self.generic_tree.bind("<BackSpace>", lambda _e: self._generic_sel_delete())
        self._bind_tree_select_all(self.generic_tree)

        # 分頁 4 專屬執行日誌（與歷史紀錄並排）
        g_log_frame = ttk.LabelFrame(g_bottom_row, text="執行日誌（全平台純下載影片）")
        g_log_frame.grid(row=0, column=1, sticky="nsew")
        self.generic_log_box = scrolledtext.ScrolledText(g_log_frame, state="disabled", height=6, width=34, font=("Consolas", 9))
        self.generic_log_box.pack(fill="both", expand=True, padx=6, pady=4)

    def _bind_tree_select_all(self, tree: ttk.Treeview) -> None:
        """為 Treeview 綁定 Ctrl+A 全選快捷鍵"""
        def _sel_all(_event: tk.Event) -> str:
            items = tree.get_children()
            if items:
                tree.selection_set(items)
            return "break"

        tree.bind("<Control-a>", _sel_all)
        tree.bind("<Control-A>", _sel_all)

    def _action_open_in_folder(self, target: Path) -> None:
        """在檔案總管／Finder 打開目標位置（跨 Windows / macOS / Linux）"""
        if not target or not target.exists():
            messagebox.showwarning(tr_log("提示"), tr_log("找不到該檔案或資料夾（可能已被移動或刪除）。"))
            return
        resolved = target.resolve()
        try:
            if os.name == "nt":
                c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if resolved.is_file():
                    subprocess.Popen(["explorer", "/select,", str(resolved)], creationflags=c_flags)
                else:
                    subprocess.Popen(["explorer", str(resolved)], creationflags=c_flags)
            elif sys.platform == "darwin":
                if resolved.is_file():
                    subprocess.Popen(["open", "-R", str(resolved)])
                else:
                    subprocess.Popen(["open", str(resolved)])
            else:
                subprocess.Popen(["xdg-open", str(resolved.parent if resolved.is_file() else resolved)])
        except Exception as exc:
            messagebox.showerror(tr_log("開啟失敗"), str(exc))

    def _action_copy_url(self, url: str, logger: Callable[[str], None]) -> None:
        u = (url or "").strip()
        if not u:
            messagebox.showinfo(tr_log("提示"), tr_log("找不到此檔案對應的原始連結。"))
            return
        self.clipboard_clear()
        self.clipboard_append(u)
        self.update_idletasks()
        logger(tr_log(f"[已複製連結] {u}"))

    def _action_open_url_in_browser(self, url: str) -> None:
        u = (url or "").strip()
        if not u:
            messagebox.showinfo(tr_log("提示"), tr_log("找不到此檔案對應的原始連結。"))
            return
        webbrowser.open(u)

    def _action_delete_path(self, target: Path, logger: Callable[[str], None]) -> bool:
        if not target or not target.exists():
            messagebox.showinfo(tr_log("提示"), tr_log("該檔案或資料夾已不存在。"))
            return False
        kind = "整個資料夾（含內部檔案）" if target.is_dir() else "檔案"
        if not messagebox.askyesno(tr_log("確認刪除"), tr_log(f"確定要永久刪除以下{kind}嗎？\n\n{target}")):
            return False
        try:
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
            logger(tr_log(f"[已刪除] {target}"))
            return True
        except PermissionError as exc:
            messagebox.showerror(
                tr_log("刪除失敗（檔案使用中）"),
                tr_log(f"無法刪除：{target}\n\n檔案可能正被播放器或其他程式開啟中，請先關閉後再試。\n({exc})"),
            )
            return False
        except Exception as exc:
            messagebox.showerror(tr_log("刪除失敗"), tr_log(f"無法刪除：{target}\n{exc}"))
            return False

    def _action_copy_urls(self, urls: List[str], logger: Callable[[str], None]) -> None:
        cleaned = [u.strip() for u in urls if (u or "").strip()]
        if not cleaned:
            messagebox.showinfo(tr_log("提示"), tr_log("選取項目中找不到對應的原始連結。"))
            return
        if len(cleaned) == 1:
            self._action_copy_url(cleaned[0], logger)
            return
        # 去重保序
        unique_urls = list(dict.fromkeys(cleaned))
        self.clipboard_clear()
        self.clipboard_append("\n".join(unique_urls))
        self.update_idletasks()
        logger(tr_log(f"[已批次複製連結] 共 {len(unique_urls)} 筆連結已複製至剪貼簿。"))

    def _action_open_urls_in_browser(self, urls: List[str]) -> None:
        cleaned = list(dict.fromkeys(u.strip() for u in urls if (u or "").strip()))
        if not cleaned:
            messagebox.showinfo(tr_log("提示"), tr_log("選取項目中找不到對應的原始連結。"))
            return
        if len(cleaned) == 1:
            self._action_open_url_in_browser(cleaned[0])
            return
        if len(cleaned) > 10:
            if not messagebox.askyesno(tr_log("確認批次開啟"), tr_log(f"已選取 {len(cleaned)} 筆連結，確定要全部在瀏覽器開啟嗎？")):
                return
        for u in cleaned:
            webbrowser.open(u)

    def _action_delete_paths(self, targets: List[Path], logger: Callable[[str], None]) -> List[Path]:
        """單筆或多筆確認刪除，回傳實際刪除成功（或原本已不存在）的路徑清單"""
        existing = [p for p in targets if p and p.exists()]
        if not existing:
            messagebox.showinfo(tr_log("提示"), tr_log("選取的檔案或資料夾已不存在。"))
            return []
        if len(existing) == 1:
            return [existing[0]] if self._action_delete_path(existing[0], logger) else []
        preview = "\n".join(f"• {p.name}" for p in existing[:8])
        if len(existing) > 8:
            preview += f"\n... 以及其他 {len(existing) - 8} 個項目"
        if not messagebox.askyesno(tr_log("確認批次刪除"), tr_log(f"確定要永久刪除以下 {len(existing)} 個檔案／資料夾嗎？\n\n{preview}")):
            return []
        deleted: List[Path] = []
        failed: List[str] = []
        for target in existing:
            try:
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
                deleted.append(target)
                logger(tr_log(f"[已刪除] {target}"))
            except Exception as exc:
                failed.append(f"{target.name}（{exc}）")
        if failed:
            messagebox.showwarning(
                tr_log("部分刪除失敗"),
                tr_log(f"已刪除 {len(deleted)} 筆，另有 {len(failed)} 筆無法刪除（可能正被開啟中）：\n" + "\n".join(failed[:5])),
            )
        return deleted

    def _show_item_context_menu(
        self,
        event: tk.Event,
        on_open_folder: Callable[[], None],
        on_copy_url: Callable[[], None],
        on_open_url: Callable[[], None],
        on_delete: Callable[[], None],
        count: int = 1,
    ) -> None:
        suffix = f"（已選 {count} 筆）" if count > 1 else ""
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label=tr_text(f"📂 開啟所在資料夾{suffix}"), command=on_open_folder)
        menu.add_command(label=tr_text(f"複製原連結{suffix}"), command=on_copy_url)
        menu.add_command(label=tr_text(f"在瀏覽器中打開連結{suffix}"), command=on_open_url)
        menu.add_separator()
        menu.add_command(label=tr_text(f"刪除檔案{suffix}"), command=on_delete)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    # --- 分頁 1 原片操作（不含 Clip） ---
    def _get_current_vod_source_url(self) -> str:
        if self._current_vod_url:
            return self._current_vod_url
        v_str = self.video_var.get().strip()
        if not v_str:
            return ""
        vp = Path(v_str)
        if vp.parent.is_dir():
            info_f = vp.parent / f"{vp.stem}.info.json"
            if not info_f.is_file():
                info_f = next(vp.parent.glob("*.info.json"), Path())
            if info_f.is_file():
                try:
                    d = json.loads(info_f.read_text(encoding="utf-8", errors="ignore"))
                    u = str(d.get("webpage_url") or d.get("original_url") or "").strip()
                    if u:
                        return u
                except Exception:
                    pass
        return ""

    def _on_vod_more_click(self) -> None:
        """分頁 1 點選原片右側 ⋮ 按鈕彈出動作選單（依有無本機原片與來源網址自動鎖定不可用項目）"""
        v_str = self.video_var.get().strip()
        has_local_media = bool(v_str and Path(v_str).exists())
        has_src_url = bool(self._get_current_vod_source_url())

        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label=tr_text("選擇外部影片 (.mp4)..."), command=self._pick_video)
        menu.add_separator()
        menu.add_command(
            label=tr_text("📂 開啟所在資料夾"),
            command=self._vod_open_folder,
            state="normal" if has_local_media else "disabled",
        )
        menu.add_command(
            label=tr_text("複製原連結"),
            command=self._vod_copy_url,
            state="normal" if has_src_url else "disabled",
        )
        menu.add_command(
            label=tr_text("在瀏覽器中打開連結"),
            command=self._vod_open_url,
            state="normal" if has_src_url else "disabled",
        )
        menu.add_separator()
        menu.add_command(
            label=tr_text("刪除原片檔案"),
            command=self._vod_delete_file,
            state="normal" if has_local_media else "disabled",
        )
        try:
            x = self.vod_more_btn.winfo_rootx()
            y = self.vod_more_btn.winfo_rooty() + self.vod_more_btn.winfo_height()
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _load_download_history(self) -> None:
        """載入跨次保留的下載歷史紀錄（並自動掃描目前下載資料夾內所有檔案與大量下載子資料夾）"""
        self._url_map_by_path: dict[str, str] = {}
        if DOWNLOAD_HISTORY_PATH.is_file():
            try:
                data = json.loads(DOWNLOAD_HISTORY_PATH.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(data, dict):
                    for key in ("generic", "media"):
                        for item in (data.get(key) or [])[-DOWNLOAD_HISTORY_MAX_PER_TAB:]:
                            if isinstance(item, dict) and item.get("file") and item.get("url"):
                                try:
                                    norm = str(Path(str(item["file"])).resolve()).lower()
                                    self._url_map_by_path[norm] = str(item["url"]).strip()
                                except Exception:
                                    pass
            except Exception:
                pass
        self._sync_folder_history("generic")
        self._sync_folder_history("media")

    def _auto_refresh_histories(self, *, debounce_sec: float = 0.9) -> None:
        """視窗切回焦點或切換分頁時自動同步目前分頁的磁碟資料夾（具節流），避免非相關分頁重複掃碟卡頓"""
        if getattr(self, "_shutdown_started", False):
            return
        try:
            if self.state() == "withdrawn":
                return
        except tk.TclError:
            return
        now = time.monotonic()
        if debounce_sec > 0 and (now - self._last_folder_sync_ts) < debounce_sec:
            return
        self._last_folder_sync_ts = now
        try:
            sel_id = str(self.notebook.select() or "")
        except Exception:
            sel_id = ""
        if sel_id == str(getattr(self, "_dl_tab", "")):
            self._sync_folder_history("generic", force=False)
        elif sel_id == str(getattr(self, "_media_tab", "")):
            self._sync_folder_history("media", force=False)
        elif sel_id == str(getattr(self, "_vod_tab", "")):
            self._check_loaded_media_existence()

    def _clear_media_preview_if_needed(self, deleted_paths: Optional[Sequence[Path]] = None) -> None:
        """釋放分頁 5 圖片預覽區參照（避免 Windows 檔案鎖定或殘留已刪圖片縮圖）。"""
        cur_preview = getattr(self, "_media_preview_path", None)
        if cur_preview is None and not hasattr(self, "media_preview_label"):
            return
        should_clear = False
        if cur_preview is not None:
            cur_p = Path(cur_preview)
            if not cur_p.is_file():
                should_clear = True
            elif deleted_paths:
                try:
                    cur_norm = os.path.normcase(str(cur_p.resolve()))
                except OSError:
                    cur_norm = os.path.normcase(str(cur_p))
                for dp in deleted_paths:
                    try:
                        dp_norm = os.path.normcase(str(Path(dp).resolve()))
                    except OSError:
                        dp_norm = os.path.normcase(str(dp))
                    if cur_norm == dp_norm or cur_norm.startswith(dp_norm + os.sep):
                        should_clear = True
                        break
        elif deleted_paths is None:
            should_clear = True
        if should_clear:
            self._media_preview_path = None
            self._media_preview_photo = None
            lbl = getattr(self, "media_preview_label", None)
            if lbl is not None:
                try:
                    if lbl.winfo_exists():
                        lbl.configure(image="", text="")
                except tk.TclError:
                    pass

    def _sync_folder_history(self, tab: str, force: bool = True) -> bool:
        """掃描指定分頁的儲存位置資料夾，即時反映新增／外部刪除，並將失效紀錄同步自 download_history.json 清除。"""
        if tab == "generic":
            out_dir = Path(self.generic_out_dir_var.get().strip() or (Path(__file__).resolve().parent / "video_downloads"))
            tree = self.generic_tree
            hist_list = self._generic_dl_history
        else:
            out_dir = Path(self.media_out_dir_var.get().strip() or (Path(__file__).resolve().parent / "image_downloads"))
            tree = self.media_tree
            hist_list = self._media_dl_history

        prev_keys: set[str] = set()
        for s_old, _u_old, p_old in hist_list:
            if s_old != "_deleted" and p_old and str(p_old) not in ("", "."):
                try:
                    prev_keys.add(str(Path(p_old).resolve()).lower())
                except OSError:
                    prev_keys.add(str(p_old).lower())

        entries: List[tuple[float, str, str, Path]] = []
        sig_items: List[tuple[str, int]] = []
        cur_keys: set[str] = set()
        if out_dir.is_dir():
            try:
                base_resolved = str(out_dir.resolve()).lower()
            except OSError:
                base_resolved = str(out_dir).lower()
            try:
                with os.scandir(out_dir) as it:
                    for de in it:
                        name = de.name
                        if name.startswith(".") or name.endswith(".part") or name.endswith(".ytdl"):
                            continue
                        try:
                            st = de.stat(follow_symlinks=False)
                            mtime = st.st_mtime
                        except OSError:
                            mtime = 0.0
                        norm = os.path.join(base_resolved, name.lower())
                        cur_keys.add(norm)
                        url = self._url_map_by_path.get(norm, "")
                        p = Path(de.path)
                        if de.is_dir(follow_symlinks=False):
                            try:
                                with os.scandir(de.path) as sub_it:
                                    cnt = sum(1 for f in sub_it if f.is_file(follow_symlinks=False) and not f.name.endswith(".part"))
                            except OSError:
                                cnt = 0
                            status = f"資料夾({cnt})"
                            sig_items.append((name, cnt))
                        else:
                            status = "已完成"
                            sig_items.append((name, int(mtime)))
                        entries.append((mtime, status, url, p))
            except OSError:
                pass

        removed_keys = prev_keys - cur_keys
        sig = tuple(sorted(sig_items))
        if not force and not removed_keys and self._folder_sig_cache.get(tab) == sig:
            if tab == "media":
                self._clear_media_preview_if_needed()
            return False
        self._folder_sig_cache[tab] = sig

        for rk in removed_keys:
            self._url_map_by_path.pop(rk, None)

        entries.sort(key=lambda x: x[0], reverse=True)
        hist_list.clear()
        for item in tree.get_children():
            tree.delete(item)

        for idx, (_mt, status, url, p) in enumerate(entries[:DOWNLOAD_HISTORY_MAX_PER_TAB]):
            hist_list.append((status, url, p))
            disp_name = f"📁 {p.name}" if p.is_dir() else p.name
            tree.insert("", "end", iid=str(idx), values=(f"{idx + 1:02d}", status, disp_name, url or "（本機既有檔案）", "⋮"))

        if tab == "media":
            self._clear_media_preview_if_needed()
        if removed_keys:
            self._save_download_history()
        return bool(removed_keys)

    def sync_tab_histories_and_prune_missing(self) -> dict[str, bool]:
        """一次同步分頁 4 影片歷史與分頁 5 圖片歷史（含預覽釋放與持久化清除失效紀錄）。"""
        gen_changed = self._sync_folder_history("generic", force=True)
        med_changed = self._sync_folder_history("media", force=True)
        return {"generic_pruned": gen_changed, "media_pruned": med_changed}

    def _check_loaded_media_existence(self) -> bool:
        """檢查分頁 1 目前載入的本機影片／彈幕是否已遭外部刪除，若已消失則即時更新狀態提示。"""
        v_raw = self.video_var.get().strip() if hasattr(self, "video_var") else ""
        c_raw = self.chat_var.get().strip() if hasattr(self, "chat_var") else ""
        missing_parts: List[str] = []
        if v_raw and not Path(v_raw).is_file():
            missing_parts.append(t("tab1.asset_video_missing"))
        if c_raw and not Path(c_raw).is_file():
            missing_parts.append(t("tab1.asset_chat_missing"))
        if missing_parts:
            notice = t("tab1.loaded_media_missing_notice", items="、".join(missing_parts))
            if hasattr(self, "asset_status_var"):
                self.asset_status_var.set(notice)
            if hasattr(self, "status_var"):
                self.status_var.set(notice)
            return True
        return False

    def _save_download_history(self) -> None:
        try:
            DOWNLOAD_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
            for s, u, p in self._generic_dl_history + self._media_dl_history:
                if s != "_deleted" and u and str(p) not in ("", "."):
                    try:
                        self._url_map_by_path[str(p.resolve()).lower()] = u
                    except Exception:
                        pass
            payload = {
                "generic": [
                    {"status": s, "url": u, "file": str(p) if str(p) != "." else ""}
                    for s, u, p in self._generic_dl_history[-DOWNLOAD_HISTORY_MAX_PER_TAB:]
                    if s != "_deleted" and str(p) not in ("", ".")
                ],
                "media": [
                    {"status": s, "url": u, "file": str(p) if str(p) != "." else ""}
                    for s, u, p in self._media_dl_history[-DOWNLOAD_HISTORY_MAX_PER_TAB:]
                    if s != "_deleted" and str(p) not in ("", ".")
                ],
            }
            _atomic_write_text(DOWNLOAD_HISTORY_PATH, json.dumps(payload, ensure_ascii=False, indent=2))
            rp = getattr(self, "relay_pipeline", None)
            if rp is not None:
                rp.notify_download_completed()
        except Exception as exc:
            try:
                self.log(tr_log(f"[警告] 儲存下載歷史失敗（{DOWNLOAD_HISTORY_PATH.name}）：{exc}"))
            except Exception:
                pass

    def _vod_open_folder(self) -> None:
        v_str = self.video_var.get().strip()
        if not v_str:
            messagebox.showinfo(tr_log("提示"), tr_log("尚未載入原始直播影片。"))
            return
        self._action_open_in_folder(Path(v_str))

    def _vod_copy_url(self) -> None:
        self._action_copy_url(self._get_current_vod_source_url(), self.log)

    def _vod_open_url(self) -> None:
        self._action_open_url_in_browser(self._get_current_vod_source_url())

    def _vod_delete_file(self) -> None:
        v_str = self.video_var.get().strip()
        if not v_str:
            messagebox.showinfo(tr_log("提示"), tr_log("尚未載入原始直播影片。"))
            return
        vp = Path(v_str)
        if self._action_delete_path(vp, self.log):
            self.video_var.set("")
            self._current_vod_url = ""
            self._update_asset_status_label()

    # --- 分頁 2 選取項操作 ---
    def _get_selected_generic_entries(self) -> List[tuple[str, str, str, Path]]:
        sel = self.generic_tree.selection()
        if not sel:
            messagebox.showinfo(tr_log("提示"), tr_log("請先在下載歷史清單中點選至少一個項目。"))
            return []
        out: List[tuple[str, str, str, Path]] = []
        for iid in sel:
            try:
                idx = int(iid)
            except ValueError:
                continue
            if 0 <= idx < len(self._generic_dl_history):
                status, url, fpath = self._generic_dl_history[idx]
                out.append((iid, status, url, fpath))
        return out

    def _generic_sel_open_folder(self) -> None:
        items = self._get_selected_generic_entries()
        if not items:
            return
        if len(items) == 1:
            self._action_open_in_folder(items[0][3])
            return
        opened: set[str] = set()
        for _iid, _st, _u, fp in items:
            if not fp or not fp.exists():
                continue
            folder = fp.resolve() if fp.is_dir() else fp.resolve().parent
            key = str(folder).lower()
            if key not in opened:
                opened.add(key)
                self._action_open_in_folder(folder)

    def _generic_sel_copy_url(self) -> None:
        items = self._get_selected_generic_entries()
        if items:
            self._action_copy_urls([it[2] for it in items], self.log_generic)

    def _generic_sel_open_url(self) -> None:
        items = self._get_selected_generic_entries()
        if items:
            self._action_open_urls_in_browser([it[2] for it in items])

    def _generic_sel_delete(self) -> None:
        items = self._get_selected_generic_entries()
        if not items:
            return
        deleted_set = {_download_history_path_key(p) for p in self._action_delete_paths([it[3] for it in items], self.log_generic)}
        if not deleted_set:
            return
        _mark_deleted_download_history(self._generic_dl_history, deleted_set)
        for key in deleted_set:
            self._url_map_by_path.pop(key, None)
        self._sync_folder_history("generic", force=True)
        self._save_download_history()

    def _on_generic_tree_click(self, event: tk.Event) -> Optional[str]:
        col = self.generic_tree.identify_column(event.x)
        row = self.generic_tree.identify_row(event.y)
        if row and col == "#5":
            cur_sel = self.generic_tree.selection()
            if row not in cur_sel:
                self.generic_tree.selection_set(row)
                cur_sel = (row,)
            self._show_item_context_menu(
                event,
                self._generic_sel_open_folder,
                self._generic_sel_copy_url,
                self._generic_sel_open_url,
                self._generic_sel_delete,
                count=len(cur_sel),
            )
            return "break"
        return None

    def _on_generic_tree_right_click(self, event: tk.Event) -> None:
        row = self.generic_tree.identify_row(event.y)
        if row:
            cur_sel = self.generic_tree.selection()
            if row not in cur_sel:
                self.generic_tree.selection_set(row)
                cur_sel = (row,)
            self._show_item_context_menu(
                event,
                self._generic_sel_open_folder,
                self._generic_sel_copy_url,
                self._generic_sel_open_url,
                self._generic_sel_delete,
                count=len(cur_sel),
            )

    def _pick_generic_out_dir(self) -> None:
        p = filedialog.askdirectory()
        if p:
            self.generic_out_dir_var.set(p)
            self._save_config()
            self._sync_folder_history("generic", force=True)

    def _on_generic_tree_double_click(self, _event: object = None) -> None:
        sel = self.generic_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self._generic_dl_history):
            fpath = self._generic_dl_history[idx][2]
            if fpath.exists():
                try:
                    resolved = fpath.resolve()
                    if os.name == "nt":
                        if resolved.is_dir():
                            subprocess.Popen(
                                ["explorer", str(resolved)],
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            )
                        else:
                            os.startfile(str(resolved))  # type: ignore[attr-defined]
                    else:
                        subprocess.Popen(["xdg-open", str(resolved)])
                except Exception as exc:
                    messagebox.showerror(tr_log("開啟失敗"), str(exc))

    def _set_generic_progress(self, percent: Optional[float], status: str) -> None:
        pct = -1.0 if percent is None else float(percent)
        def _upd() -> None:
            bar = self.generic_progress_bar
            if pct < 0:
                if str(bar.cget("mode")) != "indeterminate":
                    bar.stop()
                    bar.configure(mode="indeterminate")
                    bar.start(12)
                self.generic_status_var.set(status)
            else:
                if str(bar.cget("mode")) == "indeterminate":
                    bar.stop()
                    bar.configure(mode="determinate")
                value = max(0.0, min(100.0, pct))
                self.generic_progress_var.set(value)
                self.generic_status_var.set(f"{status} ({value:.0f}%)")
        self.after(0, _upd)

    def _append_generic_history(self, status: str, url: str, fpath: Path, persist: bool = True) -> None:
        if threading.current_thread() is not threading.main_thread():
            try:
                self.after(0, lambda: self._append_generic_history(status, url, fpath, persist))
            except (tk.TclError, RuntimeError):
                pass
            return
        if fpath and str(fpath) not in ("", ".") and url:
            try:
                self._url_map_by_path[str(fpath.resolve()).lower()] = url
            except Exception:
                pass
        if persist and fpath and fpath.exists():
            self._generic_dl_history.insert(0, (status, url, fpath))
            self._save_download_history()
            self.after(0, lambda: self._sync_folder_history("generic"))
            return
        idx = len(self._generic_dl_history)
        self._generic_dl_history.append((status, url, fpath))
        def _ins() -> None:
            disp = f"📁 {fpath.name}" if fpath.is_dir() else (fpath.name if fpath.name else "-")
            self.generic_tree.insert("", "end", iid=str(idx), values=(f"{idx + 1:02d}", status, disp, url, "⋮"))
        _ins()

    def _append_box_log(self, box: scrolledtext.ScrolledText, msg: str) -> None:
        if getattr(self, "_shutdown_started", False):
            return
        rendered = tr_log(msg)

        def _append() -> None:
            try:
                if getattr(self, "_shutdown_started", False) or not self.winfo_exists():
                    return
                if box is None or not box.winfo_exists():
                    return
                box.configure(state="normal")
                box.insert("end", rendered + "\n")
                box.see("end")
                box.configure(state="disabled")
            except (tk.TclError, RuntimeError):
                pass

        try:
            self.after(0, _append)
        except (tk.TclError, RuntimeError):
            pass

    def log_generic(self, msg: str) -> None:
        self._append_box_log(self.generic_log_box, msg)

    def log_media(self, msg: str) -> None:
        self._append_box_log(self.media_log_box, msg)

    def _apply_ui_theme(self, save: bool = True) -> None:
        """即時套用選定的現代主題配色至主視窗與所有已開啟之子視窗。"""
        theme_name = resolve_theme_name(to_canonical_zh(self.ui_theme_var.get()))
        self.ui_theme_var.set(tr_text(theme_name))
        apply_theme(self, theme_name)
        if save:
            self._save_config()

    def _has_any_active_background_task(self) -> bool:
        """檢查目前是否有任何進行中任務（統一委派至 ClipperApp._has_active_background_tasks）。"""
        return ClipperApp._has_active_background_tasks(self)

    def _sync_sheet_window_running_state(self) -> bool:
        """僅於 Tk 主執行緒同步表格批次視窗執行狀態至純 Python 旗標，供背景執行緒安全讀取。"""
        sheet_win = getattr(self, "_sheet_window", None)
        if sheet_win is None:
            self._sheet_window_running = False
            return False
        try:
            if not sheet_win.winfo_exists():
                self._sheet_window = None
                self._sheet_window_running = False
                return False
            running = bool(getattr(sheet_win, "_running", False))
            self._sheet_window_running = running
            return running
        except tk.TclError:
            self._sheet_window = None
            self._sheet_window_running = False
            return False

    def _sync_ui_language_lock(self) -> bool:
        """依目前背景任務狀態即時鎖定／解鎖語言切換下拉選單（有任務時設為 disabled，歸零後自動恢復）。"""
        ClipperApp._sync_sheet_window_running_state(self)
        busy = self._has_any_active_background_task()
        cb = getattr(self, "ui_lang_cb", None)
        if cb is not None:
            try:
                if cb.winfo_exists():
                    target_state = "disabled" if busy else "readonly"
                    if str(cb.cget("state")) != target_state:
                        cb.configure(state=target_state)
            except Exception:
                pass
        return busy

    def _poll_ui_language_lock(self) -> None:
        """定期檢查任務狀態並同步更新語言切換選單鎖定狀態（結束時自動停止）。"""
        if getattr(self, "_shutdown_started", False):
            return
        try:
            if not self.winfo_exists():
                return
            self._sync_ui_language_lock()
            self.after(1000, self._poll_ui_language_lock)
        except (tk.TclError, RuntimeError):
            pass

    def _show_lang_lock_tooltip(self, widget: tk.Misc) -> None:
        if not self._has_any_active_background_task():
            return
        self._hide_lang_lock_tooltip()
        try:
            tip = tk.Toplevel(self)
            tip.wm_overrideredirect(True)
            tip.attributes("-topmost", True)
            x = widget.winfo_rootx() - 80
            y = widget.winfo_rooty() + widget.winfo_height() + 4
            tip.wm_geometry(f"+{max(8, x)}+{y}")
            lbl = tk.Label(
                tip,
                text=t("msg.lang_locked_tip"),
                bg="#1f2937",
                fg="#f9fafb",
                font=("Microsoft JhengHei UI", 8),
                padx=8,
                pady=4,
                relief="solid",
                bd=1,
            )
            lbl.pack()
            self._lang_lock_tip = tip
        except Exception:
            pass

    def _hide_lang_lock_tooltip(self) -> None:
        tip = getattr(self, "_lang_lock_tip", None)
        self._lang_lock_tip = None
        if tip is not None:
            try:
                if tip.winfo_exists():
                    tip.destroy()
            except Exception:
                pass

    def _poll_pending_ui_language(self) -> None:
        """若曾於任務中切換語言，於任務全數結束後自動套用新語系並解鎖選單。"""
        self._sync_ui_language_lock()
        pending = getattr(self, "_pending_ui_language", None)
        if not pending:
            return
        if self._has_any_active_background_task():
            try:
                self.after(1500, self._poll_pending_ui_language)
            except (tk.TclError, RuntimeError):
                pass
            return
        self._pending_ui_language = None
        self.ui_language_var.set(UI_LANGUAGE_LABELS.get(pending, UI_LANGUAGE_LABELS[DEFAULT_LANGUAGE]))
        self._apply_ui_language(save=True, force=True)

    def _apply_ui_language(self, save: bool = True, force: bool = False) -> None:
        """即時套用四國語言（zh-TW / en / ja / ko）至主視窗與所有已開啟之子視窗（不重建元件、不重繪主題）。"""
        lang_code = normalize_language_code(self.ui_language_var.get())
        if not force and self._has_any_active_background_task():
            self._sync_ui_language_lock()
            self._pending_ui_language = lang_code
            if save:
                self._save_config()
            msg = t("msg.lang_deferred")
            try:
                self.status_var.set(msg)
            except Exception:
                pass
            self.log(tr_log(f"[語言切換] {msg}"))
            try:
                self.after(1500, self._poll_pending_ui_language)
            except (tk.TclError, RuntimeError):
                pass
            return

        self._pending_ui_language = None
        set_language(lang_code)
        self.ui_language_var.set(UI_LANGUAGE_LABELS.get(lang_code, UI_LANGUAGE_LABELS[DEFAULT_LANGUAGE]))
        skip_initial_zh_walk = (
            lang_code == DEFAULT_LANGUAGE
            and not getattr(self, "_i18n_applied_once", False)
            and not save
            and not force
        )
        if not skip_initial_zh_walk:
            self._i18n_applied_once = True
            apply_i18n_to_widget_tree(self)
            refresh_glossary = getattr(self, "_refresh_srt_glossary_choices", None)
            if callable(refresh_glossary):
                refresh_glossary()
            refresh_diar = getattr(self, "_refresh_srt_diarize_choices", None)
            if callable(refresh_diar):
                refresh_diar()
            for child in self.winfo_children():
                if isinstance(child, tk.Toplevel):
                    apply_i18n_to_widget_tree(child)
                    if hasattr(child, "refresh_i18n") and callable(getattr(child, "refresh_i18n")):
                        try:
                            child.refresh_i18n()
                        except Exception:
                            pass
        # 同步刷新所有動態狀態切換按鈕（不重置目前開關／解鎖狀態）
        try:
            self._update_auto_group_badge()
        except Exception:
            pass
        try:
            self._update_cloud_cut_btn_label()
        except Exception:
            pass
        try:
            self._sync_ui_button_states()
        except Exception:
            pass
        try:
            self._update_batch_button_label()
        except Exception:
            pass
        try:
            self._refresh_song_split_lock_ui()
        except Exception:
            pass
        try:
            self._reset_overview_info()
        except Exception:
            pass
        try:
            if hasattr(self, "vocal_sep_tab") and self.vocal_sep_tab is not None and hasattr(self.vocal_sep_tab, "refresh_i18n"):
                self.vocal_sep_tab.refresh_i18n()
        except Exception:
            pass
        self._sync_ui_language_lock()
        # 同步寫入瀏覽器插件配對檔（讓插件即時跟隨主程式語言）
        try:
            bridge_cfg_path = Path(__file__).resolve().parent / "browser_extension" / "bridge_config.json"
            port_v = int(self.bridge_port_var.get().strip() or DEFAULT_BRIDGE_PORT) if hasattr(self, "bridge_port_var") else DEFAULT_BRIDGE_PORT
            tok_v = self.bridge_token_var.get().strip() if hasattr(self, "bridge_token_var") else ""
            if tok_v:
                write_bridge_pairing_config(bridge_cfg_path, port_v, tok_v, ui_language=lang_code)
        except Exception:
            pass
        if not skip_initial_zh_walk:
            try:
                self.update_idletasks()
            except Exception:
                pass
        if save:
            self._save_config()

    def _on_toplevel_mapped(self, event: tk.Event) -> None:
        """任何輔助視窗／彈窗首次顯示時自動套用目前主題、語系與 VTPulse 圖示。"""
        w = event.widget
        if not isinstance(w, tk.Toplevel):
            return
        if getattr(w, "_vtp_prepared", False):
            return
        wid = id(w)
        if wid in self._styled_toplevels:
            return
        self._styled_toplevels.add(wid)
        try:
            w.bind("<Destroy>", lambda _e, _id=wid: self._styled_toplevels.discard(_id), add="+")
            if not getattr(w, "_vtp_styled", False):
                style_toplevel_window(w, Path(__file__).resolve().parent)
            if not getattr(w, "_vtp_i18n_applied", False):
                apply_i18n_to_widget_tree(w)
                w._vtp_i18n_applied = True
            if not w.overrideredirect():
                center_window_on_parent(w, self)
        except Exception:
            pass

    def _fit_dialog_to_content(
        self,
        win: tk.Toplevel,
        *,
        min_w: int = 500,
        max_w: int = 700,
        min_h: int = 190,
        max_h: int = 520,
        show: bool = True,
        position: str = "center",
    ) -> None:
        """依彈窗實際內容高度自動調整大小並置中，徹底避免長檔名／多行文字把下方按鈕擠出視窗"""
        try:
            if not getattr(win, "_vtp_styled", False):
                style_toplevel_window(win, Path(__file__).resolve().parent)
            if not getattr(win, "_vtp_i18n_applied", False):
                apply_i18n_to_widget_tree(win)
                win._vtp_i18n_applied = True
        except Exception:
            pass
        win.update_idletasks()
        work_left, work_top, work_right, work_bottom = get_screen_work_area(win)
        work_w = max(1, work_right - work_left)
        work_h = max(1, work_bottom - work_top)
        limit_w = max(1, int(work_w * 0.90))
        limit_h = max(1, int(work_h * 0.85))
        req_content_w = win.winfo_reqwidth() + 16
        req_content_h = win.winfo_reqheight() + 14
        overflow = req_content_w > limit_w or req_content_h > limit_h
        req_w = min(limit_w, max(min(min_w, limit_w), min(max_w, req_content_w)))
        req_h = min(limit_h, max(min(min_h, limit_h), min(max_h, req_content_h)))
        try:
            if overflow:
                win.resizable(True, True)
            win.minsize(min(min_w, req_w), min(min_h, req_h))
        except Exception:
            pass
        if position == "top_right":
            px = work_right - req_w - 20
            py = work_top + 88
            px = max(work_left + 12, min(px, work_right - req_w - 12))
            py = max(work_top + 12, min(py, work_bottom - req_h - 12))
        elif self.winfo_exists() and self.winfo_viewable():
            px = self.winfo_rootx() + (self.winfo_width() - req_w) // 2
            py = self.winfo_rooty() + (self.winfo_height() - req_h) // 2
        else:
            px = work_left + (work_right - work_left - req_w) // 2
            py = work_top + (work_bottom - work_top - req_h) // 2
        px = max(work_left + 12, min(px, max(work_left + 12, work_right - req_w - 12)))
        py = max(work_top + 12, min(py, max(work_top + 12, work_bottom - req_h - 12)))
        win.geometry(f"{req_w}x{req_h}+{px}+{py}")
        try:
            win._vtp_prepared = True
            if show:
                win.deiconify()
        except Exception:
            pass

    def _ask_yt_collection_mode(self, url: str, kind: str) -> str:
        """
        當貼上 YouTube 播放清單或整個頻道網址時詢問處理方式：
        回傳 'single'（僅下載單支）| 'collection'（整個清單／頻道並建立專屬資料夾）| 'cancel'
        """
        result_holder = ["cancel"]
        done_evt = threading.Event()

        def _show() -> tk.Toplevel:
            win = tk.Toplevel(self)
            win.transient(self)
            win.grab_set()
            win.attributes("-topmost", True)

            if kind == "video_in_playlist":
                win.title(tr_text("偵測到 YouTube 播放清單連結"))
                msg = (
                    "您貼上的 YouTube 影片網址屬於一個播放清單：\n"
                    f"{url[:95]}{'...' if len(url) > 95 else ''}\n\n"
                    "請問要只下載這 1 支影片／音訊，還是下載整個播放清單？\n"
                    "（選擇下載整個播放清單時，會自動以清單名稱建立專屬資料夾放入所有檔案）"
                )
            elif kind == "playlist_only":
                win.title(tr_text("確認下載整個 YouTube 播放清單"))
                msg = (
                    "偵測到 YouTube 播放清單網址：\n"
                    f"{url[:95]}{'...' if len(url) > 95 else ''}\n\n"
                    "將自動以播放清單名稱建立專屬資料夾，並依序下載清單內所有影片／音訊。"
                )
            else:
                win.title(tr_text("確認下載整個 YouTube 頻道"))
                msg = (
                    "偵測到 YouTube 頻道網址：\n"
                    f"{url[:95]}{'...' if len(url) > 95 else ''}\n\n"
                    "將使用目前瀏覽器登入權限，下載該頻道所有可觀看的影片／音訊，\n"
                    "並自動以頻道名稱建立專屬資料夾放入所有檔案（下載中可隨時點「停止下載」中止）。"
                )

            btn_row = ttk.Frame(win)
            btn_row.pack(side="bottom", fill="x", padx=16, pady=(6, 12))
            ttk.Label(win, text=msg, justify="left", wraplength=525).pack(side="top", anchor="w", padx=16, pady=(14, 8))

            def _choose(val: str) -> None:
                result_holder[0] = val
                win.destroy()
                done_evt.set()

            win.protocol("WM_DELETE_WINDOW", lambda: _choose("cancel"))
            if kind == "video_in_playlist":
                ttk.Button(btn_row, text="僅下載此影片／音訊", command=lambda: _choose("single")).pack(side="left", padx=(0, 8))
                ttk.Button(btn_row, text="下載整個播放清單（建資料夾）", command=lambda: _choose("collection")).pack(side="left", padx=(0, 8))
            elif kind == "playlist_only":
                ttk.Button(btn_row, text="✓ 下載整個播放清單（建資料夾）", command=lambda: _choose("collection")).pack(side="left", padx=(0, 8))
            else:
                ttk.Button(btn_row, text="✓ 下載整個頻道（建資料夾）", command=lambda: _choose("collection")).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="取消", command=lambda: _choose("cancel")).pack(side="right")
            self._fit_dialog_to_content(win, min_w=540, min_h=195)
            return win

        if threading.current_thread() is threading.main_thread():
            dlg = _show()
            self.wait_window(dlg)
        else:
            self.after(0, _show)
            done_evt.wait()
        return result_holder[0]

    def _active_live_records_snapshot(self) -> List[dict[str, Any]]:
        with self._live_record_lock:
            return list(self._live_record_pool.values())

    def _sync_live_stop_buttons(self) -> None:
        has_live = bool(self._active_live_records_snapshot())
        if hasattr(self, "vod_stop_dl_btn") and self.vod_stop_dl_btn.winfo_exists():
            if has_live or self._vod_cancel_token is not None:
                self.vod_stop_dl_btn.configure(state="normal")
            else:
                self.vod_stop_dl_btn.configure(state="disabled")
        if hasattr(self, "generic_stop_btn") and self.generic_stop_btn.winfo_exists():
            if has_live or self._generic_dl_running:
                self.generic_stop_btn.configure(state="normal")
            else:
                self.generic_stop_btn.configure(state="disabled")

    def _pause_active_vod_for_live(self, active_live_count: int) -> bool:
        """若有一般 VOD 正在下載，優雅暫停並完整保留 .part/.ytdl 斷點檔，禮讓平行直播側錄。"""
        paused_any = False
        g_tok = self._generic_cancel_token
        if g_tok is not None and not g_tok.is_cancelled() and not g_tok.is_graceful_live:
            self._vod_paused_for_live = True
            g_tok.pause_for_live()
            paused_any = True
        if paused_any:
            msg = f"🚨 偵測到進行中直播，已暫停目前 VOD 下載（保留斷點進度），優先啟動平行直播側錄（目前同時側錄 {active_live_count} 場）！"
            self.log(msg)
            self.log_generic(msg)
        return paused_any

    def _maybe_resume_paused_vod_after_live(self) -> None:
        """當平行直播側錄池釋出名額或全部歸零後，接續派發等候名額的直播或自動喚醒暫停禮讓的 VOD 佇列。"""
        active_lives = self._active_live_records_snapshot()
        if active_lives:
            if len(active_lives) < self.MAX_CONCURRENT_LIVE_RECORDS and not getattr(self, "_shutdown_started", False):
                with self._generic_queue_lock:
                    has_waiting_live = any(
                        t.status == "排隊中" and getattr(t, "waiting_live_slot", False)
                        for t in self._generic_tasks
                    )
                if has_waiting_live:
                    self._generic_bridge_restart_requested = True
                    try:
                        self.after(0, self._start_generic_queue_worker)
                    except (tk.TclError, RuntimeError):
                        pass
            return
        resumed_cnt = 0
        pending_cnt = 0
        with self._generic_queue_lock:
            for t in self._generic_tasks:
                if t.status == "已暫停":
                    t.status = "排隊中"
                    t.note = "斷點續傳中..."
                    resumed_cnt += 1
                elif t.status == "排隊中":
                    pending_cnt += 1
        self._vod_paused_for_live = False
        if (resumed_cnt > 0 or pending_cnt > 0) and not getattr(self, "_shutdown_started", False):
            self._generic_bridge_restart_requested = True
            if resumed_cnt > 0:
                msg = "▶️ 所有直播側錄已完成並入庫，自動恢復先前暫停的 VOD 下載任務。"
                self.log(msg)
                self.log_generic(msg)
            try:
                self.after(0, self._refresh_generic_queue_tree)
                self.after(0, self._start_generic_queue_worker)
            except (tk.TclError, RuntimeError):
                pass

    @staticmethod
    def _live_record_output_dir() -> Path:
        """回傳直播素材根目錄；每場直播的錄影另存於其專屬子資料夾。"""
        live_dir = Path(__file__).resolve().parent / "downloads"
        try:
            live_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return live_dir

    @staticmethod
    def _live_record_stream_dir(
        live_root: Path,
        stream_key: str,
        title: str,
        recorded_at: float,
    ) -> Path:
        """建立或重用具安全名稱、日期前綴與 stream_key 標記的直播專屬資料夾。"""
        root = Path(live_root)
        root.mkdir(parents=True, exist_ok=True)
        key = str(stream_key or title or "live-record").strip()
        digest = hashlib.sha256(key.encode("utf-8", errors="ignore")).hexdigest()[:16]
        marker_name = ".vtpulse_live_stream"
        try:
            for child in root.iterdir():
                marker = child / marker_name
                if child.is_dir() and marker.is_file():
                    try:
                        if marker.read_text(encoding="ascii").strip() == digest:
                            return child
                    except (OSError, UnicodeError):
                        continue
        except OSError:
            pass

        try:
            date_tag = datetime.fromtimestamp(float(recorded_at)).strftime("%m%d")
        except (OSError, OverflowError, TypeError, ValueError):
            date_tag = datetime.now().strftime("%m%d")
        safe_title = sanitize_download_title(title, max_len=48) or "直播側錄"
        base_name = sanitize_download_title(f"{date_tag}_{safe_title}_{digest}", max_len=70) or f"{date_tag}_live_{digest}"
        candidate = root / base_name
        index = 2
        while candidate.exists():
            candidate = root / f"{base_name}_{index}"
            index += 1
        candidate.mkdir(parents=True, exist_ok=True)
        try:
            (candidate / marker_name).write_text(digest, encoding="ascii")
        except OSError:
            pass
        return candidate

    def _relocate_live_file_to_library_dir(
        self,
        src: Path,
        *,
        source_url: str = "",
        title: str = "",
        live_session_id: str = "",
        recorded_at: Optional[float] = None,
        source_root: Optional[Path] = None,
    ) -> Path:
        """將直播側錄移入其專屬 downloads 子資料夾；舊登記路徑與一般影片保持原位。"""
        try:
            if not src.is_file():
                return src
            live_root = self._live_record_output_dir().resolve()
            source_path = src.resolve()
            try:
                source_path.relative_to(live_root)
                is_library_source = True
            except ValueError:
                is_library_source = False
            generic_root = (Path(__file__).resolve().parent / "video_downloads").resolve()
            if not is_library_source:
                try:
                    source_path.relative_to(generic_root)
                    is_library_source = True
                except ValueError:
                    pass
            if not is_library_source and source_root is not None:
                try:
                    source_path.relative_to(Path(source_root).resolve())
                    is_library_source = True
                except ValueError:
                    pass
            if not is_library_source:
                return src
            effective_url = str(source_url or "").strip()
            recorded_ts = float(recorded_at) if recorded_at is not None else time.time()
            skey = compute_stream_key(effective_url, live_session_id=live_session_id, recorded_at=recorded_ts)
            target_dir = ClipperApp._live_record_stream_dir(
                live_root, skey, title or src.stem, recorded_ts
            )
            if source_path.parent == target_dir.resolve():
                return src
            dst = target_dir / src.name
            idx = 2
            while dst.exists():
                dst = target_dir / f"{src.stem}_{idx}{src.suffix}"
                idx += 1
            shutil.move(str(src), str(dst))
            return dst
        except OSError as exc:
            self.log_generic(tr_log(f"[直播側錄] 移入直播素材庫失敗，保留原位置（{exc}）"))
            return src

    def _set_max_concurrent_live_records(self, value: Any) -> int:
        clamped = clamp_max_concurrent_live_records(value, default=3)
        self.MAX_CONCURRENT_LIVE_RECORDS = clamped
        self._notify_event_planner_refresh()
        return clamped

    def _notify_event_planner_refresh(self) -> None:
        if getattr(self, "_shutdown_started", False):
            return

        def _refresh() -> None:
            win = getattr(self, "_event_planner_window", None)
            if win is not None:
                try:
                    if win.winfo_exists():
                        win.refresh_view()
                except Exception:
                    pass

        try:
            self.after(0, _refresh)
        except (tk.TclError, RuntimeError):
            pass

    def _start_live_scheduler_if_allowed(self) -> None:
        if getattr(self, "_shutdown_started", False):
            return
        app_name = Path(sys.argv[0] or "").name.lower()
        if (
            os.environ.get("VTPULSE_TEST_MODE", "").strip() == "1"
            or "test_gui_smoke" in app_name
            or "unittest" in sys.modules
            or "pytest" in sys.modules
        ):
            return
        try:
            self.live_scheduler.load()
            self.live_scheduler.start()
        except Exception:
            pass

    def open_event_planner_window(self) -> Any:
        existing = getattr(self, "_event_planner_window", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.refresh_view()
                    existing.lift()
                    existing.focus_force()
                    return existing
            except Exception:
                pass
            self._event_planner_window = None
        from ui_event_planner import EventPlannerWindow

        win = EventPlannerWindow(self)
        self._event_planner_window = win
        return win

    def _on_scheduled_live_triggered(self, item: ScheduledLiveItem) -> tuple[bool, str, str]:
        """排程器偵測開播後觸發：經主執行緒啟動平行側錄池。"""
        done_evt = threading.Event()
        res_box: dict[str, Any] = {"ok": False, "msg": "scheduler_shutdown", "skey": ""}

        def _invoke() -> None:
            try:
                if getattr(self, "_shutdown_started", False):
                    return
                browser = self._get_selected_browser()
                qual_label = self.generic_quality_var.get().strip() or "最高畫質 MP4（預設）"
                skey = compute_stream_key(item.url, recorded_at=time.time())
                relay_idx = int(item.order_index) if (item.project_type == PROJECT_TYPE_RELAY and int(item.order_index or 0) > 0) else 0
                ok, msg = self._start_parallel_live_recording(
                    item.url,
                    quality=qual_label,
                    browser=browser,
                    title=item.title or item.streamer or item.url,
                    uploader=item.streamer,
                    live_from_start=bool(item.live_from_start),
                    live_quality=item.quality,
                    target_group=item.target_group,
                    schedule_item_id=item.id,
                    relay_order_index=relay_idx,
                )
                res_box["ok"] = bool(ok)
                res_box["msg"] = str(msg or "")
                res_box["skey"] = skey if ok else ""
            except Exception as exc:
                res_box["ok"] = False
                res_box["msg"] = str(exc)
            finally:
                done_evt.set()

        if threading.current_thread() is threading.main_thread():
            _invoke()
        else:
            try:
                self.after(0, _invoke)
                done_evt.wait(timeout=10.0)
            except (tk.TclError, RuntimeError):
                return False, "ui_unavailable", ""
        return bool(res_box["ok"]), str(res_box["msg"]), str(res_box["skey"])

    def start_collab_live_records(self, project_id):
        from live_scheduler import PROJECT_TYPE_COLLAB
        if bool(self.local_only_privacy_var.get()) or is_local_only_privacy_enabled():
            return False
        project = self.live_scheduler.get_project(project_id)
        if not project or project.project_type != PROJECT_TYPE_COLLAB:
            return False
        members = [m for m in self.live_scheduler.list_project_items(project_id)
                   if m.capture_strategy == "live_record" and m.status != "recording"]
        active = len(self._active_live_records_snapshot())
        if active + len(members) > self.MAX_CONCURRENT_LIVE_RECORDS:
            from tkinter import messagebox
            if messagebox.askyesno(t("collab.tab"), t("collab.limit")+" "+t("planner.btn_adjust_limit")+"?", parent=self):
                self.open_settings_dialog()
            return False
        self.start_batch_live_records_staggered([
            dict(url=m.url, title=m.title, uploader=m.streamer,
                 live_quality=m.quality, live_from_start=m.live_from_start,
                 schedule_item_id=m.id, target_group=m.target_group)
            for m in members
        ])
        return True

    def start_batch_live_records_staggered(
        self,
        job_specs: Sequence[Mapping[str, Any]],
        *,
        stagger_sec: float = 2.5,
    ) -> int:
        """批次啟動多路直播側錄（預設每路錯峰 2.5 秒非阻塞排程，避免瞬間 CPU／記憶體尖峰與 429 限流）。"""
        specs = [dict(s) for s in (job_specs or ()) if isinstance(s, Mapping) and str(s.get("url") or "").strip()]
        if not specs:
            return 0
        gap_ms = max(0, int(round(float(stagger_sec or 0.0) * 1000.0)))
        for idx, spec in enumerate(specs):
            def _launch_one(sp: dict[str, Any] = spec) -> None:
                if getattr(self, "_shutdown_started", False):
                    return
                self._start_parallel_live_recording(
                    str(sp["url"]).strip(),
                    quality=str(sp.get("quality") or self.generic_quality_var.get().strip() or "最高畫質 MP4（預設）"),
                    browser=sp.get("browser", self._get_selected_browser()),
                    title=str(sp.get("title") or ""),
                    uploader=str(sp.get("uploader") or ""),
                    live_session_id=str(sp.get("live_session_id") or ""),
                    live_from_start=bool(sp.get("live_from_start", False)),
                    live_quality=str(sp.get("live_quality") or "best"),
                    target_group=str(sp.get("target_group") or ""),
                    schedule_item_id=str(sp.get("schedule_item_id") or ""),
                )

            if gap_ms <= 0 or idx == 0:
                _launch_one()
            else:
                try:
                    self.after(idx * gap_ms, _launch_one)
                except (tk.TclError, RuntimeError):
                    break
        return len(specs)

    def _start_parallel_live_recording(
        self,
        url: str,
        *,
        out_dir: Optional[Path] = None,
        quality: str,
        browser: Optional[str],
        title: str = "",
        uploader: str = "",
        live_session_id: str = "",
        live_from_start: bool = False,
        live_quality: str = "best",
        target_group: str = "",
        schedule_item_id: str = "",
        relay_order_index: int = 0,
    ) -> tuple[bool, str]:
        """將進行中直播派發至獨立平行側錄池（預設 3 場，可調整 1～10 場），不進入一般 VOD 單線佇列。
        直播側錄輸出目錄一律導向 downloads/（out_dir 參數僅保留相容，不再沿用 video_downloads/）。"""
        now_ts = time.time()
        record_start_utc = now_ts
        record_start_iso = datetime.fromtimestamp(record_start_utc, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        eff_live_quality = normalize_live_quality_preset(live_quality)
        skey = compute_stream_key(url, live_session_id=live_session_id, recorded_at=now_ts)
        with self._live_record_lock:
            for existing in self._live_record_pool.values():
                if (skey and existing.get("stream_key") == skey) or existing.get("url") == url:
                    return False, f"此場直播已在平行側錄中：{existing.get('title') or url}"
            if len(self._live_record_pool) >= self.MAX_CONCURRENT_LIVE_RECORDS:
                return (
                    False,
                    f"已達平行直播側錄上限（最多同時 {self.MAX_CONCURRENT_LIVE_RECORDS} 場），請先停止其中一場再加入。",
                )
            job_id = uuid.uuid4().hex
            token = DownloadCancelToken()
            token.set_graceful_live(True)
            disp_title = title.strip() or url
            self._live_record_pool[job_id] = {
                "job_id": job_id,
                "url": url,
                "stream_key": skey,
                "title": disp_title,
                "uploader": uploader.strip(),
                "live_session_id": live_session_id.strip(),
                "started_at": now_ts,
                "record_start_utc": record_start_utc,
                "record_start_iso": record_start_iso,
                "live_quality": eff_live_quality,
                "token": token,
                "out_dir": None,
            }
            active_cnt = len(self._live_record_pool)

        try:
            live_root = self._live_record_output_dir()
            out_dir = ClipperApp._live_record_stream_dir(live_root, skey, title or url, now_ts)
            with self._live_record_lock:
                entry = self._live_record_pool.get(job_id)
                if entry is not None:
                    entry["out_dir"] = out_dir
        except Exception as exc:
            with self._live_record_lock:
                self._live_record_pool.pop(job_id, None)
            if hasattr(self, "live_scheduler"):
                self.live_scheduler.sync_sleep_inhibitor()
            return False, f"無法建立直播側錄資料夾：{exc}"

        if hasattr(self, "live_scheduler"):
            if schedule_item_id:
                item = self.live_scheduler.get_item(schedule_item_id)
                if item and item.project_type == "collab":
                    self.live_scheduler.update_collab_item(
                        item.id,
                        actual_start_utc=record_start_utc,
                        offset_source="record_utc",
                        status="recording",
                    )
                    proj = self.live_scheduler.get_project(item.project_id) if item.project_id else None
                    if proj is not None:
                        members = self.live_scheduler.list_project_items(proj.id)
                        anchor = next((m for m in members if m.id == proj.anchor_item_id), None)
                        if anchor is not None:
                            for m in members:
                                off, src = compute_collab_member_offset(anchor, m)
                                self.live_scheduler.update_collab_item(m.id, offset_sec=off, offset_source=src)
            self.live_scheduler.sync_sleep_inhibitor()
        if hasattr(self, "_notify_event_planner_refresh"):
            self._notify_event_planner_refresh()

        # 只要有直播側錄啟動，立即讓一般 VOD 暫停禮讓並保留斷點
        self._pause_active_vod_for_live(active_cnt)
        self.log(tr_log(f"[平行直播側錄] 已啟動獨立側錄（目前同時側錄 {active_cnt}/{self.MAX_CONCURRENT_LIVE_RECORDS} 場）：{disp_title}"))
        self.log_generic(tr_log(f"[平行直播側錄] 已獨立啟動側錄（目前同時 {active_cnt} 場）：{disp_title}"))
        try:
            self.after(0, self._sync_live_stop_buttons)
        except (tk.TclError, RuntimeError):
            pass

        snap_prefer_sl = bool(self.prefer_streamlink_twitch_var.get()) if hasattr(self, "prefer_streamlink_twitch_var") else True
        snap_yt_sb = bool(self.youtube_sponsorblock_var.get()) if hasattr(self, "youtube_sponsorblock_var") else False

        def _live_worker() -> None:
            rec_ok = False
            rec_err = ""
            try:
                safe_live_base = sanitize_filename(disp_title)[:48]
                live_custom_name = f"{safe_live_base}_live_{job_id[:6]}"
                res = download_generic_video(
                    url=url,
                    output_dir=out_dir,
                    quality_label=quality,
                    cookies_from_browser=browser or None,
                    custom_filename=live_custom_name,
                    is_live_hint=True,
                    live_from_start=live_from_start,
                    prefer_streamlink_twitch=snap_prefer_sl,
                    youtube_sponsorblock=snap_yt_sb,
                    live_quality=eff_live_quality,
                    cancel_token=token,
                    log=self.log_generic,
                )
                files_got = res.get("files") or ([Path(res["file"])] if res.get("file") else [])
                final_title = str(res.get("title") or disp_title).strip()
                final_uploader = str(res.get("uploader") or uploader).strip()
                final_sess = str(res.get("live_session_id") or live_session_id).strip()
                saved_any = False
                for f_one in files_got:
                    fp = Path(f_one)
                    if fp.is_file():
                        saved_any = True
                        if schedule_item_id and hasattr(self, "live_scheduler"):
                            item = self.live_scheduler.get_item(schedule_item_id)
                            if item and item.project_type == "collab":
                                clips = list(item.downloaded_clips)
                                clips.append(dict(path=str(fp), highlight_index=0, anchor_start=0.0,
                                                  anchor_end=0.0, dl_start=0.0, dl_end=0.0, title=final_title))
                                self.live_scheduler.update_collab_item(item.id, downloaded_clips=clips)
                                project = self.live_scheduler.get_project(item.project_id)
                                if project:
                                    from live_scheduler import ensure_collab_dir, write_collab_manifest
                                    try:
                                        directory = ensure_collab_dir(project, self._live_record_output_dir())
                                        write_collab_manifest(directory, project, self.live_scheduler.list_project_items(project.id))
                                    except OSError as exc:
                                        self.log_generic(str(exc))
                        # 直播側錄僅歸入本機直播庫，不寫入分頁 4 一般影片下載歷史
                        self._register_stream_file_to_library(
                            fp,
                            url,
                            title=final_title,
                            uploader=final_uploader,
                            kind="live_record",
                            recorded_at=now_ts,
                            live_session_id=final_sess,
                            record_start_utc=record_start_utc,
                            record_start_iso=record_start_iso,
                            target_group=target_group,
                            relay_order_index=relay_order_index,
                        )
                rec_ok = saved_any
                if saved_any and token.user_stopped:
                    done_msg = "⏹ 已手動停止直播側錄，影片已安全存檔並自動歸入本機直播庫"
                    self.log(done_msg)
                    self.log_generic(done_msg)
                else:
                    self.log(tr_log(f"[平行直播側錄] 已完成存檔並自動歸庫：{final_title}"))
            except DownloadCancelledError as exc:
                rec_ok = False
                rec_err = str(exc)
                msg = str(exc) if str(exc).startswith("⏹") else f"⏹ 已手動停止直播側錄：{disp_title}（{exc}）"
                self.log(msg)
                self.log_generic(msg)
            except Exception as exc:
                rec_ok = False
                rec_err = str(exc)
                self.log_generic(tr_log(f"[平行直播側錄] 發生錯誤：{disp_title}（{exc}）"))
            finally:
                with self._live_record_lock:
                    self._live_record_pool.pop(job_id, None)
                if hasattr(self, "live_scheduler"):
                    self.live_scheduler.mark_recording_completed(
                        skey,
                        item_id=schedule_item_id,
                        success=rec_ok,
                        error=rec_err,
                    )
                if hasattr(self, "_notify_event_planner_refresh"):
                    self._notify_event_planner_refresh()
                try:
                    self.after(0, self._sync_live_stop_buttons)
                except (tk.TclError, RuntimeError):
                    pass
                self._maybe_resume_paused_vod_after_live()

        threading.Thread(target=_live_worker, name=f"VTPulseLiveRec-{job_id[:6]}", daemon=True).start()
        return True, f"已啟動平行直播側錄（目前同時側錄 {active_cnt} 場）。"

    def _dispatch_cancel_tokens_async(self, tokens: Sequence[Any]) -> None:
        """將耗時的優雅停止（最長等待 5s+2s）派發至背景執行緒平行執行，避免凍結 Tk 主執行緒。"""
        valid_tokens = [tok for tok in tokens if tok is not None]
        if not valid_tokens:
            return
        for idx, tok in enumerate(valid_tokens, start=1):
            def _cancel_worker(target_tok: Any = tok) -> None:
                try:
                    target_tok.cancel()
                except Exception:
                    pass
                try:
                    if hasattr(self, "after") and hasattr(self, "_sync_live_stop_buttons"):
                        self.after(0, self._sync_live_stop_buttons)
                except (tk.TclError, RuntimeError):
                    pass

            threading.Thread(
                target=_cancel_worker,
                name=f"VTPulseStopCancel-{idx}",
                daemon=True,
            ).start()

    def _open_stop_live_records_dialog(self, active_items: List[dict[str, Any]]) -> None:
        """同時錄製 2 場以上直播時，彈出勾選視窗讓使用者選擇停止單場或全部。"""
        dlg = tk.Toplevel(self)
        dlg.title(tr_text("⏹ 選擇要停止並存檔的直播側錄"))
        dlg.transient(self)
        dlg.grab_set()

        wrap = ttk.Frame(dlg, padding=14)
        wrap.pack(fill="both", expand=True)

        btn_row = ttk.Frame(wrap)
        btn_row.pack(side="bottom", fill="x", pady=(12, 0))

        ttk.Label(
            wrap,
            text=f"目前同時有 {len(active_items)} 場直播正在平行側錄，請勾選要結束並優雅存檔的場次：",
            style="SectionTitle.TLabel",
            wraplength=540,
        ).pack(side="top", anchor="w", pady=(0, 8))

        scroll_outer, list_inner, _list_canvas, _list_sb = create_scrollable_frame(wrap)
        scroll_outer.pack(side="top", fill="both", expand=True)

        vars_map: List[tuple[tk.BooleanVar, dict[str, Any]]] = []
        now_ts = time.time()
        for idx, item in enumerate(active_items, start=1):
            elapsed = max(0, int(now_ts - float(item.get("started_at") or now_ts)))
            var = tk.BooleanVar(value=True)
            vars_map.append((var, item))
            title_txt = str(item.get("title") or item.get("url") or f"直播 {idx}")
            if len(title_txt) > 54:
                title_txt = title_txt[:54] + "…"
            ttk.Checkbutton(
                list_inner,
                text=f"#{idx}  {title_txt}（已錄 {format_seconds(elapsed)}）",
                variable=var,
            ).pack(anchor="w", pady=3)

        def _stop_selected() -> None:
            picked = [it for v, it in vars_map if v.get()]
            if not picked:
                messagebox.showinfo(tr_log("提示"), tr_log("請至少勾選一場要停止的直播。"), parent=dlg)
                return
            for it in picked:
                self.log(tr_log(f"[平行直播側錄] 正在優雅停止並存檔：{it.get('title') or it.get('url')}"))
            dlg.destroy()
            ClipperApp._dispatch_cancel_tokens_async(self, [it.get("token") for it in picked])

        def _stop_all() -> None:
            for _v, it in vars_map:
                self.log(tr_log(f"[平行直播側錄] 正在優雅停止並存檔：{it.get('title') or it.get('url')}"))
            dlg.destroy()
            ClipperApp._dispatch_cancel_tokens_async(self, [it.get("token") for _v, it in vars_map])

        ttk.Button(btn_row, text="⏹ 僅結束並存檔勾選場次", command=_stop_selected, style="Primary.TButton").pack(side="left", padx=(0, 6))
        ttk.Button(btn_row, text="⏹ 全部停止並存檔", command=_stop_all, style="Danger.TButton").pack(side="left", padx=(0, 6))
        ttk.Button(btn_row, text="取消", command=dlg.destroy).pack(side="right")
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        dlg.update_idletasks()
        _list_canvas.configure(height=min(280, max(72, list_inner.winfo_reqheight() + 6)))
        self._fit_dialog_to_content(dlg, min_w=460, max_w=640, min_h=180, max_h=460)

    def stop_vod_download(self) -> None:
        active_live = self._active_live_records_snapshot()
        if len(active_live) >= 2:
            self._open_stop_live_records_dialog(active_live)
            return
        tokens_to_cancel: List[Any] = []
        if len(active_live) == 1:
            it = active_live[0]
            self.log(tr_log(f"[平行直播側錄] 正在優雅停止並存檔：{it.get('title') or it.get('url')}"))
            tokens_to_cancel.append(it.get("token"))
        if self._vod_cancel_token is not None:
            self.log(tr_log("[停止下載] 正在中止直播下載並清理暫存檔..."))
            tokens_to_cancel.append(self._vod_cancel_token)
        if tokens_to_cancel:
            ClipperApp._dispatch_cancel_tokens_async(self, tokens_to_cancel)

    def _refresh_generic_queue_tree(self) -> None:
        if not hasattr(self, "generic_queue_tree") or not self.generic_queue_tree.winfo_exists():
            return
        sel_ids = set(self.generic_queue_tree.selection())
        for item in self.generic_queue_tree.get_children():
            self.generic_queue_tree.delete(item)
        with self._generic_queue_lock:
            snap = list(self._generic_tasks)
        for idx, t in enumerate(snap):
            disp = t.display_name or t.custom_name or t.url
            self.generic_queue_tree.insert(
                "",
                "end",
                iid=t.task_id,
                values=(f"{idx + 1:02d}", tr_text(t.status), disp, t.quality, t.note),
            )
            if t.task_id in sel_ids:
                self.generic_queue_tree.selection_set(t.task_id)

    def _on_generic_queue_press(self, event: tk.Event) -> None:
        # 按住 Shift 或 Ctrl 進行多選時不啟動拖曳排序
        if event.state & (0x1 | 0x4) or self.generic_queue_tree.identify_column(event.x) != "#1":
            self._generic_drag_idx = None
            return
        row = self.generic_queue_tree.identify_row(event.y)
        if not row:
            self._generic_drag_idx = None
            return
        with self._generic_queue_lock:
            self._generic_drag_idx = next((i for i, t in enumerate(self._generic_tasks) if t.task_id == row), None)
        self._generic_drag_start_xy = (event.x_root, event.y_root)
        self._generic_dragging = False

    def _on_generic_queue_drag(self, event: tk.Event) -> None:
        if self._generic_drag_idx is None:
            return
        if not self._generic_dragging:
            dx = abs(event.x_root - self._generic_drag_start_xy[0])
            dy = abs(event.y_root - self._generic_drag_start_xy[1])
            if dx + dy < 6:
                return
            self._generic_dragging = True
        row = self.generic_queue_tree.identify_row(event.y)
        if not row:
            return
        with self._generic_queue_lock:
            target_idx = next((i for i, t in enumerate(self._generic_tasks) if t.task_id == row), None)
            if target_idx is None or target_idx == self._generic_drag_idx:
                return
            if not (0 <= self._generic_drag_idx < len(self._generic_tasks)):
                return
            item = self._generic_tasks.pop(self._generic_drag_idx)
            self._generic_tasks.insert(target_idx, item)
            self._generic_drag_idx = target_idx
            moved_id = item.task_id
        self._refresh_generic_queue_tree()
        if self.generic_queue_tree.exists(moved_id):
            self.generic_queue_tree.selection_set(moved_id)

    def _on_generic_queue_release(self, _event: tk.Event) -> None:
        drag_idx = self._generic_drag_idx
        self._generic_drag_idx = None
        was_dragging = self._generic_dragging
        self._generic_dragging = False
        if drag_idx is None or not was_dragging:
            return
        # 若使用者將一個排隊中項目拖到了「正在下載中」項目的前面，自動觸發立即插隊切換
        preempt_id: Optional[str] = None
        with self._generic_queue_lock:
            running_idx = next((i for i, t in enumerate(self._generic_tasks) if t.status == "下載中"), None)
            if running_idx is not None and 0 <= drag_idx < running_idx:
                cand = self._generic_tasks[drag_idx]
                if cand.status != "下載中":
                    preempt_id = cand.task_id
        if preempt_id:
            self._preempt_to_task(preempt_id)

    def _preempt_to_task(self, task_id: str) -> None:
        """先停掉目前太慢的下載（退回排隊中並清理暫存），立即切換下載指定任務"""
        need_start = False
        need_cancel = False
        target_label = ""
        with self._generic_queue_lock:
            idx = next((i for i, t in enumerate(self._generic_tasks) if t.task_id == task_id), None)
            if idx is None:
                return
            task = self._generic_tasks[idx]
            if task.status == "下載中":
                return
            task.status = "排隊中"
            task.note = "已指定優先下載"
            self._generic_tasks.pop(idx)
            self._generic_tasks.insert(0, task)
            target_label = task.custom_name or task.url
            if self._generic_dl_running:
                self._generic_preempt_target_id = task_id
                need_cancel = True
            else:
                need_start = True
        self._refresh_generic_queue_tree()
        if need_cancel and self._generic_cancel_token is not None:
            self.log_generic(tr_log(f"[優先插隊] 正在暫停目前下載並立即切換下載：{target_label}"))
            self._generic_cancel_token.cancel()
        elif need_start:
            self._start_generic_queue_worker()

    def _prioritize_selected_generic_task(self) -> None:
        sel = self.generic_queue_tree.selection()
        if not sel:
            messagebox.showinfo(tr_log("提示"), tr_log("請先在下載佇列中點選一個要優先下載的項目。"))
            return
        self._preempt_to_task(sel[0])

    def _copy_selected_generic_task_url(self) -> None:
        sel = self.generic_queue_tree.selection()
        if not sel:
            return
        sel_ids = set(sel)
        urls: List[str] = []
        with self._generic_queue_lock:
            for task in self._generic_tasks:
                if task.task_id in sel_ids and getattr(task, "url", ""):
                    urls.append(str(task.url))
        if not urls:
            return
        try:
            self.clipboard_clear()
            self.clipboard_append("\n".join(urls))
            self.update_idletasks()
        except Exception:
            pass
        msg = tr_log(f"✓ 已複製 {len(urls)} 筆原網址至剪貼簿。")
        self.log_generic(msg)
        if hasattr(self, "generic_status_var"):
            self.generic_status_var.set(msg)

    def _on_generic_queue_right_click(self, event: tk.Event) -> None:
        row = self.generic_queue_tree.identify_row(event.y)
        if row and row not in self.generic_queue_tree.selection():
            self.generic_queue_tree.selection_set(row)
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label=tr_text("⚡ 立即改下此項（先停目前）"), command=self._prioritize_selected_generic_task)
        menu.add_command(label=tr_text("📋 複製原網址"), command=self._copy_selected_generic_task_url)
        menu.add_separator()
        menu.add_command(label=tr_text("移除選取"), command=self._remove_selected_generic_task)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _retry_failed_generic_tasks(self) -> None:
        changed = 0
        pending = 0
        with self._generic_queue_lock:
            for t in self._generic_tasks:
                if t.status in ("失敗", "已停止"):
                    t.status = "排隊中"
                    t.note = "等待接續下載"
                    changed += 1
                elif t.status == "排隊中":
                    pending += 1
        if changed == 0 and pending == 0:
            messagebox.showinfo(tr_log("提示"), tr_log("佇列中目前沒有排隊中、失敗或已停止的剩餘項目。"))
            return
        self._refresh_generic_queue_tree()
        self.log_generic(tr_log(f"[接續剩餘佇列] 準備繼續下載共 {changed + pending} 個剩餘項目（含重新排入 {changed} 個）。"))
        if not self._generic_dl_running:
            self._start_generic_queue_worker()

    def _remove_selected_generic_task(self) -> None:
        sel = self.generic_queue_tree.selection()
        if not sel:
            return
        sel_ids = set(sel)
        removed_running = 0
        removed = 0
        with self._generic_queue_lock:
            snap_before = copy.deepcopy(self._generic_tasks)
            kept: List[GenericDownloadTask] = []
            for t in self._generic_tasks:
                if t.task_id in sel_ids:
                    if t.status in ("下載中", "探測中"):
                        removed_running += 1
                    removed += 1
                else:
                    kept.append(t)
            if removed > 0:
                self._generic_undo_stack.append(snap_before)
                if len(self._generic_undo_stack) > 20:
                    self._generic_undo_stack = self._generic_undo_stack[-20:]
            self._generic_tasks = kept
        if removed_running:
            self._generic_preempt_target_id = None
            tok = self._generic_cancel_token
            if tok is not None:
                self._dispatch_cancel_tokens_async([tok])
            self._set_generic_progress(0.0, tr_log("待命"))
            self.log_generic(tr_log(f"[強制移除] 已終止並移除 {removed_running} 筆進行中／卡住的下載項目。"))
        if removed:
            self._refresh_generic_queue_tree()
            self._sync_live_stop_buttons()

    def _clear_pending_generic_tasks(self) -> None:
        had_running = False
        with self._generic_queue_lock:
            if not self._generic_tasks and self._generic_cancel_token is None:
                return
            self._generic_undo_stack.append(copy.deepcopy(self._generic_tasks))
            if len(self._generic_undo_stack) > 20:
                self._generic_undo_stack = self._generic_undo_stack[-20:]
            had_running = any(t.status in ("下載中", "探測中") for t in self._generic_tasks)
            self._generic_tasks = []
        self._generic_preempt_target_id = None
        tok = self._generic_cancel_token
        if had_running or tok is not None:
            if tok is not None:
                self._dispatch_cancel_tokens_async([tok])
            self._set_generic_progress(0.0, tr_log("待命"))
            self.log_generic(tr_log("[強制清除佇列] 已強制中止進行中下載並清空全部佇列項目（按 Ctrl+Z 可復原）。"))
        else:
            self.log_generic(tr_log("[清除剩餘進度] 已清除未完成的排隊／停止項目（按 Ctrl+Z 可復原）。"))
        self._refresh_generic_queue_tree()
        if hasattr(self, "generic_dl_btn") and self.generic_dl_btn.winfo_exists():
            self.generic_dl_btn.configure(state="normal", text=tr_text("★ 加入並開始下載"))
        self._sync_live_stop_buttons()

    def stop_generic_download(self) -> None:
        active_live = self._active_live_records_snapshot()
        if len(active_live) >= 2:
            self._open_stop_live_records_dialog(active_live)
            return
        if len(active_live) == 1 and self._generic_cancel_token is None:
            it = active_live[0]
            self.log_generic(tr_log(f"[平行直播側錄] 正在優雅停止並存檔：{it.get('title') or it.get('url')}"))
            self._dispatch_cancel_tokens_async([it["token"]])
            return
        self._generic_preempt_target_id = None
        if self._generic_cancel_token is not None:
            self.log_generic(tr_log("[停止下載] 正在中止下載並清理暫存檔，恢復至下載前狀態..."))
            self._dispatch_cancel_tokens_async([self._generic_cancel_token])
            return
        # 保底：即使沒有 active token，也強制重置疑似卡在下載中／探測中的項目與按鈕狀態
        changed = False
        with self._generic_queue_lock:
            for t in self._generic_tasks:
                if t.status in ("下載中", "探測中"):
                    t.status = "已停止"
                    t.note = "已強制停止"
                    changed = True
        if changed:
            self._refresh_generic_queue_tree()
            self._set_generic_progress(0.0, tr_log("待命"))
            self.log_generic(tr_log("[強制停止] 已強制中止卡住的下載項目並恢復佇列狀態。"))
        if hasattr(self, "generic_dl_btn") and self.generic_dl_btn.winfo_exists():
            self.generic_dl_btn.configure(state="normal", text=tr_text("★ 加入並開始下載"))
        self._sync_live_stop_buttons()

    def stop_media_download(self) -> None:
        if self._media_cancel_token is not None:
            self.log_media(tr_log("[停止下載] 正在中止圖片 / GIF 下載並清理暫存檔..."))
            self._media_cancel_token.cancel()

    def _refresh_generic_segments_label(self) -> None:
        if not self._generic_segments:
            self.generic_segments_var.set("（尚未加入多段；單段可直接填上方開始／結束即可）")
            if hasattr(self, "generic_rem_seg_btn"):
                self.generic_rem_seg_btn.configure(state="disabled")
        else:
            tags = [format_range_prefix(s, e) for s, e in self._generic_segments]
            self.generic_segments_var.set(f"共 {len(tags)} 段：" + "、".join(tags))
            if hasattr(self, "generic_rem_seg_btn"):
                self.generic_rem_seg_btn.configure(state="normal")

    def _add_generic_range_segment(self) -> None:
        """將目前開始／結束時間加入複數分段清單，並清空輸入框方便輸入下一段"""
        try:
            parsed = parse_multi_time_ranges(
                self.generic_range_start_var.get(),
                self.generic_range_end_var.get(),
            )
        except ValueError as exc:
            messagebox.showwarning(tr_log("下載範圍格式錯誤"), str(exc))
            return
        if not parsed:
            messagebox.showinfo(tr_log("提示"), tr_log("請先在「開始」或「結束」輸入時間（例：30 與 0100，或開始留空、結束打 0100）。"))
            return
        self._generic_segments.extend(parsed)
        self.generic_range_start_var.set("")
        self.generic_range_end_var.set("")
        self._refresh_generic_segments_label()

    def _remove_last_generic_segment(self) -> None:
        if self._generic_segments:
            self._generic_segments.pop()
            self._refresh_generic_segments_label()

    def _clear_generic_ranges(self) -> None:
        self.generic_range_start_var.set("")
        self.generic_range_end_var.set("")
        self._generic_segments.clear()
        self._refresh_generic_segments_label()

    def _restore_generic_inputs(
        self,
        raw_urls_text: str,
        segments: List[tuple[Optional[int], Optional[int]]],
    ) -> None:
        """若使用者在檢查時間範圍後選擇「重新修改」，將網址與分段還原回輸入框方便立刻調整"""
        def _do() -> None:
            if raw_urls_text.strip() and not self.generic_url_text.get("1.0", "end").strip():
                self.generic_url_text.insert("1.0", raw_urls_text.strip() + "\n")
            if len(segments) >= 2:
                self._generic_segments = list(segments)
                self.generic_range_start_var.set("")
                self.generic_range_end_var.set("")
                self._refresh_generic_segments_label()
            elif len(segments) == 1:
                s_val, e_val = segments[0]
                self._generic_segments.clear()
                self._refresh_generic_segments_label()
                self.generic_range_start_var.set("" if s_val is None else format_seconds(s_val))
                self.generic_range_end_var.set("" if e_val is None else format_seconds(e_val))
        if threading.current_thread() is threading.main_thread():
            _do()
        else:
            self.after(0, _do)

    def _ask_overlap_segments_mode(
        self,
        overlaps: List[tuple[int, int, tuple[Optional[int], Optional[int]], tuple[Optional[int], Optional[int]]]],
    ) -> str:
        """偵測到輸入的複數時間軸有重複／重疊時提醒：'edit'（重新修改）| 'continue'（保留重疊繼續）| 'cancel'"""
        result_holder = ["edit"]
        done_evt = threading.Event()
        lines = "\n".join(
            f"  • 第 {i} 段 {format_range_prefix(a[0], a[1])} 與 第 {j} 段 {format_range_prefix(b[0], b[1])} 重疊"
            for i, j, a, b in overlaps[:6]
        )
        if len(overlaps) > 6:
            lines += f"\n  ...（共 {len(overlaps)} 組重疊）"

        def _show() -> tk.Toplevel:
            win = tk.Toplevel(self)
            win.title(tr_text("偵測到重複的時間軸片段"))
            win.transient(self)
            win.grab_set()
            win.attributes("-topmost", True)

            msg = (
                "偵測到您輸入的分段時間軸有重複／重疊：\n\n"
                f"{lines}\n\n"
                "請問是否要退回重新修改時間軸？"
            )
            btn_row = ttk.Frame(win)
            btn_row.pack(side="bottom", fill="x", padx=16, pady=(6, 12))
            ttk.Label(win, text=msg, justify="left", wraplength=505).pack(side="top", anchor="w", padx=16, pady=(14, 8))

            def _choose(val: str) -> None:
                result_holder[0] = val
                win.destroy()
                done_evt.set()

            win.protocol("WM_DELETE_WINDOW", lambda: _choose("edit"))
            ttk.Button(btn_row, text="✏️ 重新修改", command=lambda: _choose("edit")).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="繼續下載（保留重疊）", command=lambda: _choose("continue")).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="取消", command=lambda: _choose("cancel")).pack(side="right")
            self._fit_dialog_to_content(win, min_w=520, min_h=200)
            return win

        if threading.current_thread() is threading.main_thread():
            dlg = _show()
            self.wait_window(dlg)
        else:
            self.after(0, _show)
            done_evt.wait()
        return result_holder[0]

    def _ask_range_exceed_mode(
        self,
        start_bad: List[tuple[int, tuple[Optional[int], Optional[int]]]],
        end_bad: List[tuple[int, tuple[Optional[int], Optional[int]]]],
        video_duration_sec: int,
    ) -> str:
        """
        進下載前檢查到時間超過影片總長度時詢問：
        - 若有「開始時間 >= 影片長度」：僅提供「重新修改」或「取消」
        - 若僅「結束時間 > 影片長度」：提供「✓ 統一改成 -END」|「✏️ 重新修改」|「取消」
        回傳 'to_end' | 'edit' | 'cancel'
        """
        result_holder = ["edit"]
        done_evt = threading.Event()
        dur_str = format_seconds(video_duration_sec)
        detail_lines: List[str] = []
        for idx_s, seg in start_bad[:4]:
            detail_lines.append(f"  • 第 {idx_s} 段 {format_range_prefix(seg[0], seg[1], video_duration_sec)}：開始時間已超過影片總長")
        for idx_s, seg in end_bad[:4]:
            detail_lines.append(f"  • 第 {idx_s} 段 {format_range_prefix(seg[0], seg[1], video_duration_sec)}：結束時間超過影片總長")
        can_to_end = (not start_bad) and bool(end_bad)

        def _show() -> tk.Toplevel:
            win = tk.Toplevel(self)
            win.title(tr_text("下載時間超過影片長度"))
            win.transient(self)
            win.grab_set()
            win.attributes("-topmost", True)

            tail_q = (
                "請問要將超過的部分統一改成 -END（下載到影片結尾），還是退回重新修改？"
                if can_to_end
                else "有分段的開始時間已超過影片總長度，請退回重新修改下載範圍。"
            )
            msg = (
                f"這支影片總長度為 {dur_str}，以下設定的時間軸已超過長度：\n\n"
                + "\n".join(detail_lines)
                + f"\n\n{tail_q}"
            )
            btn_row = ttk.Frame(win)
            btn_row.pack(side="bottom", fill="x", padx=16, pady=(6, 12))
            ttk.Label(win, text=msg, justify="left", wraplength=515).pack(side="top", anchor="w", padx=16, pady=(14, 8))

            def _choose(val: str) -> None:
                result_holder[0] = val
                win.destroy()
                done_evt.set()

            win.protocol("WM_DELETE_WINDOW", lambda: _choose("cancel"))
            if can_to_end:
                ttk.Button(btn_row, text="✓ 統一改成 -END", command=lambda: _choose("to_end")).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="✏️ 重新修改", command=lambda: _choose("edit")).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="取消", command=lambda: _choose("cancel")).pack(side="right")
            self._fit_dialog_to_content(win, min_w=540, min_h=210)
            return win

        if threading.current_thread() is threading.main_thread():
            dlg = _show()
            self.wait_window(dlg)
        else:
            self.after(0, _show)
            done_evt.wait()
        return result_holder[0]

    def _ask_merge_overlap_policy(
        self,
        orig_segments: List[tuple[Optional[int], Optional[int]]],
        dedup_segments: List[tuple[Optional[int], Optional[int]]],
        video_duration_sec: Optional[int] = None,
    ) -> str:
        """
        合併輸出且存在重疊時段時詢問：
        'dedup'（刪除重複並平順銜接）| 'keep'（照舊分開疊加）| 'back'（返回上一步）| 'cancel'
        """
        result_holder = ["cancel"]
        done_evt = threading.Event()
        orig_str = "、".join(format_range_prefix(s, e, video_duration_sec) for s, e in orig_segments)
        dedup_str = "、".join(format_range_prefix(s, e, video_duration_sec) for s, e in dedup_segments)

        def _show() -> tk.Toplevel:
            win = tk.Toplevel(self)
            win.title(tr_text("合併輸出：重疊時段處理方式"))
            win.transient(self)
            win.grab_set()
            win.attributes("-topmost", True)

            msg = (
                "您選擇合併輸出，但分段中含有重疊時段：\n\n"
                f"• 照舊分開疊加（{len(orig_segments)} 段）：{orig_str}\n"
                f"• 刪除重複銜接（{len(dedup_segments)} 段）：{dedup_str}\n\n"
                "請問要刪除重複時段來平順銜接影片，還是照舊分開疊加？"
            )
            btn_row = ttk.Frame(win)
            btn_row.pack(side="bottom", fill="x", padx=16, pady=(6, 12))
            ttk.Label(win, text=msg, justify="left", wraplength=525).pack(side="top", anchor="w", padx=16, pady=(14, 8))

            def _choose(val: str) -> None:
                result_holder[0] = val
                win.destroy()
                done_evt.set()

            win.protocol("WM_DELETE_WINDOW", lambda: _choose("cancel"))
            ttk.Button(btn_row, text="✂️ 刪除重複並銜接", command=lambda: _choose("dedup")).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="📑 照舊分開疊加", command=lambda: _choose("keep")).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="← 返回上一步", command=lambda: _choose("back")).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="取消", command=lambda: _choose("cancel")).pack(side="right")
            self._fit_dialog_to_content(win, min_w=550, min_h=210)
            return win

        if threading.current_thread() is threading.main_thread():
            dlg = _show()
            self.wait_window(dlg)
        else:
            self.after(0, _show)
            done_evt.wait()
        return result_holder[0]

    def _ask_multi_segment_mode(
        self,
        segments: List[tuple[Optional[int], Optional[int]]],
        video_duration_sec: Optional[int] = None,
    ) -> str:
        """複數時間軸分段下載時詢問：'split'（分開輸出）| 'merge'（合併輸出）| 'cancel'"""
        result_holder = ["cancel"]
        done_evt = threading.Event()
        seg_lines = "\n".join(
            f"  第 {i} 段：{format_range_prefix(s, e, video_duration_sec=video_duration_sec)}"
            for i, (s, e) in enumerate(segments, start=1)
        )

        def _show() -> tk.Toplevel:
            win = tk.Toplevel(self)
            win.title(tr_text("選擇複數時間軸輸出方式"))
            win.transient(self)
            win.grab_set()
            win.attributes("-topmost", True)

            msg = (
                f"偵測到您設定了 {len(segments)} 個下載時間段：\n\n"
                f"{seg_lines}\n\n"
                "請問要分開輸出成多個檔案，還是合併輸出成單一檔案（檔名前加上 (複合)）？"
            )
            btn_row = ttk.Frame(win)
            btn_row.pack(side="bottom", fill="x", padx=16, pady=(6, 12))
            ttk.Label(win, text=msg, justify="left", wraplength=495).pack(side="top", anchor="w", padx=16, pady=(14, 8))

            def _choose(val: str) -> None:
                result_holder[0] = val
                win.destroy()
                done_evt.set()

            win.protocol("WM_DELETE_WINDOW", lambda: _choose("cancel"))
            ttk.Button(btn_row, text="📑 分開輸出（各段獨立檔）", command=lambda: _choose("split")).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="🔗 合併輸出（(複合) 1 檔）", command=lambda: _choose("merge")).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="取消", command=lambda: _choose("cancel")).pack(side="right")
            self._fit_dialog_to_content(win, min_w=520, min_h=210)
            return win

        if threading.current_thread() is threading.main_thread():
            dlg = _show()
            self.wait_window(dlg)
        else:
            self.after(0, _show)
            done_evt.wait()
        return result_holder[0]

    def run_generic_download(self) -> None:
        """進佇列前先檢查時間軸重疊／超長並確認檔名（支援返回上一步），確認後排進佇列並自動開始下載"""
        raw_urls_snapshot = self.generic_url_text.get("1.0", "end").strip()
        urls = parse_urls_from_text(raw_urls_snapshot)
        if not urls:
            with self._generic_queue_lock:
                has_pending = any(t.status == "排隊中" for t in self._generic_tasks)
            if has_pending and not self._generic_dl_running:
                self._start_generic_queue_worker()
                return
            messagebox.showwarning(tr_log("提示"), tr_log("請先貼上至少一個影片、播放清單或頻道網址！"))
            return
        try:
            inline_ranges = parse_multi_time_ranges(
                self.generic_range_start_var.get(),
                self.generic_range_end_var.get(),
            )
        except ValueError as exc:
            messagebox.showwarning(tr_log("下載範圍格式錯誤"), str(exc))
            return

        all_segments: List[tuple[Optional[int], Optional[int]]] = list(self._generic_segments) + list(inline_ranges)

        # 若有複數分段，先檢查時間軸是否重複／重疊（若選重新修改則保留網址與範圍於輸入框）
        if len(all_segments) >= 2:
            overlaps = find_overlapping_segments(all_segments)
            if overlaps:
                ov_act = self._ask_overlap_segments_mode(overlaps)
                if ov_act != "continue":
                    return

        out_dir = Path(self.generic_out_dir_var.get().strip() or (Path(__file__).resolve().parent / "video_downloads"))
        quality = to_canonical_zh(self.generic_quality_var.get().strip()) or "最高畫質 MP4（預設）"
        browser = self._get_selected_browser()
        self._save_config()

        # 網址與下載範圍同步清空，方便立刻輸入下一批（若後續時間超長選重新修改會自動還原）
        self.generic_url_text.delete("1.0", "end")
        self._clear_generic_ranges()

        def _prepare_and_enqueue() -> None:
            with self._generic_prepare_lock:
                self._prepare_and_enqueue_generic_urls(
                    urls=urls,
                    raw_urls_snapshot=raw_urls_snapshot,
                    all_segments=all_segments,
                    out_dir=out_dir,
                    quality=quality,
                    browser=browser,
                )

        self._run_in_thread(_prepare_and_enqueue)

    def _is_generic_task_in_queue(
        self,
        target_url: str,
        quality: str,
        start_sec: Optional[int],
        end_sec: Optional[int],
        segments: Optional[List[tuple[Optional[int], Optional[int]]]] = None,
    ) -> bool:
        """檢查佇列中是否已有相同網址＋相同畫質＋相同時間範圍且仍在排隊／下載中的任務"""
        req_vid = extract_video_id(target_url)
        norm_segs = tuple(segments) if segments else None
        with self._generic_queue_lock:
            for t in self._generic_tasks:
                if t.status not in ("探測中", "排隊中", "下載中"):
                    continue
                if t.quality != quality:
                    continue
                same_u = t.target_url.strip() == target_url.strip()
                if not same_u and req_vid:
                    same_u = extract_video_id(t.target_url) == req_vid
                if not same_u:
                    continue
                t_segs = tuple(t.segments) if t.segments else None
                if t_segs == norm_segs and t.start_sec == start_sec and t.end_sec == end_sec:
                    return True
        return False

    def _confirm_ongoing_live_download(self, title: str) -> bool:
        """偵測到正在開台中的直播時跳出警示確認（若使用者已關閉下載前確認則直接錄製並寫入日誌）"""
        if bool(self.skip_download_confirm_var.get()):
            self.log_generic(tr_log(f"[平行直播側錄] 偵測到「{title}」正在直播中，依設定自動免確認開始錄製。"))
            return True
        res = [False]
        done = threading.Event()

        def _ask() -> None:
            res[0] = bool(
                messagebox.askyesno(
                    tr_log("偵測到正在直播中"),
                    tr_log(f"⚠️ 偵測到「{title}」目前正在直播中（尚未關台）！\n\n"
                    "直接下載可能會持續錄影直到直播結束並佔用大量硬碟空間。\n"
                    "確定仍要繼續下載嗎？"),
                )
            )
            done.set()

        if threading.current_thread() is threading.main_thread():
            _ask()
        else:
            self.after(0, _ask)
            done.wait()
        return res[0]

    def _prepare_and_enqueue_generic_urls(
        self,
        urls: List[str],
        raw_urls_snapshot: str,
        all_segments: List[tuple[Optional[int], Optional[int]]],
        out_dir: Path,
        quality: str,
        browser: str,
    ) -> None:
        added_cnt = 0
        ext_lbl = ".mp3" if quality == "僅下載音訊 (MP3)" else ".mp4"
        for idx, raw_u in enumerate(urls, start=1):
            ok_pre, err_pre = preflight_video_download_url(raw_u)
            if not ok_pre:
                self.log_generic(tr_log(f"[已攔截] {raw_u}：{err_pre}"))
                try:
                    self.after(0, lambda _e=err_pre: messagebox.showwarning(tr_log("提示"), _e))
                except (tk.TclError, RuntimeError):
                    pass
                continue
            url_map_snap = dict(self._url_map_by_path)
            target_u = raw_u
            allow_pl = False
            kind = detect_yt_collection_url(raw_u)
            if kind in ("video_in_playlist", "playlist_only", "channel"):
                mode = self._ask_yt_collection_mode(raw_u, kind)
                if mode == "cancel":
                    self.log_generic(tr_log(f"[取消] 使用者取消加入佇列：{raw_u}"))
                    continue
                if mode == "collection":
                    allow_pl = True
                else:
                    target_u = strip_yt_playlist_param(raw_u)

            if allow_pl:
                slug = Path(urllib.parse.urlsplit(target_u).path).name or "YouTube清單"
                disp_name = f"📁 {slug}（播放清單/頻道）"
                pl_s, pl_e = (all_segments[0] if len(all_segments) == 1 else (None, None))
                task = GenericDownloadTask(
                    task_id=f"gt_{uuid.uuid4().hex[:8]}",
                    url=raw_u,
                    target_url=target_u,
                    quality=quality,
                    out_dir=out_dir,
                    display_name=disp_name,
                    start_sec=pl_s,
                    end_sec=pl_e,
                    allow_playlist=True,
                    custom_name="",
                    note="清單/頻道",
                )
                with self._generic_queue_lock:
                    self._generic_tasks.append(task)
                added_cnt += 1
                self.after(0, self._refresh_generic_queue_tree)
                self.log_generic(tr_log(f"[已加入佇列] {disp_name}"))
                if not self._generic_dl_running:
                    self.after(0, self._start_generic_queue_worker)
                continue

            # 完整下載（無設定時間範圍）時，先檢查是否已在下載佇列中或磁碟已存在
            if not all_segments:
                if self._is_generic_task_in_queue(target_u, quality, None, None, None):
                    self.log_generic(tr_log(f"[已在佇列中] 相同影片與格式已在下載佇列排隊／下載中，自動略過：{target_u}"))
                    continue
                quick_existing = find_existing_generic_file(
                    out_dir, "", ext_lbl, url=target_u, url_map_by_path=url_map_snap, range_prefix=""
                )
                if quick_existing is not None:
                    act = self._handle_existing_file_action(quick_existing, out_dir, ext_lbl, "generic", self.log_generic)
                    if not self._generic_dl_running:
                        self._set_generic_progress(0.0, tr_log("待命"))
                    if act == "cancel":
                        break
                    continue

            if not self._generic_dl_running:
                self._set_generic_progress(-1, tr_log("正在解析影片資訊..."))
            self.log_generic(tr_log(f"[確認檔名 {idx}/{len(urls)}] 正在取得來源資訊：{target_u}"))
            try:
                meta = probe_vod_metadata(target_u, out_dir, cookies_from_browser=browser or None)
                item_video_dur: Optional[int] = int(meta.get("duration_sec") or 0) or None
            except Exception:
                item_video_dur = None
                fallback_stem = sanitize_download_title(Path(urllib.parse.urlsplit(target_u).path).stem) or "video"
                meta = {
                    "title": fallback_stem,
                    "uploader": "（未知）",
                    "duration_sec": 0,
                    "filesize_bytes": 0,
                    "expected_folder": fallback_stem,
                    "expected_filename": f"{fallback_stem}{ext_lbl}",
                }

            if meta.get("is_live"):
                if not self._confirm_ongoing_live_download(str(meta.get("title") or target_u)):
                    self.log_generic(tr_log(f"[已取消] 目標正在直播中，使用者取消下載：{meta.get('title') or target_u}"))
                    if not self._generic_dl_running:
                        self._set_generic_progress(0.0, tr_log("待命"))
                    continue

            # 進下載前確認下載時間是否超過影片總長度
            eff_segments = list(all_segments)
            if eff_segments and item_video_dur:
                start_bad, end_bad = check_segments_exceed_duration(eff_segments, item_video_dur)
                if start_bad or end_bad:
                    ex_act = self._ask_range_exceed_mode(start_bad, end_bad, item_video_dur)
                    if ex_act == "to_end":
                        eff_segments = [
                            (s_v, None if (e_v is not None and e_v > item_video_dur) else e_v)
                            for s_v, e_v in eff_segments
                        ]
                        self.log_generic(tr_log("[時間軸修正] 已將超過影片長度的結束時間統一改為 -END。"))
                    elif ex_act == "edit":
                        self._restore_generic_inputs(raw_urls_snapshot, all_segments)
                        self.log_generic(tr_log("[重新修改] 已還原網址與時間範圍，請調整後再試。"))
                        if not self._generic_dl_running:
                            self._set_generic_progress(0.0, tr_log("待命"))
                        return
                    else:
                        self.log_generic(tr_log(f"[取消] 時間軸超過影片長度，已取消：{meta.get('title') or target_u}"))
                        if not self._generic_dl_running:
                            self._set_generic_progress(0.0, tr_log("待命"))
                        continue

            raw_title_stem = str(meta.get("title") or meta.get("expected_folder") or "video")

            # === 複數時間軸流程（支援在確認檔名時「← 返回上一步」重選分開或合併）===
            if len(eff_segments) >= 2:
                while True:
                    seg_mode = self._ask_multi_segment_mode(eff_segments, video_duration_sec=item_video_dur)
                    if seg_mode == "cancel":
                        self.log_generic(tr_log(f"[取消] 使用者取消加入佇列：{raw_title_stem}"))
                        if not self._generic_dl_running:
                            self._set_generic_progress(0.0, tr_log("待命"))
                        break

                    if seg_mode == "merge":
                        merge_segments = list(eff_segments)
                        if find_overlapping_segments(merge_segments):
                            dedup_segs = merge_overlapping_segments(merge_segments)
                            ov_merge_act = self._ask_merge_overlap_policy(
                                merge_segments, dedup_segs, video_duration_sec=item_video_dur
                            )
                            if ov_merge_act == "back":
                                continue
                            if ov_merge_act == "cancel":
                                self.log_generic(tr_log(f"[取消] 使用者取消合併輸出：{raw_title_stem}"))
                                if not self._generic_dl_running:
                                    self._set_generic_progress(0.0, tr_log("待命"))
                                break
                            if ov_merge_act == "dedup":
                                merge_segments = dedup_segs
                                self.log_generic(
                                    tr_log("[合併去重] 已刪除重複時段並銜接為："
                                    + "、".join(format_range_prefix(s, e, item_video_dur) for s, e in merge_segments))
                                )
                        comp_pfx = next_compound_prefix(out_dir, raw_title_stem, ext_lbl)
                        merge_meta = dict(meta)
                        base_exp = str(meta.get("expected_folder") or raw_title_stem)
                        clean_exp = _RANGE_PREFIX_RE.sub("", base_exp.strip())
                        merge_meta["expected_folder"] = f"{comp_pfx}{clean_exp}"
                        merge_meta["expected_filename"] = f"{merge_meta['expected_folder']}{ext_lbl}"
                        confirm, custom_name = self._ask_confirm_new_download(
                            merge_meta,
                            target_dir=out_dir,
                            allow_video_only=False,
                            allow_rename=True,
                            allow_back=True,
                        )
                        if confirm == "back":
                            continue
                        if confirm == "cancel":
                            self.log_generic(tr_log(f"[取消] 使用者取消加入佇列：{raw_title_stem}"))
                            if not self._generic_dl_running:
                                self._set_generic_progress(0.0, tr_log("待命"))
                            break
                        final_stem = custom_name or merge_meta["expected_folder"]
                        if not final_stem.startswith("(複合"):
                            final_stem = f"{comp_pfx}{final_stem}"
                        disp_name = f"{final_stem}{ext_lbl}"
                        is_single_after_dedup = len(merge_segments) == 1
                        task = GenericDownloadTask(
                            task_id=f"gt_{uuid.uuid4().hex[:8]}",
                            url=raw_u,
                            target_url=target_u,
                            quality=quality,
                            out_dir=out_dir,
                            display_name=disp_name,
                            start_sec=merge_segments[0][0] if is_single_after_dedup else None,
                            end_sec=merge_segments[0][1] if is_single_after_dedup else None,
                            segments=None if is_single_after_dedup else list(merge_segments),
                            video_duration_sec=item_video_dur,
                            allow_playlist=False,
                            custom_name=final_stem,
                            note=f"合併 {len(merge_segments)} 段" if not is_single_after_dedup else "合併去重(1連續段)",
                        )
                        with self._generic_queue_lock:
                            self._generic_tasks.append(task)
                        added_cnt += 1
                        self.after(0, self._refresh_generic_queue_tree)
                        self.log_generic(tr_log(f"[已加入佇列] {disp_name}"))
                        if not self._generic_dl_running:
                            self.after(0, self._start_generic_queue_worker)
                        break

                    # seg_mode == "split"：直接依規則格式下載，僅詢問是否修改基準檔名
                    split_preview_lines = [
                        f"  {si}. {format_range_prefix(ss, se, video_duration_sec=item_video_dur)}{raw_title_stem}{ext_lbl}"
                        for si, (ss, se) in enumerate(eff_segments, start=1)
                    ]
                    confirm, base_custom = self._ask_confirm_new_download(
                        meta,
                        target_dir=out_dir,
                        allow_video_only=False,
                        allow_rename=True,
                        allow_back=True,
                        split_preview_lines=split_preview_lines,
                    )
                    if confirm == "back":
                        continue
                    if confirm == "cancel":
                        self.log_generic(tr_log(f"[取消] 使用者取消加入佇列：{raw_title_stem}"))
                        if not self._generic_dl_running:
                            self._set_generic_progress(0.0, tr_log("待命"))
                        break
                    raw_base = base_custom or str(meta.get("expected_folder") or raw_title_stem)
                    for seg_idx, (seg_s, seg_e) in enumerate(eff_segments, start=1):
                        if self._is_generic_task_in_queue(target_u, quality, seg_s, seg_e, None):
                            self.log_generic(
                                tr_log(f"[已在佇列中] 分段 {format_range_prefix(seg_s, seg_e, item_video_dur)} 已在佇列中，略過重複加入。")
                            )
                            continue
                        seg_pfx = format_range_prefix(seg_s, seg_e, video_duration_sec=item_video_dur)
                        seg_existing = find_existing_generic_file(
                            out_dir,
                            raw_base,
                            ext_lbl,
                            url=target_u,
                            url_map_by_path=url_map_snap,
                            range_prefix=seg_pfx,
                        )
                        if seg_existing is not None:
                            act = self._handle_existing_file_action(seg_existing, out_dir, ext_lbl, "generic", self.log_generic)
                            if act == "cancel":
                                break
                            continue
                        seg_custom = f"{seg_pfx}{base_custom}" if base_custom else ""
                        seg_disp = f"{seg_pfx}{raw_base}{ext_lbl}"
                        task = GenericDownloadTask(
                            task_id=f"gt_{uuid.uuid4().hex[:8]}",
                            url=raw_u,
                            target_url=target_u,
                            quality=quality,
                            out_dir=out_dir,
                            display_name=seg_disp,
                            start_sec=seg_s,
                            end_sec=seg_e,
                            video_duration_sec=item_video_dur,
                            allow_playlist=False,
                            custom_name=seg_custom,
                            note=f"分段 {seg_idx}/{len(eff_segments)}",
                        )
                        with self._generic_queue_lock:
                            self._generic_tasks.append(task)
                        added_cnt += 1
                        self.after(0, self._refresh_generic_queue_tree)
                        self.log_generic(tr_log(f"[已加入佇列] {seg_disp}"))
                        if not self._generic_dl_running:
                            self.after(0, self._start_generic_queue_worker)
                    break
                continue

            # === 單段或完整下載流程 ===
            s_one, e_one = eff_segments[0] if eff_segments else (None, None)
            if self._is_generic_task_in_queue(target_u, quality, s_one, e_one, None):
                self.log_generic(tr_log(f"[已在佇列中] 相同影片與下載範圍已在佇列排隊／下載中，自動略過：{raw_title_stem}"))
                if not self._generic_dl_running:
                    self._set_generic_progress(0.0, tr_log("待命"))
                continue
            if e_one is not None:
                meta["duration_sec"] = max(1, e_one - (s_one or 0))
                meta["filesize_bytes"] = 0
            item_range_prefix = format_range_prefix(s_one, e_one, video_duration_sec=item_video_dur)
            if item_range_prefix:
                base_exp = str(meta.get("expected_folder") or raw_title_stem)
                if not base_exp.startswith(item_range_prefix):
                    meta["expected_folder"] = f"{item_range_prefix}{base_exp}"
                meta["expected_filename"] = f"{meta['expected_folder']}{ext_lbl}"
            existing_file = find_existing_generic_file(
                out_dir,
                raw_title_stem,
                ext_lbl,
                url=target_u,
                url_map_by_path=url_map_snap,
                range_prefix=item_range_prefix,
            )
            if existing_file is not None:
                act = self._handle_existing_file_action(existing_file, out_dir, ext_lbl, "generic", self.log_generic)
                if not self._generic_dl_running:
                    self._set_generic_progress(0.0, tr_log("待命"))
                if act == "cancel":
                    break
                continue

            confirm, custom_name = self._ask_confirm_new_download(
                meta,
                target_dir=out_dir,
                allow_video_only=False,
                allow_rename=True,
            )
            if confirm == "cancel":
                self.log_generic(tr_log(f"[取消] 使用者取消加入佇列：{meta.get('title') or target_u}"))
                if not self._generic_dl_running:
                    self._set_generic_progress(0.0, tr_log("待命"))
                continue
            base_stem = custom_name or str(meta.get("expected_folder") or raw_title_stem)
            if item_range_prefix and not base_stem.startswith(item_range_prefix):
                base_stem = f"{item_range_prefix}{base_stem}"
                if custom_name:
                    custom_name = base_stem
            collided = find_existing_generic_file(
                out_dir, base_stem, ext_lbl, range_prefix=item_range_prefix
            )
            if collided is not None:
                act = self._handle_existing_file_action(collided, out_dir, ext_lbl, "generic", self.log_generic)
                if not self._generic_dl_running:
                    self._set_generic_progress(0.0, tr_log("待命"))
                if act == "cancel":
                    break
                continue

            disp_name = f"{base_stem}{ext_lbl}"
            task = GenericDownloadTask(
                task_id=f"gt_{uuid.uuid4().hex[:8]}",
                url=raw_u,
                target_url=target_u,
                quality=quality,
                out_dir=out_dir,
                display_name=disp_name,
                start_sec=s_one,
                end_sec=e_one,
                video_duration_sec=item_video_dur,
                allow_playlist=False,
                custom_name=custom_name,
                note="",
            )
            with self._generic_queue_lock:
                self._generic_tasks.append(task)
            added_cnt += 1
            self.after(0, self._refresh_generic_queue_tree)
            self.log_generic(tr_log(f"[已加入佇列] {disp_name}"))
            if not self._generic_dl_running:
                self.after(0, self._start_generic_queue_worker)

        if added_cnt > 0:
            self.log_generic(tr_log(f"[下載佇列] 本次共加入 {added_cnt} 個任務（可滑鼠拖曳調整順序）。"))

    def _start_generic_queue_worker(self) -> None:
        if self._generic_dl_running:
            return
        self._generic_dl_running = True
        snap_live_from_start = bool(self.live_from_start_var.get()) if hasattr(self, "live_from_start_var") else False
        self._snap_prefer_streamlink_twitch = bool(self.prefer_streamlink_twitch_var.get()) if hasattr(self, "prefer_streamlink_twitch_var") else True
        self._snap_youtube_sponsorblock = bool(self.youtube_sponsorblock_var.get()) if hasattr(self, "youtube_sponsorblock_var") else False
        snap_default_browser = self._get_selected_browser()
        self.generic_stop_btn.configure(state="normal")
        self.generic_dl_btn.configure(text=tr_text("★ 加入下載佇列"))

        def _work() -> None:
            ok_cnt = 0
            try:
                while True:
                    # 只要平行直播側錄池尚有任何直播錄製中，一般 VOD 佇列保持禮讓等待；
                    # 若側錄池釋出空位（< MAX_CONCURRENT_LIVE_RECORDS）且佇列中有因達上限而等候的直播任務，優先放行該直播接續側錄
                    active_lives = self._active_live_records_snapshot()
                    task: Optional[GenericDownloadTask] = None
                    was_waiting_live_slot = False
                    if active_lives:
                        if len(active_lives) < self.MAX_CONCURRENT_LIVE_RECORDS:
                            with self._generic_queue_lock:
                                task = next(
                                    (t for t in self._generic_tasks if t.status == "排隊中" and getattr(t, "waiting_live_slot", False)),
                                    None,
                                )
                                if task is not None:
                                    task.status = "下載中"
                                    task.note = "探測直播狀態中..."
                                    task.waiting_live_slot = False
                                    was_waiting_live_slot = True
                        if task is None:
                            self.log_generic(tr_log("[禮讓直播側錄] 目前尚有進行中直播錄製中，一般 VOD 佇列暫停等候全部直播結束後自動續傳。"))
                            break
                    else:
                        with self._generic_queue_lock:
                            # 若有指定插隊目標，優先抓它；否則依目前佇列順序抓第一個「排隊中」
                            if self._generic_preempt_target_id:
                                pid = self._generic_preempt_target_id
                                self._generic_preempt_target_id = None
                                task = next((t for t in self._generic_tasks if t.task_id == pid and t.status == "排隊中"), None)
                            if task is None:
                                task = next((t for t in self._generic_tasks if t.status == "排隊中"), None)
                            if task is None:
                                break
                            task.status = "下載中"
                            task.note = "下載中..."
                            task.waiting_live_slot = False
                    try:
                        self.after(0, self._refresh_generic_queue_tree)
                    except (tk.TclError, RuntimeError):
                        pass

                    token = DownloadCancelToken()
                    self._generic_cancel_token = token
                    browser = task.browser if task.browser is not None else snap_default_browser
                    disp_task = task.display_name or task.target_url
                    self.log_generic(tr_log(f"[背景佇列] 開始背景工作：{disp_task}"))
                    # 前置檢查是否為正在進行中的直播（X/Twitter 等貼文影片直接略過直播探測，避免無謂等待）
                    has_explicit_range = bool(task.segments) or (task.start_sec is not None) or (task.end_sec is not None)
                    fast_vod = is_non_live_social_post_url(task.target_url)
                    if fast_vod:
                        self.log_generic(tr_log(f"[背景佇列] 偵測為社群貼文影片（略過直播探測），直接解析下載：{disp_task}"))
                    elif not task.allow_playlist and not has_explicit_range:
                        is_live_now, live_meta = False, {}
                        try:
                            is_live_now, live_meta = probe_is_live_stream(
                                task.target_url,
                                cookies_from_browser=browser or None,
                                cancel_token=token,
                            )
                        except DownloadCancelledError:
                            with self._generic_queue_lock:
                                if task in self._generic_tasks:
                                    task.status = "已停止"
                                    task.note = "已手動停止"
                            try:
                                self.after(0, self._refresh_generic_queue_tree)
                            except (tk.TclError, RuntimeError):
                                pass
                            self._set_generic_progress(0.0, tr_log("待命"))
                            break
                        except Exception as probe_exc:
                            self.log_generic(tr_log(f"[背景佇列] 直播狀態探測略過（{probe_exc}），改以一般影片下載。"))
                        if is_live_now:
                            ok_live, msg_live = self._start_parallel_live_recording(
                                task.target_url,
                                quality=task.quality,
                                browser=browser or None,
                                title=live_meta.get("title") or task.display_name,
                                uploader=live_meta.get("uploader") or "",
                                live_session_id=live_meta.get("live_session_id") or "",
                                live_from_start=snap_live_from_start,
                            )
                            is_dup_live = "已在平行側錄中" in msg_live
                            with self._generic_queue_lock:
                                if ok_live or is_dup_live:
                                    if task in self._generic_tasks:
                                        self._generic_tasks.remove(task)
                                else:
                                    task.status = "排隊中"
                                    task.note = msg_live[:45]
                                    task.waiting_live_slot = True
                            if not ok_live:
                                self.log_generic(tr_log(f"[平行直播側錄] {msg_live}"))
                            try:
                                self.after(0, self._refresh_generic_queue_tree)
                            except (tk.TclError, RuntimeError):
                                pass
                            if ok_live:
                                break
                            if is_dup_live:
                                continue
                            break
                        if was_waiting_live_slot and self._active_live_records_snapshot():
                            # 等候名額期間該場直播已關台轉為 VOD，但仍有其他直播側錄中，改為禮讓暫停
                            with self._generic_queue_lock:
                                task.status = "已暫停"
                                task.note = "已暫停，等待直播側錄完成後自動續傳"
                            try:
                                self.after(0, self._refresh_generic_queue_tree)
                            except (tk.TclError, RuntimeError):
                                pass
                            break
                    if token.is_cancelled():
                        with self._generic_queue_lock:
                            if task in self._generic_tasks:
                                task.status = "已停止"
                                task.note = "已手動停止"
                        self.after(0, self._refresh_generic_queue_tree)
                        self._set_generic_progress(0.0, tr_log("待命"))
                        break

                    est_dur = (task.end_sec - (task.start_sec or 0)) if task.end_sec is not None else 0
                    est_bytes = estimate_vod_download_bytes(duration_sec=est_dur, video_only=True) if est_dur > 0 else (500 * 1024 * 1024)
                    if not self._ensure_disk_space(
                        task.out_dir, est_bytes, f"下載 {task.display_name or '影片'}",
                        show_dialog=not task.background_direct,
                    ):
                        with self._generic_queue_lock:
                            task.status = "失敗"
                            task.note = "磁碟空間不足"
                        self.after(0, self._refresh_generic_queue_tree)
                        break

                    self.log_generic(
                        tr_log(f"[全平台純下載] 開始{'（清單／頻道建資料夾）' if task.allow_playlist else ''}：{task.display_name or task.target_url}")
                    )
                    dl_start_ts = time.time()
                    self._set_generic_progress(-1, tr_log("正在解析影片資訊..."))
                    try:
                        res = download_generic_video(
                            url=task.target_url,
                            output_dir=task.out_dir,
                            quality_label=task.quality,
                            cookies_from_browser=browser or None,
                            start_sec=task.start_sec,
                            end_sec=task.end_sec,
                            segments=task.segments,
                            video_duration_sec=task.video_duration_sec,
                            allow_playlist=task.allow_playlist,
                            custom_filename=task.custom_name,
                            live_from_start=snap_live_from_start,
                            prefer_streamlink_twitch=bool(getattr(self, "_snap_prefer_streamlink_twitch", True)),
                            youtube_sponsorblock=bool(getattr(self, "_snap_youtube_sponsorblock", False)),
                            cancel_token=token,
                            log=self.log_generic,
                            progress_cb=lambda p, s: self._set_generic_progress(p, s),
                            referer=getattr(task, "referer", "") or "",
                            user_agent=getattr(task, "user_agent", "") or "",
                        )
                        files_got = res.get("files") or [Path(res["file"])]
                        ok_cnt += len(files_got)
                        if task.allow_playlist:
                            folder = Path(res.get("folder") or files_got[0].parent)
                            self._append_generic_history(f"資料夾({len(files_got)})", task.target_url, folder)
                            self.log_generic(tr_log(f"[完成] 清單／頻道共 {len(files_got)} 檔：{folder}"))
                        else:
                            saved = Path(res["file"])
                            # 本機直播庫僅收錄直播側錄／非全平台下載目錄之直播素材，嚴格排除分頁 4 全平台一般影片下載（video_downloads/）
                            generic_dl_root = (Path(__file__).resolve().parent / "video_downloads").resolve()
                            def _in_generic_video_dir(fp: Path) -> bool:
                                try:
                                    fp.resolve().relative_to(generic_dl_root)
                                    return True
                                except (OSError, ValueError):
                                    return False

                            res_is_live = bool(res.get("is_live"))
                            if res_is_live:
                                # 前置探測漏判、改由下載核心偵測為直播側錄：將錄影檔從分頁 4 目錄移入直播素材庫 downloads/ 實體分流
                                moved_map: dict[str, Path] = {}
                                relocated: List[Path] = []
                                for f_one in files_got:
                                    src_p = Path(f_one)
                                    dst_p = self._relocate_live_file_to_library_dir(
                                        src_p,
                                        source_url=task.target_url,
                                        title=str(res.get("title") or task.display_name or ""),
                                        live_session_id=str(res.get("live_session_id") or ""),
                                        recorded_at=dl_start_ts,
                                        source_root=task.out_dir,
                                    )
                                    moved_map[str(src_p)] = dst_p
                                    relocated.append(dst_p)
                                files_got = relocated
                                saved = moved_map.get(str(saved)) or self._relocate_live_file_to_library_dir(
                                    saved,
                                    source_url=task.target_url,
                                    title=str(res.get("title") or task.display_name or ""),
                                    live_session_id=str(res.get("live_session_id") or ""),
                                    recorded_at=dl_start_ts,
                                    source_root=task.out_dir,
                                )
                                self.log_generic(tr_log(f"[直播側錄] 已存入直播素材庫：{saved}"))
                            else:
                                self._append_generic_history("已完成", task.target_url, saved)
                                self.log_generic(tr_log(f"[完成] 已儲存：{saved}"))

                            is_live_rec = res_is_live or (saved.suffix.lower() == ".mkv" and not _in_generic_video_dir(saved))
                            if is_live_rec:
                                has_range = bool(task.segments) or (task.start_sec is not None) or (task.end_sec is not None)
                                seg_kind = "range_clip" if has_range else "live_record"
                                raw_title = str(res.get("title") or task.display_name or saved.stem).strip()
                                raw_uploader = str(res.get("uploader") or "").strip()
                                live_sess = str(res.get("live_session_id") or "").strip()
                                if task.segments and len(files_got) == len(task.segments):
                                    for f_one, (seg_s, seg_e) in zip(files_got, task.segments):
                                        self._register_stream_file_to_library(
                                            Path(f_one),
                                            task.target_url,
                                            title=raw_title,
                                            uploader=raw_uploader,
                                            kind="range_clip",
                                            recorded_at=dl_start_ts,
                                            start_sec=seg_s,
                                            end_sec=seg_e,
                                            live_session_id=live_sess,
                                        )
                                else:
                                    for f_one in files_got:
                                        self._register_stream_file_to_library(
                                            Path(f_one),
                                            task.target_url,
                                            title=raw_title,
                                            uploader=raw_uploader,
                                            kind=seg_kind,
                                            recorded_at=dl_start_ts,
                                            start_sec=task.start_sec,
                                            end_sec=task.end_sec,
                                            live_session_id=live_sess,
                                        )
                        with self._generic_queue_lock:
                            if task in self._generic_tasks:
                                self._generic_tasks.remove(task)
                        self.after(0, self._refresh_generic_queue_tree)
                    except DownloadPausedForLiveError:
                        # 禮讓平行直播側錄：保留 .part / .ytdl 斷點檔，將此筆 VOD 插回佇列最前端待續傳
                        live_still_active = bool(self._active_live_records_snapshot())
                        with self._generic_queue_lock:
                            if live_still_active:
                                task.status = "已暫停"
                                task.note = "已暫停，等待直播側錄完成後自動續傳"
                            else:
                                task.status = "排隊中"
                                task.note = "斷點續傳中..."
                                self._generic_bridge_restart_requested = True
                            if task in self._generic_tasks:
                                self._generic_tasks.remove(task)
                            self._generic_tasks.insert(0, task)
                        self.after(0, self._refresh_generic_queue_tree)
                        self._set_generic_progress(0.0, tr_log("已暫停（禮讓直播側錄中）" if live_still_active else "準備續傳 VOD..."))
                        break
                    except LiveRangeBlockedError as exc:
                        with self._generic_queue_lock:
                            task.status = "已攔截"
                            task.note = "進行中直播不支援區間下載"
                        self.log(str(exc))
                        self.log_generic(str(exc))
                        self.after(0, self._refresh_generic_queue_tree)
                        break
                    except DownloadCancelledError as exc:
                        if self._generic_preempt_target_id:
                            # 插隊切換：將原慢速項目放回佇列尾端（保持排隊中，不丟失），立刻接續下載指定項目
                            with self._generic_queue_lock:
                                task.status = "排隊中"
                                task.note = "已讓位給優先項"
                                if task in self._generic_tasks:
                                    self._generic_tasks.remove(task)
                                    self._generic_tasks.append(task)
                            self.after(0, self._refresh_generic_queue_tree)
                            self.log_generic(tr_log(f"[已讓位] {task.custom_name or task.target_url} 已暫停並排至後方，切換至指定項目。"))
                            continue
                        with self._generic_queue_lock:
                            if task in self._generic_tasks:
                                task.status = "已停止"
                                task.note = "已手動停止"
                        self.after(0, self._refresh_generic_queue_tree)
                        self.log_generic(tr_log(f"[已停止] {exc}"))
                        self._set_generic_progress(0.0, tr_log("待命"))
                        break
                    except Exception as exc:
                        with self._generic_queue_lock:
                            if task in self._generic_tasks:
                                task.status = "失敗"
                                task.note = str(exc).splitlines()[0][:50]
                        self.after(0, self._refresh_generic_queue_tree)
                        self.log_generic(tr_log(f"[失敗] {task.target_url}：{exc}（可切換登入／公開後點「↻ 重試失敗項」）"))

                self._set_generic_progress(100.0 if ok_cnt > 0 else 0.0, tr_log(f"佇列處理完畢（完成 {ok_cnt} 檔）" if ok_cnt > 0 else "待命"))
            finally:
                with self._generic_queue_lock:
                    for t_rem in self._generic_tasks:
                        if t_rem.status == "下載中":
                            t_rem.status = "失敗"
                            if not t_rem.note or t_rem.note == "下載中...":
                                t_rem.note = "下載異常中斷"
                self._generic_dl_running = False
                self._generic_cancel_token = None
                self._generic_preempt_target_id = None
                def _reset_btns() -> None:
                    if not self.winfo_exists():
                        return
                    self._refresh_generic_queue_tree()
                    self.generic_dl_btn.configure(state="normal", text=tr_text("★ 加入並開始下載"))
                    self._sync_live_stop_buttons()
                    if self._generic_bridge_restart_requested and not self._shutdown_started:
                        self._generic_bridge_restart_requested = False
                        self._start_generic_queue_worker()
                try:
                    self.after(0, _reset_btns)
                except (tk.TclError, RuntimeError):
                    pass

        self._run_in_thread(_work)

    def _build_media_tools_tab(self, parent: ttk.Frame) -> None:
        """分頁 3：圖片 / GIF 下載（下載確認視窗可改檔名、WebP 直接轉 PNG/JPEG、歷史紀錄與 ⋮ 選單、獨立執行日誌）"""
        self.media_out_dir_var = tk.StringVar(value=str((Path(__file__).resolve().parent / "image_downloads").resolve()))
        self.media_webp_auto_var = tk.StringVar(value="自動轉為 PNG")

        # 區塊 1：網址下載圖片 / GIF
        img_frame = ttk.LabelFrame(
            parent,
            text="1. 貼上圖片 / GIF 網址（支援直連圖檔、GIF、WebP 與 X / IG / Threads / FB / 微博貼文；可貼多行，開始下載自動清空）",
        )
        img_frame.pack(fill="x", padx=8, pady=(8, 4))

        self.media_url_text = scrolledtext.ScrolledText(img_frame, height=3, font=("Consolas", 10))
        self.media_url_text.pack(fill="x", padx=8, pady=(6, 4))
        self._bind_auto_extract_urls(self.media_url_text, log_fn=self.log_media)

        opt_row = ttk.Frame(img_frame)
        opt_row.pack(fill="x", padx=8, pady=(2, 4))
        ttk.Label(opt_row, text="WebP 下載格式：").pack(side="left")
        _mw_cb = ttk.Combobox(
            opt_row,
            textvariable=self.media_webp_auto_var,
            values=["自動轉為 PNG", "自動轉為 JPEG", "保留原格式 (.webp)"],
            state="readonly",
            width=18,
        )
        _mw_cb.pack(side="left", padx=(4, 12))
        _mw_cb.bind("<<ComboboxSelected>>", lambda _e: self._schedule_save_config(), add="+")
        self.media_dl_btn = ttk.Button(opt_row, text="★ 開始下載圖片 / GIF", command=self.run_media_download, style="Primary.TButton")
        self.media_dl_btn.pack(side="left", padx=(0, 6))
        self.media_stop_btn = ttk.Button(opt_row, text="⏹ 停止下載", command=self.stop_media_download, state="disabled", style="Danger.TButton")
        self.media_stop_btn.pack(side="left", padx=(0, 8))
        ttk.Button(opt_row, text="清空網址", command=lambda: self.media_url_text.delete("1.0", "end")).pack(side="left")

        self.media_status_var = tk.StringVar(value="待命")
        self.media_progress_var = tk.DoubleVar(value=0.0)
        media_prog_row = ttk.Frame(img_frame)
        media_prog_row.pack(fill="x", padx=8, pady=(0, 3))
        ttk.Label(media_prog_row, textvariable=self.media_status_var, width=32, anchor="w").pack(side="left", padx=(0, 6))
        self.media_progress_bar = ttk.Progressbar(
            media_prog_row,
            variable=self.media_progress_var,
            maximum=100.0,
            mode="determinate",
        )
        self.media_progress_bar.pack(side="left", fill="x", expand=True)

        path_row = ttk.Frame(img_frame)
        path_row.pack(fill="x", padx=8, pady=(2, 6))
        self._add_file_row(path_row, 0, "儲存位置：", self.media_out_dir_var, self._pick_media_out_dir)

        # 區塊 2：下載歷史紀錄與執行日誌並排顯示
        m_bottom_row = ttk.Frame(parent)
        m_bottom_row.pack(fill="both", expand=True, padx=12, pady=(4, 6))
        m_bottom_row.columnconfigure(0, weight=4)
        m_bottom_row.columnconfigure(1, weight=3, minsize=380)
        m_bottom_row.rowconfigure(0, weight=1)

        m_hist_frame = ttk.LabelFrame(m_bottom_row, text="2. 下載歷史紀錄（重開保留｜雙擊預覽｜右鍵或 ⋮ 批次操作）")
        m_hist_frame.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        mh_box = ttk.Frame(m_hist_frame)
        mh_box.pack(fill="both", expand=True, padx=6, pady=4)

        mh_cols = ("idx", "status", "file", "url", "more")
        self.media_tree = ttk.Treeview(mh_box, columns=mh_cols, show="headings", height=6, selectmode="extended")
        enable_drag_multi_select(self.media_tree)
        self.media_tree.heading("idx", text="#")
        self.media_tree.heading("status", text="狀態")
        self.media_tree.heading("file", text="儲存檔案")
        self.media_tree.heading("url", text="來源網址")
        self.media_tree.heading("more", text="⋮")
        self.media_tree.column("idx", width=36, anchor="center", stretch=False)
        self.media_tree.column("status", width=70, anchor="center", stretch=False)
        self.media_tree.column("file", width=340, anchor="w")
        self.media_tree.column("url", width=380, anchor="w")
        self.media_tree.column("more", width=34, anchor="center", stretch=False)

        mh_scroll = ttk.Scrollbar(mh_box, orient="vertical", command=self.media_tree.yview)
        self.media_tree.configure(yscrollcommand=mh_scroll.set)
        self.media_tree.pack(side="left", fill="both", expand=True)
        mh_scroll.pack(side="right", fill="y")
        self.media_tree.bind("<Double-1>", self._on_media_tree_double_click)
        self.media_tree.bind("<Button-1>", self._on_media_tree_click)
        self.media_tree.bind("<Button-3>", self._on_media_tree_right_click)
        self.media_tree.bind("<Delete>", lambda _e: self._media_sel_delete())
        self.media_tree.bind("<BackSpace>", lambda _e: self._media_sel_delete())
        self._bind_tree_select_all(self.media_tree)

        # 區塊 3：分頁 5 專屬執行日誌（與歷史紀錄並排）
        m_log_frame = ttk.LabelFrame(m_bottom_row, text="執行日誌（圖片 / GIF 下載）")
        m_log_frame.grid(row=0, column=1, sticky="nsew")
        self.media_log_box = scrolledtext.ScrolledText(m_log_frame, state="disabled", height=7, width=34, font=("Consolas", 9))
        self.media_log_box.pack(fill="both", expand=True, padx=6, pady=4)

    def _append_media_history(self, status: str, url: str, fpath: Path, persist: bool = True) -> None:
        if threading.current_thread() is not threading.main_thread():
            try:
                self.after(0, lambda: self._append_media_history(status, url, fpath, persist))
            except (tk.TclError, RuntimeError):
                pass
            return
        if fpath and str(fpath) not in ("", ".") and url:
            try:
                self._url_map_by_path[str(fpath.resolve()).lower()] = url
            except Exception:
                pass
        if persist and fpath and fpath.exists():
            self._media_dl_history.insert(0, (status, url, fpath))
            self._save_download_history()
            self.after(0, lambda: self._sync_folder_history("media"))
            return
        idx = len(self._media_dl_history)
        self._media_dl_history.append((status, url, fpath))
        def _ins() -> None:
            disp = f"📁 {fpath.name}" if fpath.is_dir() else (fpath.name if fpath.name else "-")
            self.media_tree.insert("", "end", iid=str(idx), values=(f"{idx + 1:02d}", status, disp, url, "⋮"))
        _ins()

    def _get_selected_media_entries(self) -> List[tuple[str, str, str, Path]]:
        sel = self.media_tree.selection()
        if not sel:
            messagebox.showinfo(tr_log("提示"), tr_log("請先在下載歷史清單中點選至少一個項目。"))
            return []
        out: List[tuple[str, str, str, Path]] = []
        for iid in sel:
            try:
                idx = int(iid)
            except ValueError:
                continue
            if 0 <= idx < len(self._media_dl_history):
                status, url, fpath = self._media_dl_history[idx]
                out.append((iid, status, url, fpath))
        return out

    def _on_media_tree_double_click(self, _event: object = None) -> None:
        items = self._get_selected_media_entries()
        if items and items[0][3].is_file():
            try:
                if os.name == "nt":
                    os.startfile(str(items[0][3].resolve()))  # type: ignore[attr-defined]
                else:
                    subprocess.Popen(["xdg-open", str(items[0][3].resolve())])
            except Exception as exc:
                messagebox.showerror(tr_log("開啟失敗"), str(exc))

    def _media_sel_open_folder(self) -> None:
        items = self._get_selected_media_entries()
        if not items:
            return
        if len(items) == 1:
            self._action_open_in_folder(items[0][3])
            return
        opened: set[str] = set()
        for _iid, _st, _u, fp in items:
            if not fp or not fp.exists():
                continue
            folder = fp.resolve() if fp.is_dir() else fp.resolve().parent
            key = str(folder).lower()
            if key not in opened:
                opened.add(key)
                self._action_open_in_folder(folder)

    def _media_sel_copy_url(self) -> None:
        items = self._get_selected_media_entries()
        if items:
            self._action_copy_urls([it[2] for it in items], self.log_media)

    def _media_sel_open_url(self) -> None:
        items = self._get_selected_media_entries()
        if items:
            self._action_open_urls_in_browser([it[2] for it in items])

    def _media_sel_delete(self) -> None:
        items = self._get_selected_media_entries()
        if not items:
            return
        target_paths = [it[3] for it in items]
        # 刪除前先釋放預覽元件對圖片的參照，避免 Windows 檔案鎖定或殘留舊縮圖
        self._clear_media_preview_if_needed(target_paths)
        deleted_set = {_download_history_path_key(p) for p in self._action_delete_paths(target_paths, self.log_media)}
        if not deleted_set:
            return
        _mark_deleted_download_history(self._media_dl_history, deleted_set)
        for key in deleted_set:
            self._url_map_by_path.pop(key, None)
        self._sync_folder_history("media", force=True)
        self._save_download_history()
        self._clear_media_preview_if_needed()

    def _on_media_tree_click(self, event: tk.Event) -> Optional[str]:
        col = self.media_tree.identify_column(event.x)
        row = self.media_tree.identify_row(event.y)
        if row and col == "#5":
            cur_sel = self.media_tree.selection()
            if row not in cur_sel:
                self.media_tree.selection_set(row)
                cur_sel = (row,)
            self._show_item_context_menu(
                event,
                self._media_sel_open_folder,
                self._media_sel_copy_url,
                self._media_sel_open_url,
                self._media_sel_delete,
                count=len(cur_sel),
            )
            return "break"
        return None

    def _on_media_tree_right_click(self, event: tk.Event) -> None:
        row = self.media_tree.identify_row(event.y)
        if row:
            cur_sel = self.media_tree.selection()
            if row not in cur_sel:
                self.media_tree.selection_set(row)
                cur_sel = (row,)
            self._show_item_context_menu(
                event,
                self._media_sel_open_folder,
                self._media_sel_copy_url,
                self._media_sel_open_url,
                self._media_sel_delete,
                count=len(cur_sel),
            )

    def _pick_media_out_dir(self) -> None:
        p = filedialog.askdirectory()
        if p:
            self.media_out_dir_var.set(p)
            self._save_config()
            self._sync_folder_history("media", force=True)

    def _set_media_progress(self, pct: float, status: str) -> None:
        v = max(0.0, min(100.0, float(pct)))

        def _upd() -> None:
            if not self.winfo_exists():
                return
            if hasattr(self, "media_progress_var"):
                self.media_progress_var.set(v)
            if hasattr(self, "media_status_var"):
                self.media_status_var.set(f"{status} ({v:.0f}%)" if 0.0 < v < 100.0 else status)

        try:
            self.after(0, _upd)
        except (tk.TclError, RuntimeError):
            pass

    def run_media_download(self) -> None:
        """執行分頁 3 圖片／GIF 下載（開始下載後自動清空網址欄位）"""
        if self._media_dl_running:
            messagebox.showinfo(tr_log("提示"), tr_log("圖片 / GIF 下載正在執行中，請稍候！"))
            return
        urls = parse_urls_from_text(self.media_url_text.get("1.0", "end"))
        if not urls:
            messagebox.showwarning(tr_log("提示"), tr_log("請先貼上至少一個圖片、GIF 或社群貼文網址！"))
            return

        out_dir = Path(self.media_out_dir_var.get().strip() or (Path(__file__).resolve().parent / "image_downloads"))
        webp_action = normalize_webp_action(self.media_webp_auto_var.get())
        browser = self._get_selected_browser()
        self._save_config()

        if not self._ensure_disk_space(out_dir, max(50 * 1024 * 1024, len(urls) * 15 * 1024 * 1024), "下載圖片 / GIF"):
            return

        download_plan: List[tuple[str, str]] = []
        opened_or_skipped: List[str] = []
        for u_item in urls:
            stem_guess = sanitize_download_title(Path(urllib.parse.urlsplit(u_item).path).stem) or "image"
            existing_media = find_existing_media_file(
                out_dir, stem_guess, u_item, webp_action, self._url_map_by_path
            )
            if existing_media is not None:
                act = self._handle_existing_file_action(
                    existing_media, out_dir, existing_media.suffix, "media", self.log_media
                )
                if act == "cancel":
                    break
                opened_or_skipped.append(u_item)
                continue

            item_custom = ""
            if len(urls) == 1:
                host_guess = urllib.parse.urlsplit(u_item).netloc or "網頁"
                meta0 = {
                    "title": u_item[:90] + ("..." if len(u_item) > 90 else ""),
                    "uploader": host_guess,
                    "duration_sec": 0,
                    "filesize_bytes": 5 * 1024 * 1024,
                    "expected_folder": stem_guess,
                    "expected_filename": f"{stem_guess}（依實際格式自動決定副檔名）",
                }
                confirm, item_custom = self._ask_confirm_new_download(
                    meta0,
                    target_dir=out_dir,
                    allow_video_only=False,
                    allow_rename=True,
                    is_media=True,
                )
                if confirm == "cancel":
                    self.log_media(tr_log(f"[取消] 使用者取消下載：{u_item}"))
                    return
                if item_custom:
                    collided_media = find_existing_media_file(out_dir, item_custom, u_item, webp_action)
                    if collided_media is not None:
                        act = self._handle_existing_file_action(
                            collided_media, out_dir, collided_media.suffix, "media", self.log_media
                        )
                        if act == "cancel":
                            return
                        opened_or_skipped.append(u_item)
                        continue
            download_plan.append((u_item, item_custom))

        if not download_plan:
            if opened_or_skipped:
                rem_after_open = [u for u in urls if u not in set(opened_or_skipped)]
                self.media_url_text.delete("1.0", "end")
                if rem_after_open:
                    self.media_url_text.insert("1.0", "\n".join(rem_after_open) + "\n")
            return

        token = DownloadCancelToken()
        self._media_cancel_token = token
        self._media_dl_running = True
        self.media_dl_btn.configure(state="disabled", text=tr_text("下載中..."))
        self.media_stop_btn.configure(state="normal")
        self._set_media_progress(0.0, tr_log(f"準備下載 {len(download_plan)} 個網址..."))

        def _work() -> None:
            total_saved = 0
            was_cancelled = False
            succeeded_media_urls: set[str] = set(opened_or_skipped)
            total_plan = max(1, len(download_plan))
            try:
                self.log_media(tr_log(f"=== 開始下載 {len(download_plan)} 個網址的圖片 / GIF（WebP 處理：{webp_action}，存至 {out_dir}）==="))
                for i, (u, item_custom_name) in enumerate(download_plan, start=1):
                    if token.is_cancelled():
                        was_cancelled = True
                        break
                    self._set_media_progress(
                        ((i - 1) / float(total_plan)) * 100.0,
                        tr_log(f"正在下載圖片 / GIF [{i}/{total_plan}]..."),
                    )
                    self.log_media(tr_log(f"[{i}/{len(download_plan)}] 處理：{u}"))
                    try:
                        files = download_image_or_gif(
                            url=u,
                            output_dir=out_dir,
                            webp_action=webp_action,
                            custom_filename=item_custom_name,
                            cookies_from_browser=browser or None,
                            cancel_token=token,
                            log=self.log_media,
                        )
                        total_saved += len(files)
                        succeeded_media_urls.add(u)
                        for f in files:
                            self._append_media_history("完成", u, f)
                            self.log_media(tr_log(f"  -> 已儲存：{f}"))
                        self._set_media_progress(
                            (i / float(total_plan)) * 100.0,
                            tr_log(f"已完成 [{i}/{total_plan}]（共 {total_saved} 檔）"),
                        )
                    except DownloadPausedForLiveError:
                        was_cancelled = True
                        self.log_media(tr_log("[已暫停] 禮讓進行中直播側錄，暫停圖片／GIF 批次下載。"))
                        break
                    except DownloadCancelledError as exc:
                        was_cancelled = True
                        self.log_media(tr_log(f"  -> [已停止] {exc}"))
                        break
                    except Exception as exc:
                        self._append_media_history("失敗", u, Path())
                        self.log_media(tr_log(f"  -> 失敗：{exc}"))

                # 僅移除已成功下載的網址；失敗或取消的網址保留於輸入框方便重試
                if succeeded_media_urls:
                    rem_media = [u for u in urls if u not in succeeded_media_urls]
                    def _upd_media_urls() -> None:
                        self.media_url_text.delete("1.0", "end")
                        if rem_media:
                            self.media_url_text.insert("1.0", "\n".join(rem_media) + "\n")
                    self.after(0, _upd_media_urls)

                if was_cancelled:
                    self._set_media_progress(0.0, tr_log("已停止下載"))
                    self.log_media(tr_log("=== 圖片 / GIF 下載已中途停止並恢復至下載前狀態 ==="))
                else:
                    self._set_media_progress(100.0, tr_log(f"下載完成：共儲存 {total_saved} 個檔案"))
                    self.log_media(tr_log(f"=== 圖片 / GIF 下載完成：共儲存 {total_saved} 個檔案 ==="))
            finally:
                self._media_dl_running = False
                self._media_cancel_token = None
                def _reset_media_btns() -> None:
                    if not self.winfo_exists():
                        return
                    self.media_dl_btn.configure(state="normal", text=tr_text("★ 開始下載圖片 / GIF"))
                    self.media_stop_btn.configure(state="disabled")
                try:
                    self.after(0, _reset_media_btns)
                except (tk.TclError, RuntimeError):
                    pass

        self._run_in_thread(_work)

    def _add_file_row(
        self,
        parent: ttk.Widget,
        row: int,
        label: str,
        var: tk.StringVar,
        cmd: Callable[[], None],
    ) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="e", padx=6, pady=3)
        ent = ttk.Entry(parent, textvariable=var, width=72)
        ent.grid(row=row, column=1, sticky="ew", padx=4, pady=3)
        ent.bind("<FocusOut>", lambda _e: self._schedule_save_config(), add="+")
        ent.bind("<Return>", lambda _e: self._schedule_save_config(), add="+")
        ttk.Button(parent, text="瀏覽...", command=cmd).grid(row=row, column=2, padx=6, pady=3)
        parent.columnconfigure(1, weight=1)

    def _set_preset_fields(self, cfg_name: str) -> bool:
        cfg = PRESETS.get(cfg_name)
        if not cfg:
            return False
        self.multiplier_var.set(cfg["multiplier"])
        self.top_k_var.set(cfg["top_k"])
        self.merge_gap_var.set(cfg["merge_gap"])
        self.before_sec_var.set(cfg["before_sec"])
        self.after_sec_var.set(cfg["after_sec"])
        self.padding_var.set(cfg["padding"])
        return True

    def _maybe_auto_apply_preset_for_title(self, title: str) -> Optional[str]:
        """若主畫面情境預設為「自動依標題偵測」，依直播標題自動套用對應參數"""
        if to_canonical_zh(self.preset_var.get().strip()) != BATCH_PRESET_AUTO:
            return None
        clean_title = title.strip()
        if not clean_title:
            return None
        detected = detect_preset_by_title(clean_title)
        if threading.current_thread() is threading.main_thread():
            self._set_preset_fields(detected)
        else:
            evt = threading.Event()
            def _apply_on_ui() -> None:
                self._set_preset_fields(detected)
                evt.set()
            self.after(0, _apply_on_ui)
            evt.wait(timeout=3.0)
        self.log(tr_log(f"[自動偵測預設] 依標題自動套用「{detected}」。"))
        return detected

    def _apply_preset(self, _event: object = None) -> None:
        name = to_canonical_zh(self.preset_var.get())
        if name == BATCH_PRESET_AUTO:
            self._save_config()
            cur_title = self.vod_title_var.get().strip()
            if cur_title:
                self._maybe_auto_apply_preset_for_title(cur_title)
            else:
                self.log(tr_log("[設定] 已切換為「自動依標題偵測」，載入或下載影片時將自動套用對應情境。"))
            return
        if not self._set_preset_fields(name):
            return
        self._save_config()
        self.log(tr_log(f"[設定] 已套用情境預設「{name}」並自動儲存。"))

    # ========================================
    # 分頁 4：影片轉 SRT 字幕（跨顯卡多引擎適配）
    # ========================================
    def _build_srt_tab(self, parent: ttk.Frame) -> None:
        # 1. 硬體與引擎偵測提示列
        hw_bar = ttk.Frame(parent)
        hw_bar.pack(fill="x", padx=10, pady=(8, 2))
        ttk.Label(hw_bar, text="本機加速狀態：", font=("Microsoft JhengHei UI", 9, "bold")).pack(side="left")
        ttk.Label(hw_bar, textvariable=self.srt_hw_info_var, foreground="#1a5fb4").pack(side="left", fill="x", expand=True, padx=(4, 6))
        ttk.Button(hw_bar, text="🔄 重新偵測硬體", command=self._srt_detect_hw_async).pack(side="right")
        self.srt_cuda_install_btn = ttk.Button(
            hw_bar, text=t("cuda_runtime.install_button"), command=self._start_cuda_runtime_installation,
        )
        self._cuda_install_buttons.append(self.srt_cuda_install_btn)

        # 2. 影片／音訊／現成 SRT 檔案清單
        file_frame = ttk.LabelFrame(parent, text="1. 選擇影片／音訊（轉出 SRT），或直接選現成 .srt 字幕檔（校對／多國翻譯）")
        file_frame.pack(fill="both", expand=True, padx=10, pady=4)

        fbtn = ttk.Frame(file_frame)
        fbtn.pack(fill="x", padx=8, pady=(6, 4))
        ttk.Button(fbtn, text="選擇影片 / SRT 檔...", command=self._srt_add_files).pack(side="left", padx=(0, 6))
        ttk.Button(fbtn, text="加入整個資料夾...", command=self._srt_add_folder).pack(side="left", padx=(0, 6))
        ttk.Button(fbtn, text="🎵 歌詞／純文字對齊時間軸", command=self._open_lyrics_align_dialog).pack(side="left", padx=(0, 6))
        ttk.Button(fbtn, text="移除選取", command=self._srt_remove_selected).pack(side="left", padx=(0, 6))
        ttk.Button(fbtn, text="清空清單", command=self._srt_clear_all).pack(side="left")
        ttk.Label(fbtn, text="（支援 MP4 / MKV / MP3 / WAV 與現成 SRT 直接翻譯）", foreground="#555").pack(side="right")

        tw = ttk.Frame(file_frame)
        tw.pack(fill="both", expand=True, padx=8, pady=(0, 6))
        cols = ("status", "name", "out_srt", "dir")
        self.srt_tree = ttk.Treeview(tw, columns=cols, show="headings", selectmode="extended", height=7)
        enable_drag_multi_select(self.srt_tree)
        self.srt_tree.heading("status", text="狀態")
        self.srt_tree.heading("name", text="來源影片／音訊")
        self.srt_tree.heading("out_srt", text="輸出 SRT 檔名")
        self.srt_tree.heading("dir", text="所在資料夾")
        self.srt_tree.column("status", width=110, anchor="center", stretch=False)
        self.srt_tree.column("name", width=260, anchor="w")
        self.srt_tree.column("out_srt", width=240, anchor="w")
        self.srt_tree.column("dir", width=240, anchor="w")
        sb = ttk.Scrollbar(tw, orient="vertical", command=self.srt_tree.yview)
        self.srt_tree.configure(yscrollcommand=sb.set)
        self.srt_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.srt_tree.bind("<Double-1>", lambda _e: self._srt_preview_selected())
        self.srt_tree.bind("<Button-3>", self._on_srt_tree_right_click)
        bind_tree_standard_shortcuts(self.srt_tree, on_delete=self._srt_remove_selected)

        # 3. 引擎與模型設定（適配 NVIDIA / AMD / Intel / CPU）
        cfg_frame = ttk.LabelFrame(parent, text="2. 轉錄引擎與輸出設定（NVIDIA 優先用 CUDA；AMD / Intel 可搭配本機 GGML .bin 模型）")
        cfg_frame.pack(fill="x", padx=10, pady=4)

        r1 = ttk.Frame(cfg_frame)
        r1.pack(fill="x", padx=8, pady=(6, 4))
        ttk.Label(r1, text="轉錄引擎：").pack(side="left")
        self.srt_engine_cb = ttk.Combobox(
            r1,
            textvariable=self.srt_engine_lbl_var,
            values=list(ENGINE_LABEL_TO_KEY.keys()),
            state="readonly",
            width=32,
        )
        self.srt_engine_cb.pack(side="left", padx=(4, 4))
        self.srt_engine_cb.bind("<<ComboboxSelected>>", self._on_srt_engine_selected)
        ttk.Button(r1, text="❓ 怎麼選", command=self._open_asr_model_guide_dialog).pack(side="left", padx=(0, 4))
        ttk.Button(r1, text="🧩 自訂模型", command=self.open_custom_asr_manager_dialog).pack(side="left", padx=(0, 8))
        ttk.Label(r1, text="模型：").pack(side="left")
        self.srt_model_cb = ttk.Combobox(
            r1,
            textvariable=self.srt_model_var,
            values=FASTER_WHISPER_MODELS,
            state="readonly",
            width=14,
        )
        self.srt_model_cb.pack(side="left", padx=(4, 10))
        self.srt_model_cb.bind("<<ComboboxSelected>>", lambda _e: (self._sync_srt_engine_ui_states(), self._save_config()))
        ttk.Label(r1, text="原語言：").pack(side="left")
        self.srt_lang_cb = ttk.Combobox(
            r1,
            textvariable=self.srt_lang_lbl_var,
            values=list(LANGUAGE_LABEL_TO_CODE.keys()),
            state="readonly",
            width=18,
        )
        self.srt_lang_cb.pack(side="left", padx=(4, 4))
        self.srt_lang_cb.bind("<<ComboboxSelected>>", lambda _e: (self._sync_srt_engine_ui_states(), self._save_config()))

        r1b = ttk.Frame(cfg_frame)
        r1b.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Label(r1b, text="輸出語言：").pack(side="left", padx=(0, 4))
        for code, lbl in self._srt_lang_choices:
            ttk.Checkbutton(
                r1b,
                text=lbl,
                variable=self.srt_out_lang_vars[code],
                command=lambda: (self._srt_refresh_tree(), self._schedule_save_config()),
            ).pack(side="left", padx=(0, 6))
        ttk.Button(r1b, text="📖 專名詞庫（含翻譯對照）", command=self.open_whisper_glossary_dialog).pack(side="right")

        self.srt_engine_hint_var = tk.StringVar(
            value="提示：Cohere Transcribe 2（2B / 450M Nano）為選配隔離引擎，已開放全語系直跑；未安裝或執行期例外時將自動退回 Whisper。"
        )
        self.srt_engine_hint_lbl = ttk.Label(
            cfg_frame,
            textvariable=self.srt_engine_hint_var,
            foreground="#555",
            font=("Microsoft JhengHei UI", 8),
        )
        self.srt_engine_hint_lbl.pack(anchor="w", padx=8, pady=(0, 4))

        r2 = ttk.Frame(cfg_frame)
        r2.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Label(r2, text="本機 GGML 模型 (.bin，選填)：").pack(side="left")
        self.srt_ggml_model_entry = ttk.Entry(r2, textvariable=self.srt_ggml_model_var)
        self.srt_ggml_model_entry.pack(side="left", fill="x", expand=True, padx=(4, 4))
        self.srt_ggml_browse_btn = ttk.Button(r2, text="瀏覽...", command=self._srt_pick_ggml_model)
        self.srt_ggml_browse_btn.pack(side="left", padx=(0, 4))
        self.srt_ggml_dl_btn = ttk.Button(r2, text="下載模型...", command=self._srt_open_model_download_dialog)
        self.srt_ggml_dl_btn.pack(side="left", padx=(0, 10))
        ttk.Label(r2, text="GGML CLI (自動內建)：").pack(side="left")
        self.srt_ggml_cli_entry = ttk.Entry(r2, textvariable=self.srt_ggml_cli_var, width=22)
        self.srt_ggml_cli_entry.pack(side="left", padx=(4, 4))
        self.srt_ggml_cli_btn = ttk.Button(r2, text="瀏覽...", command=self._srt_pick_ggml_cli)
        self.srt_ggml_cli_btn.pack(side="left")
        self.srt_ggml_widgets = [
            self.srt_ggml_model_entry,
            self.srt_ggml_browse_btn,
            self.srt_ggml_dl_btn,
            self.srt_ggml_cli_entry,
            self.srt_ggml_cli_btn,
        ]

        r3 = ttk.Frame(cfg_frame)
        r3.pack(fill="x", padx=8, pady=(0, 6))
        ttk.Checkbutton(r3, text="套用「專名詞庫」提高辨識率", variable=self.srt_use_glossary_var,
                        command=self._srt_glossary_toggle).pack(side="left", padx=(0, 8))
        ttk.Label(r3, text="詞庫選擇").pack(side="left")
        self.srt_glossary_cb = ttk.Combobox(r3, width=24, state="readonly")
        self.srt_glossary_cb._vtp_i18n_skip = True
        self.srt_glossary_cb.pack(side="left", padx=(4, 8))
        self.srt_glossary_cb.bind("<<ComboboxSelected>>", self._srt_glossary_selected)
        self._refresh_srt_glossary_choices()
        r3b = ttk.Frame(cfg_frame)
        r3b.pack(fill="x", padx=8, pady=(0, 4))
        ttk.Checkbutton(r3b, text="AI 自動修正原文錯字", variable=self.srt_ai_proofread_var, command=self._schedule_save_config).pack(side="left", padx=(0, 12))
        self.srt_disable_vad_cb = ttk.Checkbutton(
            r3b,
            text=t("tab3.disable_vad"),
            variable=self.srt_disable_vad_var,
            command=self._schedule_save_config,
        )
        self.srt_disable_vad_cb._vtp_i18n_key = "tab3.disable_vad"
        self.srt_disable_vad_cb.pack(side="left", padx=(0, 8))
        self.srt_disable_vad_cb.bind("<Enter>", lambda _e: self._show_srt_vad_tooltip(self.srt_disable_vad_cb), add="+")
        self.srt_disable_vad_cb.bind("<Leave>", lambda _e: self._hide_srt_vad_tooltip(), add="+")
        self.srt_disable_vad_cb.bind("<Destroy>", lambda _e: self._hide_srt_vad_tooltip(), add="+")
        self.srt_retranslate_btn = ttk.Button(
            r3b,
            text=t("tab3.retranslate_residual_btn"),
            command=self._srt_retranslate_residual_action,
        )
        self.srt_retranslate_btn._vtp_i18n_key = "tab3.retranslate_residual_btn"
        self.srt_retranslate_btn.pack(side="right", padx=(4, 0))

        r3_diar = ttk.Frame(cfg_frame)
        r3_diar.pack(fill="x", padx=8, pady=(0, 4))
        self.srt_diarize_cb = ttk.Checkbutton(
            r3_diar,
            text=t("tab3.diarize_enable"),
            variable=self.srt_diarize_enabled_var,
            command=self._on_srt_diarize_toggle,
        )
        self.srt_diarize_cb._vtp_i18n_key = "tab3.diarize_enable"
        self.srt_diarize_cb.pack(side="left", padx=(0, 8))
        self.srt_diarize_spk_lbl = ttk.Label(r3_diar, text=t("tab3.diarize_speakers_lbl"))
        self.srt_diarize_spk_lbl._vtp_i18n_key = "tab3.diarize_speakers_lbl"
        self.srt_diarize_spk_lbl.pack(side="left", padx=(0, 2))
        self.srt_diarize_speakers_cb = ttk.Combobox(
            r3_diar,
            textvariable=self.srt_diarize_speakers_var,
            width=5,
            state="disabled",
        )
        self.srt_diarize_speakers_cb._vtp_i18n_skip = True
        self.srt_diarize_speakers_cb.pack(side="left", padx=(0, 8))
        self.srt_diarize_speakers_cb.bind("<<ComboboxSelected>>", self._on_srt_diarize_speakers_selected)
        self.srt_diarize_out_lbl = ttk.Label(r3_diar, text=t("tab3.diarize_output_lbl"))
        self.srt_diarize_out_lbl._vtp_i18n_key = "tab3.diarize_output_lbl"
        self.srt_diarize_out_lbl.pack(side="left", padx=(0, 2))
        self.srt_diarize_output_cb = ttk.Combobox(
            r3_diar,
            textvariable=self.srt_diarize_output_mode_var,
            width=19,
            state="disabled",
        )
        self.srt_diarize_output_cb._vtp_i18n_skip = True
        self.srt_diarize_output_cb.pack(side="left", padx=(0, 6))
        self.srt_diarize_output_cb.bind("<<ComboboxSelected>>", self._on_srt_diarize_output_selected)
        self.srt_voiceprint_btn = ttk.Button(
            r3_diar,
            text=t("tab3.voiceprint_lib_btn"),
            command=self.open_voiceprint_library_dialog,
        )
        self.srt_voiceprint_btn._vtp_i18n_key = "tab3.voiceprint_lib_btn"
        self.srt_voiceprint_btn.pack(side="left", padx=(0, 4))
        self._refresh_srt_diarize_choices()
        self._sync_srt_diarize_ui_state()

        r3c = ttk.Frame(cfg_frame)
        r3c.pack(fill="x", padx=8, pady=(0, 6))
        ttk.Checkbutton(
            r3c,
            text="輸出到影片同一資料夾",
            variable=self.srt_same_dir_var,
            command=lambda: self._srt_toggle_out_dir_state(save=True),
        ).pack(side="left", padx=(0, 8))
        self.srt_out_dir_entry = ttk.Entry(r3c, textvariable=self.srt_out_dir_var, width=22)
        self.srt_out_dir_entry.pack(side="left", fill="x", expand=True, padx=(4, 4))
        self.srt_out_dir_entry.bind("<FocusOut>", lambda _e: self._schedule_save_config(), add="+")
        self.srt_out_dir_entry.bind("<Return>", lambda _e: self._schedule_save_config(), add="+")
        self.srt_out_dir_btn = ttk.Button(r3c, text="瀏覽...", command=self._srt_pick_out_dir)
        self.srt_out_dir_btn.pack(side="left")
        self._srt_toggle_out_dir_state(save=False)
        self._sync_srt_engine_ui_states()

        # 4. 操作列＋進度條＋獨立日誌
        act = ttk.Frame(parent)
        act.pack(fill="x", padx=10, pady=4)
        self.srt_start_btn = ttk.Button(act, text="★ 開始產生 SRT 字幕", command=lambda: self._srt_start(resume_only=False), style="Primary.TButton")
        self.srt_start_btn.pack(side="left", padx=(0, 6))
        self.srt_resume_btn = ttk.Button(act, text="▶ 接續剩餘進度", command=lambda: self._srt_start(resume_only=True))
        self.srt_resume_btn.pack(side="left", padx=(0, 6))
        self.srt_stop_btn = ttk.Button(act, text="⏹ 停止", command=self._srt_stop, state="disabled", style="Danger.TButton")
        self.srt_stop_btn.pack(side="left", padx=(0, 6))
        ttk.Button(act, text="🧹 清除剩餘進度", command=self._srt_clear_remaining).pack(side="left", padx=(0, 10))
        ttk.Button(act, text="預覽選中 SRT", command=self._srt_preview_selected).pack(side="left", padx=(0, 6))
        ttk.Button(act, text="📂 開啟輸出資料夾", command=self._srt_open_out_dir).pack(side="left")

        self.srt_status_var = tk.StringVar(value="待命（請先選擇一支或多支影片）")
        self.srt_prog_var = tk.DoubleVar(value=0.0)
        self._srt_prog_indet = False
        prog_row = ttk.Frame(parent)
        prog_row.pack(fill="x", padx=10, pady=(0, 4))
        ttk.Label(prog_row, textvariable=self.srt_status_var, width=42, anchor="w").pack(side="left", padx=(0, 8))
        self.srt_prog_bar = ttk.Progressbar(prog_row, variable=self.srt_prog_var, maximum=100.0, mode="determinate")
        self.srt_prog_bar.pack(side="left", fill="x", expand=True)

        log_box_f = ttk.LabelFrame(parent, text="執行日誌（影片轉 SRT 字幕）")
        log_box_f.pack(fill="both", expand=True, padx=10, pady=(0, 8))
        self.srt_log_box = scrolledtext.ScrolledText(log_box_f, height=6, font=("Consolas", 9), state="disabled")
        self.srt_log_box.pack(fill="both", expand=True, padx=6, pady=4)

        # 背景非同步偵測硬體，絕不拖慢主程式啟動速度
        self.after(600, self._srt_detect_hw_async)

    def _srt_detect_hw_async(self) -> None:
        cli = self.srt_ggml_cli_var.get().strip()
        mdl = self.srt_ggml_model_var.get().strip()
        device = self.whisper_device_var.get()

        def _bg() -> None:
            try:
                caps = detect_whisper_capabilities(custom_cli=cli, custom_ggml_model=mdl, device=device)
                status = get_nvidia_cuda_runtime_status(Path(__file__).resolve().parent)
            except Exception as exc:
                status = None
                caps = {"summary": t("cuda_runtime.status_error") + ": " + str(exc)}
            def _ui() -> None:
                if not self.winfo_exists():
                    return
                self._cuda_runtime_status = status
                suffix = ""
                if status:
                    if status.get("has_nvidia") and status.get("runtime_ready"):
                        suffix = " — " + t("cuda_runtime.status_ready")
                    elif status.get("has_nvidia"):
                        suffix = " — " + t("cuda_runtime.status_missing")
                    else:
                        suffix = " — " + t("cuda_runtime.status_no_gpu")
                self.srt_hw_info_var.set(str(caps.get("summary", "")) + suffix)
                self._update_cuda_runtime_widgets(status)
                if not self.srt_ggml_cli_var.get().strip() and caps.get("ggml_cli"):
                    self.srt_ggml_cli_var.set(str(caps["ggml_cli"]))
            try:
                self.after(0, _ui)
            except (tk.TclError, RuntimeError):
                pass

        self._run_in_thread(_bg)

    def _update_cuda_runtime_widgets(self, status: Optional[dict[str, Any]]) -> None:
        """Refresh both persistent one-click entry points on the Tk main thread."""
        if hasattr(self, "srt_cuda_install_btn") and self.srt_cuda_install_btn.winfo_exists():
            if status and status.get("has_nvidia") and not status.get("runtime_ready"):
                if not self.srt_cuda_install_btn.winfo_manager():
                    self.srt_cuda_install_btn.pack(side="right", padx=(0, 6))
            else:
                self.srt_cuda_install_btn.pack_forget()
            self.srt_cuda_install_btn.configure(
                state="disabled" if self._cuda_install_in_progress else "normal"
            )
        dialog = getattr(self, "_settings_window", None)
        if dialog is not None and dialog.winfo_exists() and hasattr(dialog, "_update_cuda_runtime_status"):
            dialog._update_cuda_runtime_status(status, installing=self._cuda_install_in_progress)

    def _schedule_cuda_runtime_startup_prompt(self) -> None:
        """Check asynchronously after startup and only offer installation when all gates pass."""
        if self._cuda_startup_prompt_checked:
            return
        self._cuda_startup_prompt_checked = True
        app_name = Path(sys.argv[0] or "").name.lower()
        if (
            os.environ.get("VTPULSE_SKIP_CUDA_RUNTIME_PROMPT") == "1"
            or os.environ.get("VTPULSE_TEST_MODE") == "1"
            or "test_gui_smoke" in app_name
            or "unittest" in sys.modules
            or "pytest" in sys.modules
        ):
            return
        whisper_device = self.whisper_device_var.get()
        local_only = bool(self.local_only_privacy_var.get()) or is_local_only_privacy_enabled()
        dismissed = bool(self.cuda_runtime_prompt_dismissed)
        if local_only or dismissed or whisper_device == "cpu":
            return

        def _bg() -> None:
            try:
                status = get_nvidia_cuda_runtime_status(Path(__file__).resolve().parent)
            except Exception:
                return
            def _ui() -> None:
                if (
                    self.winfo_exists()
                    and should_prompt_nvidia_cuda_install(
                        status,
                        self.whisper_device_var.get(),
                        bool(self.local_only_privacy_var.get()) or is_local_only_privacy_enabled(),
                        bool(self.cuda_runtime_prompt_dismissed),
                    )
                    and not self._cuda_runtime_prompt_shown
                ):
                    self._cuda_runtime_prompt_shown = True
                    self._cuda_runtime_status = status
                    self._show_cuda_runtime_welcome()
                self._update_cuda_runtime_widgets(status)
            try:
                self.after(0, _ui)
            except (tk.TclError, RuntimeError):
                pass

        self._run_in_thread(_bg)

    def open_env_check_dialog(
        self,
        *,
        preloaded_report: Optional[Any] = None,
        auto_triggered: bool = False,
    ) -> None:
        """開啟視覺化環境健檢／首次啟動精靈。"""
        if self._env_check_window is not None and self._env_check_window.winfo_exists():
            try:
                apply_i18n_to_widget_tree(self._env_check_window)
                self._env_check_window.lift()
                self._env_check_window.focus_force()
            except Exception:
                pass
            return
        self._env_check_window = EnvCheckDialog(
            self,
            preloaded_report=preloaded_report,
            auto_triggered=auto_triggered,
        )

    def _schedule_env_check_startup_prompt(self) -> None:
        """首次啟動非阻塞背景健檢：僅在未關閉提醒且任一必備核心元件缺失（❌）時自動彈出一次精靈。"""
        if self._env_check_startup_checked:
            return
        self._env_check_startup_checked = True
        app_name = Path(sys.argv[0] or "").name.lower()
        if (
            os.environ.get("VTPULSE_SKIP_ENV_CHECK_PROMPT") == "1"
            or os.environ.get("VTPULSE_TEST_MODE") == "1"
            or "test_gui_smoke" in app_name
            or "unittest" in sys.modules
            or "pytest" in sys.modules
        ):
            return
        if bool(self.env_check_dismissed):
            return
        whisper_dev = str(self.whisper_device_var.get() or "auto").strip()
        llm_prov = str(self.llm_provider_var.get() or LLM_PROVIDER_GEMINI).strip()
        llm_url = str(self.llm_base_url_var.get() or "").strip()
        has_wh = bool(str(self.sheet_webhook_url_var.get() or "").strip())

        def _bg() -> None:
            try:
                report = collect_env_health_report(
                    project_root=Path(__file__).resolve().parent,
                    whisper_device=whisper_dev,
                    llm_provider=llm_prov,
                    llm_base_url=llm_url,
                    sheet_has_webhook=has_wh,
                )
            except Exception:
                return
            if not report.has_required_missing:
                return

            def _ui() -> None:
                if (
                    self.winfo_exists()
                    and not bool(self.env_check_dismissed)
                    and not self._env_check_prompt_shown
                ):
                    self._env_check_prompt_shown = True
                    self.open_env_check_dialog(preloaded_report=report, auto_triggered=True)

            try:
                self.after(0, _ui)
            except (tk.TclError, RuntimeError):
                pass

        self._run_in_thread(_bg)

    def open_app_update_dialog(self, result: Any, parent: Optional[tk.Misc] = None) -> Any:
        """單一實例開啟新手友善更新引導視窗。"""
        existing = getattr(self, "_update_dialog_window", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.destroy()
            except Exception:
                pass
            self._update_dialog_window = None

        from ui_dialogs import AppUpdateDialog

        def _on_skip(ver: str) -> None:
            self.skipped_update_version = str(ver or "").strip()
            if os.environ.get("VTPULSE_TEST_MODE", "").strip() != "1":
                self._save_config()

        dlg = AppUpdateDialog(
            self,
            result,
            parent=parent,
            app_dir=Path(__file__).resolve().parent,
            on_skip=_on_skip,
        )
        self._update_dialog_window = dlg
        return dlg

    def _schedule_startup_update_check(self) -> None:
        """開機延遲後於背景靜默檢查 GitHub 新版本（尊重開關、僅本機模式、測試環境與 24 小時冷卻）。"""
        if getattr(self, "_startup_update_checked", False) or getattr(self, "_shutdown_started", False):
            return
        self._startup_update_checked = True
        app_name = Path(sys.argv[0] or "").name.lower()
        if (
            "test_gui_smoke" in app_name
            or "unittest" in sys.modules
            or "pytest" in sys.modules
        ):
            return

        from version import (
            APP_VERSION,
            STATUS_LOCAL_ONLY,
            check_github_update,
            should_auto_check_update,
            should_notify_update,
        )

        auto_enabled = bool(self.auto_check_updates_var.get()) if hasattr(self, "auto_check_updates_var") else True
        local_only_now = bool(self.local_only_privacy_var.get()) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        last_ts = float(getattr(self, "last_update_check_ts", 0.0) or 0.0)
        if not should_auto_check_update(
            auto_check_enabled=auto_enabled,
            local_only=local_only_now,
            last_check_ts=last_ts,
        ):
            return

        def _worker() -> None:
            res = check_github_update(current_version=APP_VERSION, local_only=local_only_now)

            ts_recorded = [False]

            def _done(retries_left: int = 8) -> None:
                if getattr(self, "_shutdown_started", False) or not self.winfo_exists():
                    return
                if not ts_recorded[0]:
                    ts_recorded[0] = True
                    if res.status != STATUS_LOCAL_ONLY:
                        self.last_update_check_ts = time.time()
                        if os.environ.get("VTPULSE_TEST_MODE", "").strip() != "1":
                            self._save_config()
                if not should_notify_update(res, getattr(self, "skipped_update_version", ""), is_manual=False):
                    return
                env_win = getattr(self, "_env_check_window", None)
                if env_win is not None:
                    try:
                        if env_win.winfo_exists():
                            if retries_left > 0:
                                self.after(3000, lambda: _done(retries_left - 1))
                            return
                    except Exception:
                        pass
                self.open_app_update_dialog(res)

            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_worker, name="vtp-startup-update-check", daemon=True).start()

    def check_for_updates_manual(
        self,
        parent: Optional[tk.Misc] = None,
        button: Optional[ttk.Button] = None,
    ) -> None:
        """手動檢查更新（繞過 24 小時冷卻與 skipped_update_version；僅本機模式立即攔截）。"""
        if getattr(self, "_manual_update_checking", False):
            return
        dlg_parent = parent if (parent is not None and parent.winfo_exists()) else self
        local_only_now = bool(self.local_only_privacy_var.get()) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        if local_only_now:
            messagebox.showinfo(
                t("env_check.update_title"),
                t("env_check.update_local_only_msg"),
                parent=dlg_parent,
            )
            return

        from version import (
            APP_VERSION,
            STATUS_LOCAL_ONLY,
            STATUS_UP_TO_DATE,
            check_github_update,
            should_notify_update,
        )

        self._manual_update_checking = True
        if button is not None:
            try:
                if button.winfo_exists():
                    button.configure(state="disabled")
            except tk.TclError:
                pass

        def _worker() -> None:
            res = check_github_update(current_version=APP_VERSION, local_only=local_only_now)

            def _done() -> None:
                self._manual_update_checking = False
                if button is not None:
                    try:
                        if button.winfo_exists():
                            button.configure(state="normal")
                    except tk.TclError:
                        pass
                if getattr(self, "_shutdown_started", False) or not self.winfo_exists():
                    return
                eff_parent = dlg_parent if (dlg_parent is not None and dlg_parent.winfo_exists()) else self
                if res.status == STATUS_LOCAL_ONLY:
                    messagebox.showinfo(
                        t("env_check.update_title"),
                        t("env_check.update_local_only_msg"),
                        parent=eff_parent,
                    )
                elif should_notify_update(res, getattr(self, "skipped_update_version", ""), is_manual=True):
                    self.open_app_update_dialog(res, parent=eff_parent)
                elif res.status == STATUS_UP_TO_DATE:
                    messagebox.showinfo(
                        t("env_check.update_title"),
                        t("env_check.update_up_to_date_msg", current=res.current_version),
                        parent=eff_parent,
                    )
                else:
                    messagebox.showwarning(
                        t("env_check.update_title"),
                        t("env_check.update_error_msg", error=res.error or "unknown"),
                        parent=eff_parent,
                    )

            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                pass

        threading.Thread(target=_worker, name="vtp-manual-update-check", daemon=True).start()

    def _show_cuda_runtime_welcome(self) -> None:
        """Show a centered, delayed Toplevel with a fixed three-choice footer."""
        win = tk.Toplevel(self)
        win.title(t("cuda_runtime.prompt_title"))
        win.transient(self)
        ttk.Label(
            win, text=t("cuda_runtime.prompt_message"), wraplength=470,
            justify="left",
        ).pack(fill="x", padx=18, pady=(18, 14))
        footer = ttk.Frame(win)
        footer.pack(side="bottom", fill="x", padx=14, pady=(4, 12))

        def _later() -> None:
            if win.winfo_exists():
                win.destroy()

        def _never() -> None:
            self.cuda_runtime_prompt_dismissed = True
            self._save_config()
            _later()

        def _install() -> None:
            _later()
            self._start_cuda_runtime_installation()

        ttk.Button(footer, text=t("cuda_runtime.prompt_never"), command=_never).pack(side="left")
        ttk.Button(footer, text=t("cuda_runtime.prompt_later"), command=_later).pack(side="right", padx=(6, 0))
        ttk.Button(
            footer, text=t("cuda_runtime.prompt_install"), command=_install, style="Primary.TButton",
        ).pack(side="right")
        win.protocol("WM_DELETE_WINDOW", _later)
        self._fit_dialog_to_content(win, min_w=500, max_w=650, min_h=160, max_h=260)
        try:
            win.grab_set()
        except tk.TclError:
            pass

    def _start_cuda_runtime_installation(self) -> None:
        """Run pip only in bin/cuda_runtime and marshal all progress to Tk with after()."""
        if self._cuda_install_in_progress:
            return
        local_only = bool(self.local_only_privacy_var.get()) or is_local_only_privacy_enabled()
        if local_only:
            messagebox.showwarning(t("cuda_runtime.prompt_title"), t("cuda_runtime.local_only_blocked"), parent=self)
            return
        if bool(self._step1_running or self._srt_running or self._step2_running):
            messagebox.showinfo(t("cuda_runtime.prompt_title"), t("cuda_runtime.wait_for_tasks"), parent=self)
            return
        self._cuda_install_in_progress = True
        self._update_cuda_runtime_widgets(self._cuda_runtime_status)
        win = tk.Toplevel(self)
        win.title(t("cuda_runtime.progress_title"))
        win.transient(self)
        close_btn = ttk.Button(win, text=t("common.close"), state="disabled", command=win.destroy)
        close_btn.pack(side="bottom", anchor="e", padx=14, pady=(0, 10))
        status_var = tk.StringVar(value=t("cuda_runtime.install_start"))
        ttk.Label(win, textvariable=status_var, wraplength=540, justify="left").pack(
            side="top", fill="x", padx=14, pady=(14, 6)
        )
        progress = ttk.Progressbar(win, maximum=100.0, mode="determinate")
        progress.pack(side="top", fill="x", padx=14, pady=5)
        output = scrolledtext.ScrolledText(win, height=9, width=76, state="disabled", font=("Consolas", 8))
        output.pack(side="top", fill="both", expand=True, padx=14, pady=6)
        win.protocol("WM_DELETE_WINDOW", lambda: None)
        self._fit_dialog_to_content(win, min_w=520, max_w=760, min_h=300, max_h=520)
        try:
            win.grab_set()
        except tk.TclError:
            pass

        def _append_line(line: str) -> None:
            if not win.winfo_exists():
                return
            output.configure(state="normal")
            output.insert("end", line + "\n")
            output.see("end")
            output.configure(state="disabled")

        def _progress(value: float, message: str) -> None:
            try:
                self.after(0, lambda: _apply_progress(value, message))
            except (tk.TclError, RuntimeError):
                pass

        def _log(line: str) -> None:
            try:
                self.after(0, lambda: _append_line(line))
            except (tk.TclError, RuntimeError):
                pass

        def _apply_progress(value: float, message: str) -> None:
            if not win.winfo_exists():
                return
            status_var.set(message)
            progress.configure(value=max(0.0, min(100.0, value)))

        def _worker() -> None:
            result: Optional[dict[str, Any]] = None
            error = ""
            try:
                result = install_cuda_runtime(
                    Path(__file__).resolve().parent,
                    local_only=local_only,
                    progress_cb=_progress,
                    log_cb=_log,
                )
            except Exception as exc:
                error = str(exc)
                _progress(0.0, t("cuda_runtime.install_failed"))

            def _done() -> None:
                self._cuda_install_in_progress = False
                self._cuda_runtime_status = result if result else self._cuda_runtime_status
                self._update_cuda_runtime_widgets(self._cuda_runtime_status)
                if win.winfo_exists():
                    close_btn.configure(state="normal")
                    if error:
                        status_var.set(t("cuda_runtime.install_failed"))
                        _append_line(error)
                    else:
                        status_var.set(t("cuda_runtime.install_complete"))
                        progress.configure(value=100.0)
                if error:
                    self.log(tr_log("[Whisper GPU] " + error))
                    messagebox.showerror(t("cuda_runtime.prompt_title"), t("cuda_runtime.install_failed") + "\n\n" + error, parent=win if win.winfo_exists() else self)
                else:
                    self.log(tr_log("[Whisper GPU] " + t("cuda_runtime.install_complete")))
                self._srt_detect_hw_async()
            try:
                self.after(0, _done)
            except (tk.TclError, RuntimeError):
                pass

        self._run_in_thread(_worker)

    def _show_srt_vad_tooltip(self, widget: tk.Misc) -> None:
        self._hide_srt_vad_tooltip()
        try:
            tip = tk.Toplevel(self)
            tip._vtp_prepared = True
            tip.wm_overrideredirect(True)
            tip.attributes("-topmost", True)
            x = widget.winfo_rootx()
            y = widget.winfo_rooty() + widget.winfo_height() + 4
            tip.wm_geometry(f"+{max(8, x)}+{y}")
            lbl = tk.Label(
                tip,
                text=t("tab3.disable_vad_tip"),
                bg="#1f2937",
                fg="#f9fafb",
                font=("Microsoft JhengHei UI", 8),
                padx=8,
                pady=4,
                relief="solid",
                bd=1,
                wraplength=360,
                justify="left",
            )
            lbl.pack()
            tip.deiconify()
            self._srt_vad_tip = tip
        except Exception:
            pass

    def _hide_srt_vad_tooltip(self) -> None:
        tip = getattr(self, "_srt_vad_tip", None)
        self._srt_vad_tip = None
        if tip is not None:
            try:
                if tip.winfo_exists():
                    tip.destroy()
            except Exception:
                pass

    def _srt_toggle_out_dir_state(self, *, save: bool = False) -> None:
        st = "disabled" if bool(self.srt_same_dir_var.get()) else "normal"
        if hasattr(self, "srt_out_dir_entry"):
            self.srt_out_dir_entry.configure(state=st)
        if hasattr(self, "srt_out_dir_btn"):
            self.srt_out_dir_btn.configure(state=st)
        if save:
            self._schedule_save_config()

    def _srt_diarize_speaker_options(self) -> List[tuple[str, str]]:
        return [
            ("2", t("tab3.diarize_speakers_n", n=2)),
            ("3", t("tab3.diarize_speakers_n", n=3)),
            ("4", t("tab3.diarize_speakers_n", n=4)),
            ("5", t("tab3.diarize_speakers_n", n=5)),
            ("6", t("tab3.diarize_speakers_n", n=6)),
        ]

    def _srt_diarize_output_options(self) -> List[tuple[str, str]]:
        return [
            ("merged", t("tab3.diarize_out_merged")),
            ("split", t("tab3.diarize_out_split")),
            ("both", t("tab3.diarize_out_both")),
        ]

    def _refresh_srt_diarize_choices(self) -> None:
        spk_opts = self._srt_diarize_speaker_options()
        spk_labels = [lbl for _k, lbl in spk_opts]
        spk_map = dict(spk_opts)
        if self.srt_diarize_speakers_key not in spk_map:
            self.srt_diarize_speakers_key = "2"
        if hasattr(self, "srt_diarize_speakers_cb"):
            self.srt_diarize_speakers_cb.configure(values=spk_labels)
        self.srt_diarize_speakers_var.set(spk_map[self.srt_diarize_speakers_key])

        out_opts = self._srt_diarize_output_options()
        out_labels = [lbl for _k, lbl in out_opts]
        out_map = dict(out_opts)
        if self.srt_diarize_output_mode_key not in out_map:
            self.srt_diarize_output_mode_key = "merged"
        if hasattr(self, "srt_diarize_output_cb"):
            self.srt_diarize_output_cb.configure(values=out_labels)
        self.srt_diarize_output_mode_var.set(out_map[self.srt_diarize_output_mode_key])

    def _sync_srt_diarize_ui_state(self) -> None:
        enabled = bool(self.srt_diarize_enabled_var.get()) if hasattr(self, "srt_diarize_enabled_var") else False
        st = "readonly" if enabled else "disabled"
        if hasattr(self, "srt_diarize_speakers_cb"):
            self.srt_diarize_speakers_cb.configure(state=st)
        if hasattr(self, "srt_diarize_output_cb"):
            self.srt_diarize_output_cb.configure(state=st)

    def _on_srt_diarize_speakers_selected(self, _event: object = None) -> None:
        cur_lbl = self.srt_diarize_speakers_var.get()
        for k, lbl in self._srt_diarize_speaker_options():
            if lbl == cur_lbl:
                self.srt_diarize_speakers_key = k
                break
        self._schedule_save_config()

    def _on_srt_diarize_output_selected(self, _event: object = None) -> None:
        cur_lbl = self.srt_diarize_output_mode_var.get()
        for k, lbl in self._srt_diarize_output_options():
            if lbl == cur_lbl:
                self.srt_diarize_output_mode_key = k
                break
        self._schedule_save_config()

    def _on_srt_diarize_toggle(self) -> None:
        self._sync_srt_diarize_ui_state()
        self._schedule_save_config()
        if not bool(self.srt_diarize_enabled_var.get()):
            return
        if os.environ.get("VTPULSE_TEST_MODE", "").strip() == "1":
            return
        try:
            import speaker_diarization

            if speaker_diarization.is_diarization_installed():
                return
        except Exception:
            return
        self._open_diarize_install_dialog()

    def open_voiceprint_library_dialog(self, *, store_path: Optional[Path] = None) -> Any:
        win = getattr(self, "_voiceprint_window", None)
        if win is not None and store_path is None:
            try:
                if win.winfo_exists():
                    win.deiconify()
                    win.lift()
                    win.focus_force()
                    return win
            except Exception:
                pass
        from ui_voiceprints import VoiceprintLibraryDialog

        dlg = VoiceprintLibraryDialog(self, store_path=store_path)
        self._voiceprint_window = dlg
        return dlg

    def _open_diarize_install_dialog(self) -> None:
        local_only_now = bool(
            getattr(self, "local_only_privacy_var", None) and self.local_only_privacy_var.get()
        ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")
        if local_only_now:
            messagebox.showwarning(
                t("env_check.diar_install_fail_title"),
                t("env_check.diar_install_local_only"),
                parent=self,
            )
            return

        dlg = tk.Toplevel(self)
        dlg.title(t("diar.install_prompt_title"))
        dlg.transient(self)
        dlg.grab_set()
        dlg.resizable(False, False)

        box = ttk.Frame(dlg, padding=14)
        box.pack(fill="both", expand=True)
        btn_bar = ttk.Frame(box)
        btn_bar.pack(side="bottom", fill="x", pady=(10, 0))

        ttk.Label(
            box,
            text=t("diar.install_prompt_msg"),
            wraplength=440,
            justify="left",
        ).pack(anchor="w", fill="x", pady=(0, 8))

        status_var = tk.StringVar(value="")
        status_lbl = ttk.Label(box, textvariable=status_var, wraplength=440, justify="left")
        status_lbl.pack(anchor="w", fill="x", pady=(0, 4))

        prog_var = tk.DoubleVar(value=0.0)
        prog_bar = ttk.Progressbar(box, variable=prog_var, maximum=100.0, mode="determinate")
        prog_bar.pack(fill="x", pady=(0, 4))

        cancel_evt = threading.Event()
        installing_flag = [False]

        def _on_close(_event: object = None) -> None:
            cancel_evt.set()
            if dlg.winfo_exists():
                dlg.destroy()

        def _start_install() -> None:
            if installing_flag[0]:
                return
            installing_flag[0] = True
            install_btn.configure(state="disabled")
            status_var.set(t("env_check.diar_installing"))

            def _pcb(pct: float, msg: str) -> None:
                def _ui() -> None:
                    if not dlg.winfo_exists():
                        return
                    if msg:
                        status_var.set(msg)
                    if pct < 0.0:
                        prog_bar.configure(mode="indeterminate")
                        prog_bar.start(12)
                    else:
                        prog_bar.stop()
                        prog_bar.configure(mode="determinate")
                        prog_var.set(max(0.0, min(100.0, float(pct))))

                try:
                    self.after(0, _ui)
                except (tk.TclError, RuntimeError):
                    pass

            def _log(line: str) -> None:
                try:
                    self.after(0, lambda s=line: self._srt_log(s))
                except (tk.TclError, RuntimeError):
                    pass

            def _worker() -> None:
                try:
                    import speaker_diarization

                    speaker_diarization.install_diarization_backend(
                        log_cb=_log,
                        progress_cb=_pcb,
                        cancel_event=cancel_evt,
                        local_only=local_only_now,
                    )
                    ok, msg = True, t("env_check.diar_install_success")
                except Exception as exc:
                    ok, msg = False, t("env_check.diar_install_failed", error=str(exc)[:180])

                def _done() -> None:
                    installing_flag[0] = False
                    if not dlg.winfo_exists():
                        return
                    prog_bar.stop()
                    prog_bar.configure(mode="determinate")
                    if ok:
                        prog_var.set(100.0)
                        status_var.set(f"✓ {msg}")
                        self._srt_log(t("diar.log_tag_msg", msg=msg))
                        self.after(600, lambda: dlg.destroy() if dlg.winfo_exists() else None)
                    else:
                        install_btn.configure(state="normal")
                        status_var.set(msg)

                try:
                    self.after(0, _done)
                except (tk.TclError, RuntimeError):
                    installing_flag[0] = False

            threading.Thread(target=_worker, daemon=True, name="vtp-tab3-diar-install").start()

        install_btn = ttk.Button(
            btn_bar,
            text=t("diar.install_btn"),
            style="Primary.TButton",
            command=_start_install,
        )
        install_btn.pack(side="left")
        ttk.Button(btn_bar, text=t("dialog.btn_cancel"), command=_on_close).pack(side="right")
        dlg.protocol("WM_DELETE_WINDOW", _on_close)
        dlg.bind("<Escape>", _on_close)
        self._fit_dialog_to_content(dlg, min_w=440, max_w=540, min_h=200, max_h=320)

    def _srt_pick_ggml_model(self) -> None:
        p = filedialog.askopenfilename(
            title="選擇 GGML Whisper 模型檔（例如 ggml-large-v2.bin）",
            filetypes=[("GGML 模型 (*.bin)", "*.bin"), ("所有檔案", "*.*")],
        )
        if p:
            self.srt_ggml_model_var.set(p)
            self._save_config()
            self._srt_detect_hw_async()

    def _refresh_all_asr_engine_combos(self) -> None:
        """重新同步自訂／跨世代語音模型並刷新全專案所有轉錄引擎下拉選單"""
        sync_custom_asr_engines()
        vals = [tr_text(k) for k in ENGINE_LABEL_TO_KEY.keys()]
        if hasattr(self, "srt_engine_cb") and self.srt_engine_cb.winfo_exists():
            self.srt_engine_cb.configure(values=vals)
        for v in (self.srt_engine_lbl_var, self.tab1_asr_engine_lbl_var, self.tab1_temp_asr_engine_lbl_var):
            if not _is_known_asr_engine_label(v.get()):
                v.set(tr_text(ENGINE_KEY_TO_LABEL[ENGINE_AUTO]))
        self._sync_srt_engine_ui_states()

    def open_custom_asr_manager_dialog(
        self,
        parent: Optional[tk.Misc] = None,
        on_extra_refresh: Optional[Callable[[], None]] = None,
    ) -> None:
        """開啟跨世代／自訂語音模型管理與下載安裝視窗"""
        from custom_asr_dialog import CustomAsrManagerDialog

        def _on_changed() -> None:
            self._refresh_all_asr_engine_combos()
            if on_extra_refresh is not None:
                try:
                    on_extra_refresh()
                except Exception:
                    pass

        CustomAsrManagerDialog(parent or self, on_changed=_on_changed)

    def _is_cohere_variant_ready(self, engine_key: str) -> bool:
        """檢查指定的 Cohere 版本（2B 或 450M Nano）隔離執行環境與對應模型權重是否皆已就緒"""
        caps = detect_cohere_capabilities()
        if not caps["available"]:
            return False
        if not caps.get("timestamp_runtime", True):
            return False
        mdl_key = "model_nano" if engine_key == "cohere_transcribe_nano" else "model_2b"
        return bool(caps.get(mdl_key))

    def _sync_srt_engine_ui_states(self) -> None:
        """依所選轉錄引擎與原語言，自動反灰鎖定無關欄位並提示不支援語系（如 Cohere + 粵語）"""
        eng_key = _resolve_asr_engine_key(self.srt_engine_lbl_var.get())
        lang_code = _resolve_asr_lang_code(self.srt_lang_lbl_var.get())
        is_cohere = eng_key in COHERE_ENGINES
        is_ggml = eng_key == "whisper_cpp"
        use_whisper_model = eng_key in (ENGINE_AUTO, "faster_whisper", "openai_whisper")
        use_ggml_row = eng_key in (ENGINE_AUTO, "whisper_cpp")

        if hasattr(self, "srt_model_cb"):
            self.srt_model_cb.configure(state="readonly" if use_whisper_model else "disabled")
        if hasattr(self, "srt_ggml_widgets"):
            st = "normal" if use_ggml_row else "disabled"
            for w in self.srt_ggml_widgets:
                w.configure(state=st)

        if hasattr(self, "srt_engine_hint_var") and hasattr(self, "srt_engine_hint_lbl"):
            cur_mdl = self.srt_model_var.get().strip() if hasattr(self, "srt_model_var") else "large-v3-turbo"
            if is_cohere and lang_code == "yue":
                self.srt_engine_hint_var.set(
                    tr_log("⚠️ Cohere Transcribe 2 不支援「粵語 (yue)」辨識：執行時將自動退回 Whisper（輸出翻譯勾選「粵語」不受影響）。")
                )
                self.srt_engine_hint_lbl.configure(foreground="#b45309")
            elif eng_key == "cohere_transcribe_2b":
                ready_s = "✅ 已就緒" if self._is_cohere_variant_ready(eng_key) else "尚未安裝"
                self.srt_engine_hint_var.set(
                    tr_log(f"🏆 極致字準（{ready_s}）：英文與快語速口語辨識最強、標點最自然；速度較慢，適合追求極少錯字的精華。")
                )
                self.srt_engine_hint_lbl.configure(foreground="#1a5fb4")
            elif eng_key == "cohere_transcribe_nano":
                ready_s = "✅ 已就緒" if self._is_cohere_variant_ready(eng_key) else "尚未安裝"
                self.srt_engine_hint_var.set(
                    tr_log(f"🪶 輕量版 Cohere（{ready_s}）：較省顯存；若顯卡 >= 8GB 建議直接選 2B（速度相近但字準更高）。")
                )
                self.srt_engine_hint_lbl.configure(foreground="#1a5fb4")
            elif is_ggml:
                self.srt_engine_hint_var.set(
                    tr_log("🎮 全顯卡 GPU 模式：適合 AMD 顯卡／Intel 內顯，請於下方選取或一鍵下載 .bin 模型（上方 Whisper 模型已鎖定）。")
                )
                self.srt_engine_hint_lbl.configure(foreground="#1a5fb4")
            elif str(eng_key).startswith("custom:"):
                try:
                    from custom_asr import BACKEND_KEY_TO_LABEL, get_custom_asr_model, get_custom_model_install_status

                    cm = get_custom_asr_model(eng_key)
                    if cm is not None:
                        ok_s, st_txt = get_custom_model_install_status(cm)
                        bk_s = BACKEND_KEY_TO_LABEL.get(cm.backend, cm.backend).split("（", 1)[0]
                        icon = "✅" if ok_s else "⚠️"
                        self.srt_engine_hint_var.set(
                            tr_log(f"🧩 自訂模型「{cm.name}」：{bk_s}｜狀態：{icon} {st_txt}（上方 Whisper 模型已鎖定）")
                        )
                        self.srt_engine_hint_lbl.configure(foreground="#1a5fb4" if ok_s else "#b45309")
                    else:
                        self.srt_engine_hint_var.set(tr_log("⚠️ 找不到此自訂模型設定，請點「🧩 自訂模型」重新確認。"))
                        self.srt_engine_hint_lbl.configure(foreground="#b45309")
                except Exception:
                    self.srt_engine_hint_var.set(tr_log("🧩 自訂語音模型（上方 Whisper 模型已鎖定）。"))
                    self.srt_engine_hint_lbl.configure(foreground="#1a5fb4")
            elif cur_mdl == "large-v3-turbo":
                self.srt_engine_hint_var.set(
                    tr_log("⚡ 日常首選（large-v3-turbo）：約 18x 極速且中／日／英／粵準度均衡、時間軸精準，大多數直播直接用這個。")
                )
                self.srt_engine_hint_lbl.configure(foreground="#15803d")
            elif cur_mdl == "large-v2":
                self.srt_engine_hint_var.set(
                    tr_log("🎯 字幕精修（large-v2）：抗幻覺最穩、能保留笑聲與細碎語氣詞，適合正式上字幕精修。")
                )
                self.srt_engine_hint_lbl.configure(foreground="#1a5fb4")
            elif cur_mdl in ("small", "base"):
                self.srt_engine_hint_var.set(
                    tr_log(f"🪶 輕量快速（{cur_mdl}）：記憶體需求低、適合老電腦／純 CPU 粗抓，但中英文同音字較容易聽錯。")
                )
                self.srt_engine_hint_lbl.configure(foreground="#555")
            else:
                self.srt_engine_hint_var.set(
                    tr_log(f"ℹ️ 目前使用 {cur_mdl}（點引擎旁「❓ 怎麼選」可快速對照各種直播推薦搭配）。")
                )
                self.srt_engine_hint_lbl.configure(foreground="#555")

    def _open_asr_model_guide_dialog(self) -> None:
        """精簡版「引擎與模型挑選指南」小彈窗（含一鍵套用，不佔主畫面版面）"""
        dlg = tk.Toplevel(self)
        dlg.title(tr_text("❓ 語音轉錄引擎與模型怎麼選？"))
        dlg.transient(self)
        dlg.grab_set()

        footer = ttk.Frame(dlg)
        footer.pack(side="bottom", fill="x", padx=14, pady=(4, 10))
        ttk.Button(footer, text="關閉", command=dlg.destroy).pack(side="right")

        ttk.Label(
            dlg,
            text="依你的直播類型一秒挑選（點右側即可直接套用）：",
            font=("Microsoft JhengHei UI", 10, "bold"),
        ).pack(side="top", anchor="w", padx=14, pady=(12, 8))

        scroll_outer, box, guide_canvas, _guide_sb = create_scrollable_frame(dlg)
        scroll_outer.pack(side="top", fill="both", expand=True, padx=14, pady=(0, 4))

        guides = [
            (
                "⚡ 日常剪片／中日文／粵語",
                "自動適配 ＋ large-v3-turbo",
                "最快最穩（約 18x 即時），時間軸精準，90% 情況直接用這組。",
                ENGINE_AUTO,
                "large-v3-turbo",
            ),
            (
                "🎯 正式上字幕／保留笑聲語氣",
                "自動適配 ＋ large-v2",
                "斷句最細膩、抗幻覺最穩，連笑聲與口語語氣詞都會保留。",
                ENGINE_AUTO,
                "large-v2",
            ),
            (
                "🏆 英文直播／超快語速口糊",
                "Cohere Transcribe 2 (2B)",
                "英文與快語速字準最高、標點最自然（速度較慢；不支援粵語辨識）。",
                "cohere_transcribe_2b",
                None,
            ),
            (
                "🪶 顯存偏小想試 Cohere",
                "Cohere Transcribe 2 Nano",
                "450M 輕量版較省顯存；若顯卡 >= 8GB 直接選 2B 速度差不多但更準。",
                "cohere_transcribe_nano",
                None,
            ),
            (
                "🎮 AMD 顯卡／Intel 內顯",
                "本機 GGML（全顯卡 .bin）",
                "透過 DirectCompute 全顯卡加速，點下方「下載模型...」即可一鍵裝好。",
                "whisper_cpp",
                None,
            ),
            (
                "💻 老電腦／純 CPU 粗抓",
                "自動適配 ＋ small",
                "極省記憶體，適合純 CPU 電腦快速出初稿（字準略低於 large）。",
                ENGINE_AUTO,
                "small",
            ),
        ]

        def _apply(eng_k: str, mdl_s: Optional[str]) -> None:
            self.srt_engine_lbl_var.set(ENGINE_KEY_TO_LABEL.get(eng_k, ENGINE_KEY_TO_LABEL[ENGINE_AUTO]))
            if mdl_s:
                self.srt_model_var.set(mdl_s)
            dlg.destroy()
            self._on_srt_engine_selected()

        for scene, combo, reason, eng_k, mdl_s in guides:
            row = ttk.Frame(box)
            row.pack(fill="x", pady=4)
            ttk.Label(row, text=scene, width=24, font=("Microsoft JhengHei UI", 9, "bold")).pack(side="left")
            ttk.Label(row, text=combo, width=24, foreground="#1a5fb4").pack(side="left", padx=(4, 6))
            ttk.Label(row, text=reason, foreground="#333", wraplength=280, justify="left").pack(side="left", fill="x", expand=True, padx=(0, 8))
            ttk.Button(row, text="套用", width=6, command=lambda ek=eng_k, ms=mdl_s: _apply(ek, ms)).pack(side="right")

        dlg.update_idletasks()
        guide_canvas.configure(width=730, height=min(420, max(240, box.winfo_reqheight() + 8)))
        self._fit_dialog_to_content(dlg, min_w=760, max_w=900, min_h=330, max_h=560)

    def _on_srt_engine_selected(self, _event: object = None) -> None:
        eng_key = _resolve_asr_engine_key(self.srt_engine_lbl_var.get())
        self._sync_srt_engine_ui_states()
        if eng_key in COHERE_ENGINES and not self._is_cohere_variant_ready(eng_key):
            self._open_cohere_install_dialog(
                eng_key,
                parent=self,
                on_fallback_whisper=lambda: (
                    self.srt_engine_lbl_var.set(tr_text(ENGINE_KEY_TO_LABEL[ENGINE_AUTO])),
                    self._sync_srt_engine_ui_states(),
                ),
            )
        self._sync_srt_engine_ui_states()
        self._save_config()

    def _open_cohere_install_dialog(
        self,
        engine_key: str,
        parent: Optional[tk.Misc] = None,
        on_fallback_whisper: Optional[Callable[[], None]] = None,
    ) -> None:
        """選用 Cohere Transcribe 2 但尚未安裝時，提供真正一鍵自動建立隔離環境並下載模型的安裝視窗"""
        variant = "nano" if engine_key == "cohere_transcribe_nano" else "2b"
        lbl_name = ENGINE_KEY_TO_LABEL.get(engine_key, "Cohere Transcribe 2")
        dlg = tk.Toplevel(parent or self)
        dlg.title(tr_text(f"一鍵自動安裝：{lbl_name}"))
        dlg.transient(parent or self)
        dlg.grab_set()

        cancel_evt = threading.Event()
        installing = [False]

        btn_row = ttk.Frame(dlg)
        btn_row.pack(side="bottom", fill="x", padx=16, pady=(6, 12))

        ttk.Label(
            dlg,
            text=t("cohere.install_repair_title"),
            font=("Microsoft JhengHei UI", 11, "bold"),
        ).pack(side="top", anchor="w", padx=16, pady=(14, 6))

        ttk.Label(
            dlg,
            text=(
                "按下「⬇ 一鍵自動安裝」後，程式會在 bin/cohere_transcribe/ 自動建立獨立 Python 3.11 隔離環境、"
                "安裝推論套件並下載模型權重，完全不會動到主程式原本的 Python 3.9 環境與 Whisper。\n"
                "若現在不想安裝，點「先改用 Whisper」即可照常使用。"
            ),
            justify="left",
            wraplength=620,
            foreground="#333",
        ).pack(anchor="w", padx=16, pady=(0, 8))

        status_var = tk.StringVar()
        ttk.Label(dlg, textvariable=status_var, foreground="#1a5fb4", justify="left", wraplength=620).pack(
            anchor="w", padx=16, pady=(0, 6)
        )

        def _refresh_status() -> bool:
            caps = detect_cohere_capabilities()
            cli_ok = bool(caps["cli"])
            mdl_key = "model_nano" if variant == "nano" else "model_2b"
            mdl_ok = bool(caps[mdl_key])
            status_var.set(
                tr_log(f"• 獨立隔離環境（bin/cohere_transcribe/）：{'✅ 已就緒 (' + Path(caps['cli']).name + ')' if cli_ok else '❌ 尚未安裝'}\n"
                f"• 模型權重（{variant.upper()}）：{'✅ 已就緒 (' + Path(caps[mdl_key]).name + ')' if mdl_ok else '❌ 尚未下載'}\n"
                f"{t('cohere.timestamp_runtime_ready') if caps.get('timestamp_runtime', True) else t('cohere.timestamp_runtime_missing')}")
            )
            return cli_ok and mdl_ok

        _refresh_status()

        prog_var = tk.DoubleVar(value=0.0)
        prog_txt_var = tk.StringVar(value="待命中（按下「一鍵自動安裝」開始全自動下載與建置）")
        prog_box = ttk.Frame(dlg)
        prog_box.pack(fill="x", padx=16, pady=(2, 6))
        ttk.Progressbar(prog_box, variable=prog_var, maximum=100.0, mode="determinate").pack(fill="x", pady=(0, 3))
        ttk.Label(prog_box, textvariable=prog_txt_var, foreground="#1a5fb4").pack(anchor="w")

        log_box = scrolledtext.ScrolledText(
            dlg, height=7, font=("Consolas", 8), bg="#111827", fg="#e5e7eb", state="disabled", wrap="word"
        )
        log_box.pack(fill="both", expand=True, padx=16, pady=(0, 8))

        def _append_log(msg: str) -> None:
            if not dlg.winfo_exists():
                return
            log_box.configure(state="normal")
            log_box.insert("end", msg + "\n")
            log_box.see("end")
            log_box.configure(state="disabled")

        def _start_auto_install() -> None:
            if installing[0]:
                return
            cancel_evt.clear()
            installing[0] = True
            install_btn.configure(state="disabled")
            fallback_btn.configure(state="disabled")
            cancel_btn.configure(state="normal")
            prog_var.set(1.0)
            prog_txt_var.set("開始自動建置獨立隔離環境...")
            _append_log(tr_log(f"=== 開始一鍵自動安裝 {lbl_name}（完全不更動主 .venv）==="))

            def _worker() -> None:
                try:
                    install_cohere_isolated_backend(
                        variant=variant,
                        cancel_event=cancel_evt,
                        log_cb=lambda m: dlg.after(0, lambda t=m: _append_log(t)),
                        progress_cb=lambda p, m: dlg.after(0, lambda pv=p, mv=m: (prog_var.set(pv), prog_txt_var.set(mv))),
                    )

                    def _done_ok() -> None:
                        installing[0] = False
                        if not dlg.winfo_exists():
                            return
                        cancel_btn.configure(state="disabled")
                        fallback_btn.configure(state="normal")
                        _refresh_status()
                        self._sync_srt_engine_ui_states()
                        self.log(tr_log(f"[Cohere 安裝] ✅ {lbl_name} 獨立隔離後端已安裝完成並啟用！"))
                        if hasattr(self, "srt_status_var"):
                            self.srt_status_var.set(tr_log(f"✓ {lbl_name} 已安裝完成並自動啟用"))
                        dlg.destroy()

                    dlg.after(0, _done_ok)
                except Exception as exc:
                    err_s = str(exc)

                    def _done_err() -> None:
                        installing[0] = False
                        if not dlg.winfo_exists():
                            return
                        install_btn.configure(state="normal")
                        fallback_btn.configure(state="normal")
                        cancel_btn.configure(state="disabled")
                        prog_txt_var.set(f"❌ 安裝中止或失敗：{err_s[:90]}")
                        _append_log(tr_log(f"[失敗] {err_s}"))

                    dlg.after(0, _done_err)

            threading.Thread(target=_worker, daemon=True).start()

        def _use_whisper() -> None:
            if installing[0]:
                return
            if on_fallback_whisper:
                on_fallback_whisper()
            self._save_config()
            dlg.destroy()

        def _on_close() -> None:
            if installing[0]:
                cancel_evt.set()
            dlg.destroy()

        dlg.protocol("WM_DELETE_WINDOW", _on_close)

        install_btn = ttk.Button(btn_row, text="⬇ 一鍵自動安裝（隔離環境＋下載模型）", command=_start_auto_install)
        install_btn.pack(side="left", padx=(0, 6))
        cancel_btn = ttk.Button(
            btn_row,
            text="⏹ 取消安裝",
            state="disabled",
            style="Danger.TButton",
            command=lambda: (cancel_evt.set(), prog_txt_var.set("正在取消安裝...")),
        )
        cancel_btn.pack(side="left", padx=(0, 6))
        ttk.Button(
            btn_row,
            text="📂 開啟資料夾",
            command=lambda: self._action_open_in_folder(prepare_cohere_install_dir(variant)[0]),
        ).pack(side="left", padx=(0, 6))
        fallback_btn = ttk.Button(btn_row, text="先改用 Whisper（自動降級）", command=_use_whisper)
        fallback_btn.pack(side="right")
        self._fit_dialog_to_content(dlg, min_w=680, min_h=420)

    def _srt_open_model_download_dialog(self) -> None:
        """內建一鍵自動下載官方 GGML (.bin) 全顯卡語音模型並自動啟用（附即時進度條與中途取消）"""
        dlg = tk.Toplevel(self)
        dlg.title(tr_text("一鍵下載 GGML (.bin) 全顯卡語音模型"))
        dlg.transient(self)

        cancel_evt = threading.Event()
        dl_running = [False]
        action_btns: List[ttk.Button] = []
        models_dir = Path(__file__).resolve().parent / "models"

        bot_row = ttk.Frame(dlg)
        bot_row.pack(side="bottom", fill="x", padx=14, pady=(6, 12))

        ttk.Label(
            dlg,
            text="一鍵下載官方 GGML 模型（AMD 顯卡／Intel 內顯下載完自動啟用 DirectCompute GPU 加速）：",
            font=("Microsoft JhengHei UI", 10, "bold"),
        ).pack(side="top", anchor="w", padx=14, pady=(12, 4))

        url_row = ttk.Frame(dlg)
        url_row.pack(fill="x", padx=14, pady=(0, 8))
        url_ent = ttk.Entry(url_row)
        url_ent.insert(0, GGML_MODELS_DOWNLOAD_URL)
        url_ent.configure(state="readonly")
        url_ent.pack(side="left", fill="x", expand=True, padx=(0, 6))
        ttk.Button(
            url_row,
            text="開啟網頁",
            command=lambda: webbrowser.open(GGML_MODELS_DOWNLOAD_URL),
        ).pack(side="left", padx=(0, 4))

        def _copy_url() -> None:
            dlg.clipboard_clear()
            dlg.clipboard_append(GGML_MODELS_DOWNLOAD_URL)
            prog_lbl_var.set(tr_log("✓ 已將官方模型下載網址複製到剪貼簿"))

        ttk.Button(url_row, text="複製網址", command=_copy_url).pack(side="left")

        prog_var = tk.DoubleVar(value=0.0)
        prog_lbl_var = tk.StringVar(value="點選下方任一模型即可自動下載至 models/ 並立即啟用。")

        rec_frame = ttk.LabelFrame(dlg, text="推薦全顯卡模型（免開瀏覽器，自動下載並自動套用）")
        rec_frame.pack(fill="both", expand=True, padx=14, pady=(0, 8))

        def _apply_existing_model(target_file: Path) -> None:
            self.srt_ggml_model_var.set(str(target_file))
            self._save_config()
            self._srt_detect_hw_async()
            self.log(tr_log(f"[GGML 模型] 已自動套用本機全顯卡模型：{target_file.name}"))
            prog_lbl_var.set(tr_log(f"✓ 已自動套用 {target_file.name}，現在即可使用全顯卡 GPU 加速轉錄！"))
            if hasattr(self, "srt_status_var"):
                self.srt_status_var.set(tr_log(f"✓ 已套用本機全顯卡模型：{target_file.name}"))

        def _start_download(fname: str) -> None:
            if dl_running[0]:
                return
            existing = models_dir / fname
            if existing.is_file() and existing.stat().st_size > 10 * 1024 * 1024:
                _apply_existing_model(existing)
                return
            cancel_evt.clear()
            dl_running[0] = True
            for b in action_btns:
                b.configure(state="disabled")
            cancel_btn.configure(state="normal")
            prog_var.set(0.0)
            prog_lbl_var.set(f"正在連線下載 {fname}...")

            def _on_prog(done_b: int, total_b: int) -> None:
                if not dlg.winfo_exists():
                    return
                if total_b > 0:
                    pct = min(100.0, (done_b / float(total_b)) * 100.0)
                    txt = f"下載 {fname}：{done_b / (1024 * 1024):.1f} MB / {total_b / (1024 * 1024):.1f} MB ({pct:.1f}%)"
                else:
                    pct = 0.0
                    txt = f"下載 {fname}：{done_b / (1024 * 1024):.1f} MB..."
                dlg.after(0, lambda p=pct, t=txt: (prog_var.set(p), prog_lbl_var.set(t)))

            def _worker() -> None:
                try:
                    saved = download_ggml_model(
                        fname,
                        dest_dir=models_dir,
                        cancel_event=cancel_evt,
                        progress_cb=_on_prog,
                    )

                    def _ok() -> None:
                        dl_running[0] = False
                        if not dlg.winfo_exists():
                            return
                        for b in action_btns:
                            b.configure(state="normal")
                        cancel_btn.configure(state="disabled")
                        prog_var.set(100.0)
                        prog_lbl_var.set(f"✅ {fname} 下載完成並已自動啟用！")
                        _apply_existing_model(saved)

                    dlg.after(0, _ok)
                except Exception as exc:
                    err_s = str(exc)

                    def _fail() -> None:
                        dl_running[0] = False
                        if not dlg.winfo_exists():
                            return
                        for b in action_btns:
                            b.configure(state="normal")
                        cancel_btn.configure(state="disabled")
                        prog_lbl_var.set(f"❌ 下載中止或失敗：{err_s}")

                    dlg.after(0, _fail)

            threading.Thread(target=_worker, daemon=True).start()

        for fname, fsize, fdesc in GGML_RECOMMENDED_MODELS:
            row_f = ttk.Frame(rec_frame)
            row_f.pack(fill="x", padx=10, pady=5)
            ttk.Label(row_f, text=fname, font=("Consolas", 10, "bold"), foreground="#1a5fb4", width=20).pack(side="left")
            ttk.Label(row_f, text=fsize, width=9, foreground="#555").pack(side="left")
            ttk.Label(row_f, text=fdesc, foreground="#222").pack(side="left", fill="x", expand=True, padx=(0, 8))
            exists_now = (models_dir / fname).is_file() and (models_dir / fname).stat().st_size > 10 * 1024 * 1024
            b_txt = "✓ 已安裝（立即啟用）" if exists_now else "⬇ 一鍵下載並啟用"
            btn = ttk.Button(row_f, text=b_txt, width=18, command=lambda fn=fname: _start_download(fn))
            btn.pack(side="right")
            action_btns.append(btn)

        prog_box = ttk.Frame(dlg)
        prog_box.pack(fill="x", padx=14, pady=(0, 6))
        ttk.Progressbar(prog_box, variable=prog_var, maximum=100.0, mode="determinate").pack(fill="x", pady=(0, 3))
        ttk.Label(prog_box, textvariable=prog_lbl_var, foreground="#1a5fb4").pack(anchor="w")

        ttk.Label(
            dlg,
            text="提示：若您的電腦為 NVIDIA 顯卡，使用預設「自動適配（依硬體挑最快 Whisper）」會自動下載 faster-whisper 模型（支援 large-v3-turbo），無需手動下載 .bin！",
            foreground="#555",
            wraplength=660,
            justify="left",
        ).pack(anchor="w", padx=14, pady=(0, 8))

        cancel_btn = ttk.Button(
            bot_row,
            text="⏹ 取消下載",
            state="disabled",
            style="Danger.TButton",
            command=lambda: (cancel_evt.set(), prog_lbl_var.set("正在取消下載...")),
        )
        cancel_btn.pack(side="left")

        def _on_close() -> None:
            if dl_running[0]:
                cancel_evt.set()
            dlg.destroy()

        dlg.protocol("WM_DELETE_WINDOW", _on_close)
        ttk.Button(bot_row, text="關閉", command=_on_close).pack(side="right")
        self._fit_dialog_to_content(dlg, min_w=700, min_h=430)
        try:
            dlg.grab_set()
        except tk.TclError:
            pass

    def _srt_pick_ggml_cli(self) -> None:
        p = filedialog.askopenfilename(
            title="選擇本機 whisper-cli.exe（或 whisper.cpp 執行檔）",
            filetypes=[("執行檔 (*.exe)", "*.exe"), ("所有檔案", "*.*")],
        )
        if p:
            self.srt_ggml_cli_var.set(p)
            self._save_config()
            self._srt_detect_hw_async()

    def _srt_pick_out_dir(self) -> None:
        d = filedialog.askdirectory(title="選擇 SRT 字幕輸出資料夾")
        if d:
            self.srt_out_dir_var.set(d)
            self._save_config()
            self._srt_refresh_tree()

    def _srt_resolve_out_path(self, media_path: Path, target_lang: str = "") -> Path:
        lang_suffix = f".{target_lang}" if (target_lang and target_lang != TARGET_LANG_NONE) else ""
        out_name = f"{media_path.stem}{lang_suffix}.srt"
        if bool(self.srt_same_dir_var.get()):
            return media_path.parent / out_name
        out_dir = Path(self.srt_out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))
        return out_dir / out_name

    def _open_lyrics_align_dialog(self) -> None:
        LyricsAlignDialog(self, self)

    def _srt_add_paths(self, paths: Sequence[Path]) -> None:
        existing = {str(it["path"]).lower() for it in self._srt_items}
        added = 0
        for p in paths:
            if not p.is_file():
                continue
            key = str(p.resolve()).lower()
            if key in existing:
                continue
            existing.add(key)
            self._srt_items.append({"path": p.resolve(), "status": "待轉錄", "out_srt": None})
            added += 1
        if added:
            self._srt_refresh_tree()
            self._srt_log(tr_log(f"[清單] 已加入 {added} 個檔案（目前共 {len(self._srt_items)} 個）。"))

    def _srt_add_files(self) -> None:
        files = filedialog.askopenfilenames(
            title="選擇影片／音訊或現成 SRT 字幕檔（可多選）",
            filetypes=[
                ("影片／音訊／SRT 字幕", "*.mp4;*.mkv;*.mov;*.webm;*.mp3;*.wav;*.m4a;*.flac;*.ogg;*.srt"),
                ("SRT 字幕檔（直接校對／多國翻譯）", "*.srt"),
                ("所有檔案", "*.*"),
            ],
        )
        if files:
            self._srt_add_paths([Path(f) for f in files])

    def _srt_add_folder(self) -> None:
        d = filedialog.askdirectory(title="選擇包含影片的資料夾（例如某一場直播的切片資料夾）")
        if not d:
            return
        exts = {".mp4", ".mkv", ".mov", ".webm", ".mp3", ".wav", ".m4a"}
        found = sorted(p for p in Path(d).iterdir() if p.is_file() and p.suffix.lower() in exts)
        if not found:
            messagebox.showinfo(tr_log("提示"), tr_log("該資料夾中沒有支援的影片或音訊檔案。"))
            return
        self._srt_add_paths(found)

    def _srt_push_undo(self) -> None:
        self._srt_undo_stack.append(copy.deepcopy(self._srt_items))
        if len(self._srt_undo_stack) > 20:
            self._srt_undo_stack = self._srt_undo_stack[-20:]

    def _srt_remove_selected(self) -> None:
        if self._srt_running:
            return
        sel = self.srt_tree.selection()
        if not sel:
            return
        self._srt_push_undo()
        for idx in sorted({int(i) for i in sel if i.isdigit()}, reverse=True):
            if 0 <= idx < len(self._srt_items):
                self._srt_items.pop(idx)
        self._srt_refresh_tree()

    def _srt_clear_all(self) -> None:
        if self._srt_running:
            return
        if self._srt_items:
            self._srt_push_undo()
        self._srt_items.clear()
        self._srt_refresh_tree()

    def _srt_refresh_tree(self) -> None:
        if not hasattr(self, "srt_tree") or not self.winfo_exists():
            return
        for iid in self.srt_tree.get_children():
            self.srt_tree.delete(iid)
        for idx, it in enumerate(self._srt_items):
            p: Path = it["path"]
            out_p: Path = it["out_srt"] or self._srt_resolve_out_path(p)
            self.srt_tree.insert("", "end", iid=str(idx), values=(it["status"], p.name, out_p.name, str(p.parent)))

    def _srt_log(self, msg: str) -> None:
        def _append() -> None:
            if not hasattr(self, "srt_log_box") or not self.winfo_exists():
                return
            self.srt_log_box.configure(state="normal")
            self.srt_log_box.insert("end", tr_log(msg) + "\n")
            self.srt_log_box.see("end")
            self.srt_log_box.configure(state="disabled")

        self.after(0, _append)

    def _srt_set_progress(self, pct: float, status: str) -> None:
        raw_v = float(pct)

        def _upd() -> None:
            if not self.winfo_exists():
                return
            bar = getattr(self, "srt_prog_bar", None)
            if raw_v < 0.0:
                if bar is not None and not getattr(self, "_srt_prog_indet", False):
                    bar.configure(mode="indeterminate")
                    bar.start(12)
                    self._srt_prog_indet = True
                self.srt_status_var.set(status)
            else:
                v = max(0.0, min(100.0, raw_v))
                if bar is not None and getattr(self, "_srt_prog_indet", False):
                    bar.stop()
                    bar.configure(mode="determinate")
                    self._srt_prog_indet = False
                self.srt_prog_var.set(v)
                self.srt_status_var.set(f"{status} ({v:.0f}%)")

        self.after(0, _upd)

    def _srt_stop(self) -> None:
        self._srt_stop_evt.set()
        self._srt_log(tr_log("[停止] 正在中止字幕轉錄..."))

    def _srt_clear_remaining(self) -> None:
        """清除分頁 4 尚未完成／已中止／失敗的剩餘轉檔項目，僅保留已完成紀錄"""
        if self._srt_running:
            messagebox.showwarning(tr_log("提示"), tr_log("字幕轉錄執行中，請先按「⏹ 停止」後再清除剩餘進度。"))
            return
        rem = [it for it in self._srt_items if not str(it.get("status", "")).startswith("完成")]
        if not rem:
            self.srt_status_var.set(tr_log("目前沒有未完成的剩餘轉檔項目。"))
            return
        self._srt_push_undo()
        self._srt_items = [it for it in self._srt_items if str(it.get("status", "")).startswith("完成")]
        self._srt_refresh_tree()
        self.srt_prog_var.set(0.0)
        self.srt_status_var.set(tr_log(f"已清除 {len(rem)} 筆剩餘轉檔進度（按 Ctrl+Z 可復原）。"))
        self._srt_log(tr_log(f"[清除剩餘進度] 已清除 {len(rem)} 筆未完成轉檔項目（按 Ctrl+Z 可復原）。"))

    def _srt_start(self, resume_only: bool = False) -> None:
        if self._srt_running:
            return
        if not self._srt_items:
            messagebox.showwarning(tr_log("提示"), tr_log("請先點「選擇影片檔案...」或「加入整個資料夾...」加入要轉錄的影片！"))
            return

        selected_langs = [code for code, _lbl in self._srt_lang_choices if bool(self.srt_out_lang_vars[code].get())]
        if not selected_langs:
            messagebox.showwarning(tr_log("提示"), tr_log("請在「輸出語言」至少勾選一種要輸出的語言！"))
            return

        need_ai_srt = bool(self.srt_ai_proofread_var.get()) or any(c != TARGET_LANG_NONE for c in selected_langs)
        if need_ai_srt and not self._ensure_llm_api_key_ready("字幕 AI 翻譯／校對"):
            return

        if resume_only:
            snapshot = [
                (i, it) for i, it in enumerate(self._srt_items)
                if not str(it.get("status", "")).startswith("完成")
            ]
            if not snapshot:
                messagebox.showinfo(tr_log("提示"), tr_log("清單中的所有檔案都已完成，沒有剩餘進度需要接續！"))
                return
        else:
            snapshot = list(enumerate(self._srt_items))

        self._save_config()
        self._srt_running = True
        srt_local_only = bool(self.local_only_privacy_var.get())
        self._srt_stop_evt.clear()
        self.srt_start_btn.configure(state="disabled")
        if hasattr(self, "srt_resume_btn"):
            self.srt_resume_btn.configure(state="disabled")
        if hasattr(self, "srt_retranslate_btn"):
            self.srt_retranslate_btn.configure(state="disabled")
        self.srt_stop_btn.configure(state="normal")

        engine_key = _resolve_asr_engine_key(self.srt_engine_lbl_var.get())
        model_size = self.srt_model_var.get().strip() or "large-v3-turbo"
        whisper_device = self.whisper_device_var.get()
        whisper_device_state = {"device": whisper_device}
        lang_code = _resolve_asr_lang_code(self.srt_lang_lbl_var.get())
        ai_proofread = bool(self.srt_ai_proofread_var.get())
        disable_vad = (
            bool(self.srt_disable_vad_var.get())
            if getattr(self, "srt_disable_vad_var", None) is not None
            else False
        )
        diarize_enabled = (
            bool(self.srt_diarize_enabled_var.get())
            if getattr(self, "srt_diarize_enabled_var", None) is not None
            else False
        )
        diarize_speakers_key = str(getattr(self, "srt_diarize_speakers_key", "2") or "2").strip().lower()
        diarize_num_speakers = int(diarize_speakers_key) if diarize_speakers_key in ("2", "3", "4", "5", "6") else 2
        diarize_output_mode = str(getattr(self, "srt_diarize_output_mode_key", "merged") or "merged").strip().lower()
        if diarize_output_mode not in ("merged", "split", "both"):
            diarize_output_mode = "merged"
        ggml_cli = self.srt_ggml_cli_var.get().strip()
        ggml_model = self.srt_ggml_model_var.get().strip()
        use_glossary = bool(self.srt_use_glossary_var.get())
        srt_glossary_ai_select = bool(self.glossary_ai_select_var.get())
        srt_streamer_memory_enabled = bool(self.streamer_memory_enabled_var.get())
        llm_provider = self.llm_provider_var.get().strip() or LLM_PROVIDER_GEMINI
        llm_model = self.model_var.get().strip() or "gemini-3.5-flash-lite"
        llm_base_url = self.llm_base_url_var.get().strip() or DEFAULT_OPENAI_BASE_URL
        llm_api_key = (
            get_openai_api_key()
            if llm_provider.lower() in (LLM_PROVIDER_OPENAI, "openai", "openai_compat", "ollama")
            else get_gemini_api_key()
        )
        srt_params_override: dict[str, Any] = {
            "provider": llm_provider,
            "model_name": llm_model,
            "base_url": llm_base_url,
            "glossary_ai_select": srt_glossary_ai_select,
            "srt_glossary_group_override": getattr(self, "srt_glossary_group_override", ""),
            "local_only": srt_local_only,
        }

        def _worker() -> None:
            ok_cnt = 0
            fail_cnt = 0
            total = len(snapshot)
            try:
                for pos, (idx, item) in enumerate(snapshot, start=1):
                    if self._srt_stop_evt.is_set():
                        break
                    media_p: Path = item["path"]
                    is_existing_srt = media_p.suffix.lower() == ".srt"
                    item["status"] = "讀取 SRT 中..." if is_existing_srt else "轉錄中..."
                    self.after(0, self._srt_refresh_tree)
                    self._srt_log(
                        tr_log(f"=== [{pos}/{total}] {'直接校對／翻譯現成字幕' if is_existing_srt else '開始轉錄'}：{media_p.name}（輸出 {len(selected_langs)} 種語言）===")
                    )
                    t0 = time.perf_counter()
                    try:
                        trans_targets = [c for c in selected_langs if c != TARGET_LANG_NONE]
                        has_trans = bool(trans_targets) or ai_proofread
                        base_segs: List[Any] = []
                        sample_preview = ""

                        if is_existing_srt:
                            if not trans_targets and not ai_proofread:
                                raise RuntimeError(tr_log("您選的是現成 .srt 字幕檔，請勾選目標輸出語言（如英文、日文）或勾選「啟用 AI 校對」！"))
                            base_segs = parse_srt_text(media_p.read_text(encoding="utf-8", errors="ignore"))
                            if not base_segs:
                                raise RuntimeError(tr_log(f"無法從 {media_p.name} 解析出任何字幕片段。"))
                            n_segs = len(base_segs)
                            if n_segs <= 18:
                                sampled_segs = list(base_segs)
                            else:
                                mid_start = max(6, (n_segs // 2) - 3)
                                sampled_segs = list(base_segs[:6]) + list(base_segs[mid_start : mid_start + 6]) + list(base_segs[-6:])
                            sample_preview = " ".join(
                                str(getattr(s, "text", "") or "").strip() for s in sampled_segs
                            )[:600]
                            self._srt_log(tr_log(f"  -> 已載入現成字幕 {len(base_segs)} 句（跳過語音辨識，直接進入 AI 處理）。"))

                        # 讀取詞庫前，先由 AI（或本機規則）確認本片需要載入哪些專名詞庫，避免跨主播／跨遊戲誤改
                        item_glossary_groups: Optional[List[dict[str, Any]]] = None
                        item_init_prompt = ""
                        item_llm_glossary_hint = ""
                        parent_hint = media_p.parent.name if media_p.parent else ""
                        if use_glossary:
                            item_glossary_groups = self._select_glossary_for_context(
                                title=media_p.stem,
                                uploader=parent_hint,
                                filename=media_p.name,
                                sample_text=sample_preview,
                                log=self._srt_log,
                                params_override=srt_params_override,
                            )
                            item_init_prompt = self._build_whisper_initial_prompt(
                                lang_code=lang_code,
                                selected_groups=item_glossary_groups,
                                title_override=media_p.stem,
                                uploader_override="",
                            )
                            llm_asr_terms, _llm_pairs = parse_glossary_entries(
                                self._collect_enabled_glossary_raw_tokens(selected_groups=item_glossary_groups)
                            )
                            full_llm_hint = "、".join(list(dict.fromkeys(llm_asr_terms)))
                            if len(full_llm_hint) > 1200:
                                self._srt_log(
                                    tr_log(f"[警告] 詞庫專有名詞總長 {len(full_llm_hint)} 字，送給 LLM 的參考詞表已截斷為前 1200 字。")
                                )
                                full_llm_hint = full_llm_hint[:1200]
                            item_llm_glossary_hint = full_llm_hint or item_init_prompt

                        # 若啟用主播記憶，嘗試從檔名／父資料夾比對已記憶主播以供字幕校對與翻譯參考
                        srt_mem_prompt = ""
                        if srt_streamer_memory_enabled:
                            item_streamers, item_game_tags = self.get_vod_meta_tags(
                                parent_hint,
                                title=media_p.stem,
                                uploader="",
                            )
                            if item_streamers or item_game_tags:
                                srt_mem_prompt = self.streamer_memory.build_multi_streamer_guidance_prompt(
                                    item_streamers,
                                    game_tags=item_game_tags,
                                )

                        if not is_existing_srt:
                            def _pcb(p_val: float, st_msg: str, _pos: int = pos, _ht: bool = has_trans, _de: bool = diarize_enabled) -> None:
                                if p_val < 0.0:
                                    self._srt_set_progress(-1.0, f"[{_pos}/{total}] {st_msg}")
                                    return
                                asr_weight = 0.35 if (_ht and _de) else (0.45 if _ht else (0.70 if _de else 1.0))
                                scaled = p_val * asr_weight
                                overall = ((_pos - 1) + scaled / 100.0) / max(1, total) * 100.0
                                self._srt_set_progress(overall, f"[{_pos}/{total}] {st_msg}")

                            base_segs = transcribe_media_to_segments(
                                media_p,
                                engine=engine_key,
                                model_size=model_size,
                                ggml_cli_path=ggml_cli,
                                ggml_model_path=ggml_model,
                                language=lang_code,
                                initial_prompt=item_init_prompt,
                                vad_filter=not disable_vad,
                                cancel_event=self._srt_stop_evt,
                                log=self._srt_log,
                                progress_cb=_pcb,
                                device=whisper_device,
                                device_state=whisper_device_state,
                            )

                        # 若勾選「區分講者」且來源為音訊／影片，執行離線語者分離＋聲紋庫逐句複檢（失敗或未安裝則優雅退回一般輸出）
                        diar_segments: Optional[List[Dict[str, Any]]] = None
                        diar_speaker_names: Dict[str, str] = {}
                        diar_rescored_base: Optional[List[Any]] = None
                        if diarize_enabled and not is_existing_srt and base_segs and not self._srt_stop_evt.is_set():
                            import speaker_diarization

                            if not speaker_diarization.is_diarization_installed():
                                self._srt_log(t("diar.fallback_warn", reason="bin/diarization not installed"))
                            else:
                                item["status"] = t("diar.status_analyzing")
                                self.after(0, self._srt_refresh_tree)
                                diar_lo = 0.35 if has_trans else 0.70
                                diar_span = 0.15 if has_trans else 0.28

                                def _diar_pcb(p_val: float, st_msg: str, _pos: int = pos, _lo: float = diar_lo, _sp: float = diar_span) -> None:
                                    if p_val < 0.0:
                                        self._srt_set_progress(-1.0, f"[{_pos}/{total}] {st_msg}")
                                        return
                                    frac = _lo + _sp * (max(0.0, min(100.0, float(p_val))) / 100.0)
                                    overall = ((_pos - 1) + frac) / max(1, total) * 100.0
                                    self._srt_set_progress(overall, f"[{_pos}/{total}] {st_msg}")

                                try:
                                    diar_res = speaker_diarization.run_speaker_diarization(
                                        media_p,
                                        num_speakers=diarize_num_speakers,
                                        asr_segments=base_segs,
                                        cancel_event=self._srt_stop_evt,
                                        log=self._srt_log,
                                        progress_cb=_diar_pcb,
                                    )
                                    raw_diar_segs = diar_res.get("segments") if isinstance(diar_res, dict) else None
                                    if isinstance(raw_diar_segs, list) and raw_diar_segs:
                                        diar_segments = raw_diar_segs
                                        aligned_preview = speaker_diarization.assign_speakers_to_segments(
                                            base_segs,
                                            diar_segments,
                                        )
                                        cluster_embs = (
                                            diar_res.get("speaker_embeddings")
                                            if isinstance(diar_res, dict) and isinstance(diar_res.get("speaker_embeddings"), dict)
                                            else {}
                                        )
                                        asr_seg_embs = (
                                            diar_res.get("asr_segment_embeddings")
                                            if isinstance(diar_res, dict) and isinstance(diar_res.get("asr_segment_embeddings"), list)
                                            else None
                                        )
                                        vp_store = speaker_diarization.load_voiceprint_store()
                                        diar_speaker_names, vp_matches = speaker_diarization.resolve_diarization_speaker_names(
                                            aligned_preview,
                                            cluster_embs,
                                            voiceprint_store=vp_store,
                                            asr_segment_embeddings=asr_seg_embs,
                                            allow_ai_inference=bool(has_trans),
                                            ai_infer_fn=lambda rem_segs: speaker_diarization.infer_speaker_names_with_llm(
                                                rem_segs,
                                                provider=llm_provider,
                                                model_name=llm_model,
                                                api_key=llm_api_key,
                                                base_url=llm_base_url,
                                                local_only=srt_local_only,
                                                log=self._srt_log,
                                            ),
                                            log=self._srt_log,
                                        )
                                        aligned_named = speaker_diarization.assign_speakers_to_segments(
                                            base_segs,
                                            diar_segments,
                                            speaker_names=diar_speaker_names,
                                        )
                                        diar_rescored_base, _corr_cnt, _rescore_stats = (
                                            speaker_diarization.rescore_segments_with_voiceprints(
                                                aligned_named,
                                                asr_seg_embs,
                                                voiceprint_store=vp_store,
                                                matched_voiceprints=vp_matches,
                                                cluster_embeddings=cluster_embs,
                                                log=self._srt_log,
                                            )
                                        )
                                except Exception as diar_exc:
                                    if self._srt_stop_evt.is_set():
                                        raise
                                    self._srt_log(t("diar.fallback_warn", reason=str(diar_exc)[:160]))
                                    diar_segments = None
                                    diar_rescored_base = None

                        saved_srts: List[Path] = []
                        item_untranslated_total = 0
                        item_untranslated_notes: List[tuple[Path, str, List[int]]] = []
                        # 1. 若有勾選「原文」，若同時勾選「啟用 AI 校對」則先經 AI 抓同音錯字潤飾，否則 0 AI 直接輸出
                        if TARGET_LANG_NONE in selected_langs:
                            orig_segs = base_segs
                            is_zh_orig = (lang_code or "").strip().lower() in ("zh", "zh-tw")
                            proof_report: Dict[str, Any] = {}
                            if ai_proofread:
                                item["status"] = "AI 校對原文中..."
                                self.after(0, self._srt_refresh_tree)
                                if not (lang_code or "").strip():
                                    proof_lang = "auto_proofread"
                                    pair_lang = ""
                                elif lang_code in ("ja", "en", "ko", "yue", "id", "de", "fr", "zh-CN"):
                                    proof_lang = lang_code
                                    pair_lang = lang_code
                                else:
                                    proof_lang = "zh-TW"
                                    pair_lang = "zh-TW"
                                def _proof_cb(
                                    p_val: float,
                                    st_msg: str,
                                    _pos: int = pos,
                                    _has_extra: bool = bool(trans_targets),
                                ) -> None:
                                    lo = 0.50 if diar_segments else 0.45
                                    span = 0.15 if _has_extra else (0.98 - lo)
                                    frac = lo + span * (max(0.0, min(100.0, float(p_val))) / 100.0)
                                    overall = ((_pos - 1) + frac) / max(1, total) * 100.0
                                    self._srt_set_progress(overall, f"[{_pos}/{total}] {st_msg}")

                                orig_segs = translate_srt_segments(
                                    base_segs,
                                    proof_lang,
                                    provider=llm_provider,
                                    model_name=llm_model,
                                    api_key=llm_api_key,
                                    base_url=llm_base_url,
                                    glossary_hint=item_llm_glossary_hint,
                                    glossary_pairs=self._get_glossary_translation_pairs(
                                        pair_lang, selected_groups=item_glossary_groups
                                    ) if use_glossary else [],
                                    streamer_memory_prompt=srt_mem_prompt,
                                    local_only=srt_local_only,
                                    cancel_event=self._srt_stop_evt,
                                    log=self._srt_log,
                                    progress_cb=_proof_cb,
                                    report_out=proof_report,
                                )
                            if not is_existing_srt or ai_proofread:
                                if use_glossary:
                                    # 套用本機習慣換字（如 甚麼[zh-TW]=什麼），0 AI 耗時直接精準替換
                                    orig_lang_key = (
                                        lang_code
                                        if lang_code in ("ja", "en", "ko", "yue", "id", "de", "fr", "zh-CN")
                                        else ("zh-TW" if is_zh_orig else "")
                                    )
                                    orig_segs = apply_text_replacements(
                                        orig_segs,
                                        self._get_glossary_translation_pairs(
                                            orig_lang_key, strict_lang_only=True, selected_groups=item_glossary_groups
                                        ),
                                    )
                                orig_base_path = self._srt_resolve_out_path(media_p, target_lang=TARGET_LANG_NONE)
                                if diar_segments:
                                    import speaker_diarization

                                    if diar_rescored_base is not None and len(orig_segs) == len(diar_rescored_base):
                                        diar_orig = speaker_diarization.apply_aligned_speakers(orig_segs, diar_rescored_base)
                                    else:
                                        diar_orig = speaker_diarization.assign_speakers_to_segments(
                                            orig_segs,
                                            diar_segments,
                                            speaker_names=diar_speaker_names,
                                        )
                                    out_paths = speaker_diarization.write_diarized_srt_outputs(
                                        diar_orig,
                                        orig_base_path,
                                        output_mode=diarize_output_mode,
                                        to_traditional=is_zh_orig,
                                        target_script="zh-TW" if is_zh_orig else "",
                                    )
                                    saved_srts.extend(out_paths)
                                    names_txt = ", ".join(p.name for p in out_paths)
                                    orig_tag = t("tab3.lang_orig") + ("+AI" if ai_proofread else "")
                                    self._srt_log(
                                        t("diar.log_exported_srt", tag=orig_tag, files=names_txt, count=len(orig_segs))
                                    )
                                    orig_out_ref = out_paths[0] if out_paths else orig_base_path
                                else:
                                    orig_out = make_unique_srt_path(orig_base_path)
                                    write_segments_to_srt(
                                        orig_segs,
                                        orig_out,
                                        to_traditional=is_zh_orig,
                                        target_script="zh-TW" if is_zh_orig else "",
                                    )
                                    saved_srts.append(orig_out)
                                    self._srt_log(tr_log(f"  -> [原文{'+AI校對' if ai_proofread else ''}] 已輸出 {orig_out.name}（{len(orig_segs)} 句）"))
                                    orig_out_ref = orig_out
                                proof_untrans = list(proof_report.get("untranslated_indices") or [])
                                if proof_untrans:
                                    item_untranslated_total += len(proof_untrans)
                                    item_untranslated_notes.append((orig_out_ref, proof_lang, proof_untrans))

                        # 2. 針對每個勾選的翻譯／校對目標語言依序輸出（同一次語音辨識複用，完全不重跑 Whisper！）
                        for t_i, t_lang in enumerate(trans_targets, start=1):
                            if self._srt_stop_evt.is_set():
                                break
                            item["status"] = f"翻譯中 {t_i}/{len(trans_targets)} ({t_lang})..."
                            self.after(0, self._srt_refresh_tree)

                            def _tcb(p_val: float, st_msg: str, _pos: int = pos, _ti: int = t_i, _tn: int = len(trans_targets), _ap: bool = (ai_proofread and TARGET_LANG_NONE in selected_langs)) -> None:
                                base_lo = 0.65 if (_ap and diar_segments) else (0.60 if _ap else (0.50 if diar_segments else 0.45))
                                base_span = 1.0 - base_lo
                                frac = base_lo + base_span * (((_ti - 1) + (p_val / 100.0)) / max(1, _tn))
                                overall = ((_pos - 1) + frac) / max(1, total) * 100.0
                                self._srt_set_progress(overall, f"[{_pos}/{total}] ({t_lang}) {st_msg}")

                            t_report: Dict[str, Any] = {}
                            t_segs = translate_srt_segments(
                                base_segs,
                                t_lang,
                                provider=llm_provider,
                                model_name=llm_model,
                                api_key=llm_api_key,
                                base_url=llm_base_url,
                                glossary_hint=item_llm_glossary_hint,
                                glossary_pairs=self._get_glossary_translation_pairs(
                                    t_lang, selected_groups=item_glossary_groups
                                ) if use_glossary else [],
                                streamer_memory_prompt=srt_mem_prompt,
                                local_only=srt_local_only,
                                cancel_event=self._srt_stop_evt,
                                log=self._srt_log,
                                progress_cb=_tcb,
                                report_out=t_report,
                            )
                            if use_glossary:
                                t_segs = apply_text_replacements(
                                    t_segs,
                                    self._get_glossary_translation_pairs(
                                        t_lang, strict_lang_only=True, selected_groups=item_glossary_groups
                                    ),
                                )
                            eff_script = "zh-TW" if t_lang in ("zh-TW", "yue") else ("zh-CN" if t_lang == "zh-CN" else "")
                            t_base_path = self._srt_resolve_out_path(media_p, target_lang=t_lang)
                            if diar_segments:
                                import speaker_diarization

                                if diar_rescored_base is not None and len(t_segs) == len(diar_rescored_base):
                                    diar_t = speaker_diarization.apply_aligned_speakers(t_segs, diar_rescored_base)
                                else:
                                    diar_t = speaker_diarization.assign_speakers_to_segments(
                                        t_segs,
                                        diar_segments,
                                        speaker_names=diar_speaker_names,
                                    )
                                out_paths = speaker_diarization.write_diarized_srt_outputs(
                                    diar_t,
                                    t_base_path,
                                    output_mode=diarize_output_mode,
                                    to_traditional=(eff_script == "zh-TW"),
                                    target_script=eff_script,
                                )
                                saved_srts.extend(out_paths)
                                names_txt = ", ".join(p.name for p in out_paths)
                                self._srt_log(
                                    t("diar.log_exported_srt", tag=t_lang, files=names_txt, count=len(t_segs))
                                )
                                t_out_ref = out_paths[0] if out_paths else t_base_path
                            else:
                                t_out = make_unique_srt_path(t_base_path)
                                write_segments_to_srt(t_segs, t_out, to_traditional=(eff_script == "zh-TW"), target_script=eff_script)
                                saved_srts.append(t_out)
                                self._srt_log(tr_log(f"  -> [{t_lang}] 已輸出 {t_out.name}（{len(t_segs)} 句）"))
                                t_out_ref = t_out

                            t_untrans = list(t_report.get("untranslated_indices") or [])
                            if t_untrans:
                                item_untranslated_total += len(t_untrans)
                                item_untranslated_notes.append((t_out_ref, t_lang, t_untrans))

                        for note_path, note_lang, note_idxs in item_untranslated_notes:
                            self._srt_log(
                                t(
                                    "srt_translate.suggest_partial_retranslate",
                                    filename=note_path.name,
                                    count=len(note_idxs),
                                    ranges=format_segment_index_ranges(note_idxs),
                                )
                            )
                            item["untranslated_lang"] = note_lang
                            item["untranslated_indices"] = list(note_idxs)

                        dt = time.perf_counter() - t0
                        if self._srt_stop_evt.is_set():
                            item["status"] = "已中止"
                            if saved_srts:
                                item["out_srt"] = saved_srts[-1]
                            self._srt_log(tr_log(f"  -> [已中止] {media_p.name} 尚未完成所有勾選語言（已產出 {len(saved_srts)} 份，可點擊「接續剩餘進度」重跑）。"))
                        else:
                            if item_untranslated_total > 0:
                                item["status"] = t("tab3.status_done_with_warn", files=len(saved_srts), count=item_untranslated_total)
                            else:
                                item["status"] = f"完成 ({len(saved_srts)}檔)"
                            if saved_srts:
                                item["out_srt"] = saved_srts[-1]
                            ok_cnt += 1
                            self._srt_log(tr_log(f"  -> [全部完成] 共輸出 {len(saved_srts)} 份 SRT（總耗時 {dt:.1f}s）"))
                    except Exception as exc:
                        item["status"] = "已中止" if self._srt_stop_evt.is_set() else "失敗"
                        fail_cnt += 1
                        self._srt_log(tr_log(f"  -> [失敗] {media_p.name}：{exc}"))
                    self.after(0, self._srt_refresh_tree)
            finally:
                def _done() -> None:
                    self._srt_running = False
                    if not self.winfo_exists():
                        return
                    bar = getattr(self, "srt_prog_bar", None)
                    if bar is not None and getattr(self, "_srt_prog_indet", False):
                        bar.stop()
                        bar.configure(mode="determinate")
                        self._srt_prog_indet = False
                    self.srt_start_btn.configure(state="normal")
                    if hasattr(self, "srt_resume_btn"):
                        self.srt_resume_btn.configure(state="normal")
                    if hasattr(self, "srt_retranslate_btn"):
                        self.srt_retranslate_btn.configure(state="normal")
                    self.srt_stop_btn.configure(state="disabled")
                    done_txt = f"轉錄結束：成功 {ok_cnt} 支、失敗 {fail_cnt} 支"
                    self.srt_status_var.set(done_txt)
                    if ok_cnt > 0:
                        self.srt_prog_var.set(100.0)
                    self._srt_log(f"=== {done_txt} ===")
                self.after(0, _done)

        self._run_in_thread(_worker)

    def _resolve_retranslate_target_lang(self, srt_path: Path, item: Optional[dict[str, Any]] = None) -> str:
        """推斷局部補翻的目標語言：依序取檔名後綴、項目上次殘留語系、分頁 3 已勾選之目標語系，預設 zh-TW。"""
        inferred = infer_target_lang_from_srt_path(srt_path)
        if inferred:
            return inferred
        if isinstance(item, dict):
            prev_lang = str(item.get("untranslated_lang") or "").strip()
            if prev_lang and prev_lang not in (TARGET_LANG_NONE, "auto_proofread"):
                return prev_lang
        for code, _lbl in getattr(self, "_srt_lang_choices", []):
            if code != TARGET_LANG_NONE and bool(self.srt_out_lang_vars[code].get()):
                return code
        return "zh-TW"

    def _srt_retranslate_residual_action(self, srt_path_override: Optional[Path] = None) -> None:
        """分頁 3 既有 SRT 殘留原文局部補翻入口（不重跑語音辨識，回寫前自動備份）。"""
        if self._srt_running:
            messagebox.showwarning(t("common.hint"), t("tab3.retranslate_busy_warn"))
            return

        selected_item: Optional[dict[str, Any]] = None
        srt_p: Optional[Path] = Path(srt_path_override) if srt_path_override is not None else None
        if srt_p is None:
            sel = self.srt_tree.selection() if hasattr(self, "srt_tree") else ()
            if sel and sel[0].isdigit() and 0 <= int(sel[0]) < len(self._srt_items):
                selected_item = self._srt_items[int(sel[0])]
                cand_out = selected_item.get("out_srt")
                cand_src = selected_item.get("path")
                if isinstance(cand_out, Path) and cand_out.is_file():
                    srt_p = cand_out
                elif isinstance(cand_src, Path) and cand_src.suffix.lower() == ".srt" and cand_src.is_file():
                    srt_p = cand_src
                elif isinstance(cand_src, Path):
                    resolved_cand = self._srt_resolve_out_path(cand_src)
                    if resolved_cand.is_file():
                        srt_p = resolved_cand

        if srt_p is None or not srt_p.is_file():
            picked = filedialog.askopenfilename(
                title=t("tab3.retranslate_pick_title"),
                filetypes=[("SRT", "*.srt"), ("All files", "*.*")],
            )
            if not picked:
                return
            srt_p = Path(picked)

        target_lang = self._resolve_retranslate_target_lang(srt_p, selected_item)
        if not self._ensure_llm_api_key_ready("字幕 AI 翻譯／校對"):
            return

        # 於主執行緒預先讀取純 Python 設定值，遵守 Tkinter 執行緒安全規範
        srt_local_only = bool(self.local_only_privacy_var.get())
        use_glossary = bool(self.srt_use_glossary_var.get())
        srt_glossary_ai_select = bool(self.glossary_ai_select_var.get())
        srt_streamer_memory_enabled = bool(self.streamer_memory_enabled_var.get())
        llm_provider = self.llm_provider_var.get().strip() or LLM_PROVIDER_GEMINI
        llm_model = self.model_var.get().strip() or "gemini-3.5-flash-lite"
        llm_base_url = self.llm_base_url_var.get().strip() or DEFAULT_OPENAI_BASE_URL
        llm_api_key = (
            get_openai_api_key()
            if llm_provider.lower() in (LLM_PROVIDER_OPENAI, "openai", "openai_compat", "ollama")
            else get_gemini_api_key()
        )
        srt_params_override: dict[str, Any] = {
            "provider": llm_provider,
            "model_name": llm_model,
            "base_url": llm_base_url,
            "glossary_ai_select": srt_glossary_ai_select,
            "srt_glossary_group_override": getattr(self, "srt_glossary_group_override", ""),
            "local_only": srt_local_only,
        }

        self._srt_running = True
        self._srt_stop_evt.clear()
        self.srt_start_btn.configure(state="disabled")
        if hasattr(self, "srt_resume_btn"):
            self.srt_resume_btn.configure(state="disabled")
        if hasattr(self, "srt_retranslate_btn"):
            self.srt_retranslate_btn.configure(state="disabled")
        self.srt_stop_btn.configure(state="normal")
        self._srt_set_progress(5.0, t("tab3.retranslate_status_running"))

        def _worker() -> None:
            final_status = t("tab3.retranslate_status_failed")
            try:
                parent_hint = srt_p.parent.name if srt_p.parent else ""
                item_glossary_groups: Optional[List[dict[str, Any]]] = None
                item_llm_glossary_hint = ""
                if use_glossary:
                    item_glossary_groups = self._select_glossary_for_context(
                        title=srt_p.stem,
                        uploader=parent_hint,
                        filename=srt_p.name,
                        sample_text="",
                        log=self._srt_log,
                        params_override=srt_params_override,
                    )
                    llm_asr_terms, _llm_pairs = parse_glossary_entries(
                        self._collect_enabled_glossary_raw_tokens(selected_groups=item_glossary_groups)
                    )
                    full_llm_hint = "、".join(list(dict.fromkeys(llm_asr_terms)))
                    item_llm_glossary_hint = full_llm_hint[:1200]

                srt_mem_prompt = ""
                if srt_streamer_memory_enabled:
                    item_streamers, item_game_tags = self.get_vod_meta_tags(
                        parent_hint,
                        title=srt_p.stem,
                        uploader="",
                    )
                    if item_streamers or item_game_tags:
                        srt_mem_prompt = self.streamer_memory.build_multi_streamer_guidance_prompt(
                            item_streamers,
                            game_tags=item_game_tags,
                        )

                result = retranslate_residual_srt_file(
                    srt_p,
                    target_lang,
                    provider=llm_provider,
                    model_name=llm_model,
                    api_key=llm_api_key,
                    base_url=llm_base_url,
                    glossary_hint=item_llm_glossary_hint,
                    glossary_pairs=self._get_glossary_translation_pairs(
                        target_lang, selected_groups=item_glossary_groups
                    ) if use_glossary else [],
                    strict_post_replacements=self._get_glossary_translation_pairs(
                        target_lang, strict_lang_only=True, selected_groups=item_glossary_groups
                    ) if use_glossary else [],
                    streamer_memory_prompt=srt_mem_prompt,
                    local_only=srt_local_only,
                    create_backup=True,
                    cancel_event=self._srt_stop_evt,
                    log=self._srt_log,
                    progress_cb=self._srt_set_progress,
                )
                st = str(result.get("status") or "")
                if st == "clean":
                    final_status = t("tab3.retranslate_status_clean")
                elif st == "partial":
                    final_status = t(
                        "tab3.retranslate_status_partial",
                        remaining=len(result.get("remaining_indices") or []),
                    )
                else:
                    final_status = t(
                        "tab3.retranslate_status_done",
                        updated=len(result.get("retranslated_indices") or []),
                        detected=len(result.get("detected_indices") or []),
                    )
            except Exception as exc:
                self._srt_log(tr_log(f"  -> [失敗] {srt_p.name}：{exc}"))
                final_status = t("tab3.retranslate_status_failed")
            finally:
                def _done() -> None:
                    self._srt_running = False
                    if not self.winfo_exists():
                        return
                    bar = getattr(self, "srt_prog_bar", None)
                    if bar is not None and getattr(self, "_srt_prog_indet", False):
                        bar.stop()
                        bar.configure(mode="determinate")
                        self._srt_prog_indet = False
                    self.srt_start_btn.configure(state="normal")
                    if hasattr(self, "srt_resume_btn"):
                        self.srt_resume_btn.configure(state="normal")
                    if hasattr(self, "srt_retranslate_btn"):
                        self.srt_retranslate_btn.configure(state="normal")
                    self.srt_stop_btn.configure(state="disabled")
                    self.srt_status_var.set(final_status)
                    self.srt_prog_var.set(100.0)
                self.after(0, _done)

        self._run_in_thread(_worker)

    def _srt_preview_selected(self) -> None:
        sel = self.srt_tree.selection()
        if not sel or not sel[0].isdigit():
            messagebox.showinfo(tr_log("提示"), tr_log("請先在清單點選一支已產出 SRT 的項目。"))
            return
        idx = int(sel[0])
        if not (0 <= idx < len(self._srt_items)):
            return
        it = self._srt_items[idx]
        srt_p: Path = it["out_srt"] or self._srt_resolve_out_path(it["path"])
        if not srt_p.is_file():
            messagebox.showinfo(tr_log("提示"), tr_log(f"尚未找到字幕檔：{srt_p.name}\n請先按「★ 開始產生 SRT 字幕」。"))
            return
        dlg = tk.Toplevel(self)
        dlg.title(tr_text(f"SRT 字幕預覽 - {srt_p.name}"))
        dlg.transient(self)
        footer = ttk.Frame(dlg)
        footer.pack(side="bottom", fill="x", padx=10, pady=(0, 10))
        ttk.Button(footer, text=t("common.close"), command=dlg.destroy).pack(side="right")
        box = scrolledtext.ScrolledText(dlg, font=("Consolas", 10), wrap="word", width=76, height=22)
        box.pack(side="top", fill="both", expand=True, padx=10, pady=(10, 6))
        box.insert("1.0", srt_p.read_text(encoding="utf-8", errors="ignore"))
        box.configure(state="disabled")
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        self._fit_dialog_to_content(dlg, min_w=520, max_w=900, min_h=340, max_h=760)

    def _on_srt_tree_right_click(self, event: tk.Event) -> None:
        row = self.srt_tree.identify_row(event.y)
        if row and row not in self.srt_tree.selection():
            self.srt_tree.selection_set(row)
        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label=tr_text("預覽選中 SRT"), command=self._srt_preview_selected)
        menu.add_command(label=t("tab3.retranslate_residual_menu"), command=self._srt_retranslate_residual_action)
        menu.add_command(label=t("tab1.open_out_dir_icon"), command=self._srt_open_out_dir)
        menu.add_separator()
        menu.add_command(label=tr_text("移除選取"), command=self._srt_remove_selected)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _srt_open_out_dir(self) -> None:
        sel = self.srt_tree.selection()
        if sel and sel[0].isdigit() and 0 <= int(sel[0]) < len(self._srt_items):
            p = self._srt_resolve_out_path(self._srt_items[int(sel[0])]["path"]).parent
        elif self._srt_items:
            p = self._srt_resolve_out_path(self._srt_items[0]["path"]).parent
        else:
            p = Path(self.srt_out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))
        p.mkdir(parents=True, exist_ok=True)
        self._open_local_file(p)

    def _load_config(self) -> None:
        self._config_load_failed_io = False
        if not CONFIG_PATH.is_file():
            return
        try:
            raw_text = CONFIG_PATH.read_text(encoding="utf-8")
        except OSError as exc:
            self._config_load_failed_io = True
            self.log(tr_log(f"[警告] 讀取設定檔失敗：{exc}"))
            return
        try:
            data = json.loads(raw_text)
        except Exception as exc:
            bak_path = _backup_corrupt_file(CONFIG_PATH)
            bak_hint = f"（已備份至 {bak_path.name}）" if bak_path else ""
            self.log(tr_log(f"[警告] 設定檔 {CONFIG_PATH.name} 已損毀{bak_hint}，將改用預設設定：{exc}"))
            return
        if not isinstance(data, dict):
            bak_path = _backup_corrupt_file(CONFIG_PATH)
            bak_hint = f"（已備份至 {bak_path.name}）" if bak_path else ""
            self.log(tr_log(f"[警告] 設定檔 {CONFIG_PATH.name} 格式異常（非 JSON 物件）{bak_hint}，將改用預設設定。"))
            return

        bad_fields: List[str] = []
        self.cuda_runtime_prompt_dismissed = data.get("cuda_runtime_prompt_dismissed") is True
        self.env_check_dismissed = data.get("env_check_dismissed") is True

        def _load_field(field_name: str, fn: Callable[[], None]) -> None:
            try:
                fn()
            except Exception:
                bad_fields.append(field_name)

        def _set_float_field(field_name: str, var: Any, min_val: Optional[float] = None, max_val: Optional[float] = None) -> None:
            if field_name not in data:
                return
            raw = data[field_name]
            if isinstance(raw, bool) or raw is None:
                bad_fields.append(field_name)
                return
            try:
                val = float(str(raw).strip()) if isinstance(raw, str) else float(raw)
                if not math.isfinite(val):
                    raise ValueError("non-finite")
                if min_val is not None:
                    val = max(min_val, val)
                if max_val is not None:
                    val = min(max_val, val)
                var.set(val)
            except Exception:
                bad_fields.append(field_name)

        def _set_int_field(field_name: str, var: Any, min_val: Optional[int] = None, max_val: Optional[int] = None) -> None:
            if field_name not in data:
                return
            raw = data[field_name]
            if isinstance(raw, bool) or raw is None:
                bad_fields.append(field_name)
                return
            try:
                val = int(str(raw).strip()) if isinstance(raw, str) else int(raw)
                if min_val is not None:
                    val = max(min_val, val)
                if max_val is not None:
                    val = min(max_val, val)
                var.set(val)
            except Exception:
                bad_fields.append(field_name)

        _load_field("bridge_enabled", lambda: self.bridge_enabled_var.set(bool(data["bridge_enabled"])) if "bridge_enabled" in data else None)
        _load_field("background_run", lambda: self.background_run_var.set(bool(data.get("background_run", False))))

        def _load_bridge_misc() -> None:
            saved_stream_mode = str(data.get("bridge_stream_mode") or "full_analyze").strip()
            if saved_stream_mode in BRIDGE_STREAM_MODE_LABELS:
                self.bridge_stream_mode_var.set(saved_stream_mode)
            if "bridge_port" in data:
                raw_bp = data["bridge_port"]
                if isinstance(raw_bp, bool) or raw_bp is None:
                    bad_fields.append("bridge_port")
                else:
                    try:
                        bridge_port = int(raw_bp)
                        if 1024 <= bridge_port <= 65535:
                            self.bridge_port_var.set(str(bridge_port))
                        else:
                            bad_fields.append("bridge_port")
                    except (TypeError, ValueError):
                        bad_fields.append("bridge_port")
            if isinstance(data.get("bridge_token"), str) and data["bridge_token"].strip():
                self.bridge_token_var.set(data["bridge_token"].strip())
            if isinstance(data.get("bridge_pending_markers"), dict):
                self.bridge_pending_markers = {
                    str(key): [item for item in items if isinstance(item, dict)]
                    for key, items in data["bridge_pending_markers"].items()
                    if str(key).strip() and isinstance(items, list)
                }

        _load_field("bridge", _load_bridge_misc)

        def _load_paths_and_modes() -> None:
            if "out_dir" in data:
                self.out_dir_var.set(_resolve_portable_dir(str(data["out_dir"]), "clips"))
            if "generic_out_dir" in data and str(data["generic_out_dir"]).strip():
                self.generic_out_dir_var.set(_resolve_portable_dir(str(data["generic_out_dir"]), "video_downloads"))
            if "media_out_dir" in data and str(data["media_out_dir"]).strip():
                self.media_out_dir_var.set(_resolve_portable_dir(str(data["media_out_dir"]), "image_downloads"))
            if "media_webp_auto" in data and hasattr(self, "media_webp_auto_var"):
                saved_webp = to_canonical_zh(str(data["media_webp_auto"]).strip())
                if saved_webp:
                    self.media_webp_auto_var.set(tr_text(saved_webp))
            if "cloud_cut_mode" in data:
                self.cloud_cut_mode_var.set(bool(data["cloud_cut_mode"]))
            if "live_from_start" in data:
                self.live_from_start_var.set(bool(data["live_from_start"]))
            saved_bridge_quality = to_canonical_zh(str(data.get("bridge_video_quality") or "最高畫質 MP4（預設）").strip())
            if saved_bridge_quality in GENERIC_QUALITY_MAP:
                self.bridge_video_quality_var.set(tr_text(saved_bridge_quality))
            if "trim_shortcut_preset" in data:
                p_name = str(data["trim_shortcut_preset"]).strip()
                if p_name in ALL_PRESET_NAMES:
                    self.trim_shortcut_preset = p_name
            if isinstance(data.get("trim_custom_shortcuts"), dict):
                merged = dict(SHORTCUT_PRESETS[PRESET_DAVINCI])
                for k, v in data["trim_custom_shortcuts"].items():
                    if isinstance(k, str) and isinstance(v, str) and v.strip():
                        merged[k] = v.strip()
                self.trim_custom_shortcuts = merged

        _load_field("paths_and_modes", _load_paths_and_modes)

        def _load_vod_metadata() -> None:
            if isinstance(data.get("vod_groups"), list):
                parsed_groups: List[dict[str, Any]] = []
                for g in data["vod_groups"]:
                    if isinstance(g, dict):
                        gn = str(g.get("name", "")).strip()
                        gp = str(g.get("parent", "")).strip()
                        # 保留空字串代表透明顯色，不再強制填色
                        gc = str(g.get("color", "")).strip()
                        gkw = str(g.get("keywords", "")).strip()
                        if gn:
                            entry_g: dict[str, Any] = {"name": gn, "color": gc, "keywords": gkw}
                            if gp:
                                entry_g["parent"] = gp
                            parsed_groups.append(entry_g)
                if parsed_groups:
                    self.vod_groups = parsed_groups
            if isinstance(data.get("vod_group_map"), dict):
                self.vod_group_map = {
                    str(k): str(v).strip()
                    for k, v in data["vod_group_map"].items()
                    if str(k).strip() and str(v).strip()
                }
            if isinstance(data.get("external_vod_records"), dict):
                loaded_external: dict[str, dict[str, Any]] = {}
                for raw_key, raw_record in data["external_vod_records"].items():
                    key = str(raw_key).strip()
                    if (
                        not key.startswith("ext_")
                        or Path(key).name != key
                        or key in (".", "..")
                        or not isinstance(raw_record, dict)
                    ):
                        continue
                    video_path = str(raw_record.get("video_path") or "").strip()
                    if not video_path:
                        continue
                    try:
                        added_at = float(raw_record.get("added_at") or time.time())
                    except (TypeError, ValueError):
                        added_at = time.time()
                    loaded_external[key] = {
                        "video_path": video_path,
                        "custom_title": str(raw_record.get("custom_title") or Path(video_path).stem),
                        "custom_uploader": str(raw_record.get("custom_uploader") or ""),
                        "note": str(raw_record.get("note") or ""),
                        "added_at": added_at,
                        "stream_key": str(raw_record.get("stream_key") or ""),
                        "source_url": str(raw_record.get("source_url") or ""),
                        "segments": normalize_vod_segments(raw_record.get("segments")),
                    }
                self.external_vod_records = loaded_external
            if isinstance(data.get("vod_library_overrides"), dict):
                self.vod_library_overrides = {
                    str(key): {
                        "custom_title": str(value.get("custom_title") or ""),
                        "custom_uploader": str(value.get("custom_uploader") or ""),
                        "note": str(value.get("note") or ""),
                    }
                    for key, value in data["vod_library_overrides"].items()
                    if str(key).strip() and isinstance(value, dict)
                }
            if isinstance(data.get("vod_tags_map"), dict):
                parsed_tags: dict[str, dict[str, List[str]]] = {}
                for k, v in data["vod_tags_map"].items():
                    if str(k).strip() and isinstance(v, dict):
                        raw_st = v.get("streamers")
                        raw_tg = v.get("tags")
                        st_list = [str(x).strip() for x in raw_st if str(x).strip()] if isinstance(raw_st, list) else []
                        tg_list = [str(x).strip() for x in raw_tg if str(x).strip()] if isinstance(raw_tg, list) else []
                        parsed_tags[str(k)] = {"streamers": st_list, "tags": tg_list}
                self.vod_tags_map = parsed_tags
            if isinstance(data.get("custom_game_tags"), list):
                loaded_gt = [str(x).strip() for x in data["custom_game_tags"] if str(x).strip()]
                if loaded_gt:
                    self.custom_game_tags = loaded_gt

        _load_field("vod_metadata", _load_vod_metadata)

        def _load_grouping_and_srt() -> None:
            if "auto_group_enabled" in data:
                self.auto_group_enabled_var.set(bool(data["auto_group_enabled"]))
            if str(data.get("auto_group_priority") or "") in AUTO_GROUP_PRIORITY_KEY_TO_LABEL:
                self.auto_group_priority_var.set(str(data["auto_group_priority"]))
            if "auto_group_create_streamer" in data:
                self.auto_group_create_streamer_var.set(bool(data["auto_group_create_streamer"]))
            if "auto_group_streamer_root" in data and str(data["auto_group_streamer_root"]).strip():
                self.auto_group_streamer_root_var.set(str(data["auto_group_streamer_root"]).strip())
            if "skip_download_confirm" in data:
                self.skip_download_confirm_var.set(bool(data["skip_download_confirm"]))
            if "prefer_streamlink_twitch" in data and hasattr(self, "prefer_streamlink_twitch_var"):
                self.prefer_streamlink_twitch_var.set(bool(data["prefer_streamlink_twitch"]))
            if "youtube_sponsorblock" in data and hasattr(self, "youtube_sponsorblock_var"):
                self.youtube_sponsorblock_var.set(bool(data["youtube_sponsorblock"]))
            if "auto_check_updates" in data and hasattr(self, "auto_check_updates_var"):
                self.auto_check_updates_var.set(bool(data["auto_check_updates"]))
            if "max_concurrent_live_records" in data:
                self.MAX_CONCURRENT_LIVE_RECORDS = clamp_max_concurrent_live_records(
                    data.get("max_concurrent_live_records"), default=3
                )
            if "skipped_update_version" in data:
                self.skipped_update_version = str(data.get("skipped_update_version") or "").strip()
            if "last_update_check_ts" in data:
                try:
                    self.last_update_check_ts = max(0.0, float(data.get("last_update_check_ts") or 0.0))
                except (TypeError, ValueError):
                    self.last_update_check_ts = 0.0
            if "streamer_memory_enabled" in data:
                self.streamer_memory_enabled_var.set(bool(data["streamer_memory_enabled"]))
            if "srt_engine" in data and str(data["srt_engine"]) in ENGINE_KEY_TO_LABEL:
                self.srt_engine_lbl_var.set(ENGINE_KEY_TO_LABEL[str(data["srt_engine"])])
            device = str(data.get("whisper_device") or "auto").lower()
            self.whisper_device_var.set(device if device in ("auto", "cuda", "cpu") else "auto")
            if "tab1_asr_engine" in data and str(data["tab1_asr_engine"]) in ENGINE_KEY_TO_LABEL:
                self.tab1_asr_engine_lbl_var.set(ENGINE_KEY_TO_LABEL[str(data["tab1_asr_engine"])])
            self._sync_srt_engine_ui_states()
            if "srt_model" in data and str(data["srt_model"]).strip():
                self.srt_model_var.set(str(data["srt_model"]).strip())
            if "srt_lang" in data and str(data["srt_lang"]) in LANGUAGE_CODE_TO_LABEL:
                self.srt_lang_lbl_var.set(LANGUAGE_CODE_TO_LABEL[str(data["srt_lang"])])
            if isinstance(data.get("srt_output_langs"), list):
                saved_set = {str(x) for x in data["srt_output_langs"]}
                for code, var in self.srt_out_lang_vars.items():
                    var.set(code in saved_set)
            elif "srt_target_lang" in data and str(data["srt_target_lang"]) in self.srt_out_lang_vars:
                t_old = str(data["srt_target_lang"])
                for code, var in self.srt_out_lang_vars.items():
                    var.set(code == t_old)
            if "srt_ggml_model" in data:
                self.srt_ggml_model_var.set(str(data["srt_ggml_model"] or ""))
            if "srt_ggml_cli" in data:
                saved_cli = str(data["srt_ggml_cli"] or "")
                # 若舊設定指向內建 CPU 版 whisper-cli.exe 且新版 DirectCompute GPU 版存在，自動無痛升級
                gpu_cli = Path(__file__).resolve().parent / "bin" / "whisper_gpu" / "main.exe"
                if saved_cli.lower().endswith("\\bin\\whisper-cli.exe") and gpu_cli.is_file():
                    saved_cli = str(gpu_cli)
                self.srt_ggml_cli_var.set(saved_cli)
            if "srt_same_dir" in data:
                self.srt_same_dir_var.set(bool(data["srt_same_dir"]))
                self._srt_toggle_out_dir_state()
            if "srt_out_dir" in data and str(data["srt_out_dir"]).strip():
                self.srt_out_dir_var.set(_resolve_portable_dir(str(data["srt_out_dir"]), "clips"))
            if "srt_use_glossary" in data:
                self.srt_use_glossary_var.set(bool(data["srt_use_glossary"]))
            if "srt_ai_proofread" in data:
                self.srt_ai_proofread_var.set(bool(data["srt_ai_proofread"]))
            if "srt_disable_vad" in data and hasattr(self, "srt_disable_vad_var"):
                self.srt_disable_vad_var.set(bool(data["srt_disable_vad"]))
            if "srt_diarize_enabled" in data and hasattr(self, "srt_diarize_enabled_var"):
                self.srt_diarize_enabled_var.set(bool(data["srt_diarize_enabled"]))
            if "srt_diarize_speakers" in data:
                spk_v = str(data.get("srt_diarize_speakers") or "2").strip().lower()
                self.srt_diarize_speakers_key = spk_v if spk_v in ("2", "3", "4", "5", "6") else "2"
            if "srt_diarize_output_mode" in data:
                out_v = str(data.get("srt_diarize_output_mode") or "merged").strip().lower()
                if out_v in ("merged", "split", "both"):
                    self.srt_diarize_output_mode_key = out_v
            if hasattr(self, "_refresh_srt_diarize_choices"):
                self._refresh_srt_diarize_choices()
            if hasattr(self, "_sync_srt_diarize_ui_state"):
                self._sync_srt_diarize_ui_state()

        _load_field("grouping_and_srt", _load_grouping_and_srt)

        _set_int_field("ai_chunk_size", self.ai_chunk_size_var, min_val=1, max_val=30)
        _set_int_field("ai_timeout_sec", self.ai_timeout_sec_var, min_val=20, max_val=300)

        def _load_ui_and_sheet() -> None:
            if "song_lyrics_fallback" in data:
                self.song_lyrics_fallback_var.set(bool(data["song_lyrics_fallback"]))
            if "auto_sync_models_on_startup" in data:
                self.auto_sync_models_on_startup_var.set(bool(data["auto_sync_models_on_startup"]))
            if "accurate_cut" in data and hasattr(self, "accurate_cut_var"):
                self.accurate_cut_var.set(bool(data["accurate_cut"]))
            if "local_only_privacy" in data:
                _loc_priv = bool(data["local_only_privacy"])
                self.local_only_privacy_var.set(_loc_priv)
                os.environ["VTCLIP_LOCAL_ONLY_PRIVACY"] = "1" if _loc_priv else "0"
            if "ui_theme" in data:
                self.ui_theme_var.set(resolve_theme_name(str(data["ui_theme"])))
            if "ui_language" in data and str(data.get("ui_language") or "").strip():
                _lang_c = normalize_language_code(str(data["ui_language"]))
                set_language(_lang_c)
                self.ui_language_var.set(UI_LANGUAGE_LABELS.get(_lang_c, UI_LANGUAGE_LABELS[DEFAULT_LANGUAGE]))
            if "mcp_enabled" in data:
                self.mcp_enabled_var.set(bool(data["mcp_enabled"]))
            if "mcp_allow_pipeline" in data:
                self.mcp_allow_pipeline_var.set(bool(data["mcp_allow_pipeline"]))
            if "mcp_transport" in data and str(data["mcp_transport"]).strip() in ("http", "stdio"):
                self.mcp_transport_var.set(str(data["mcp_transport"]).strip())
            if "mcp_endpoint" in data:
                self.mcp_endpoint_var.set(str(data.get("mcp_endpoint") or "").strip())
            if "sheet_google_url" in data:
                self.sheet_google_url_var.set(str(data.get("sheet_google_url") or "").strip())
            if "sheet_webhook_url" in data:
                self.sheet_webhook_url_var.set(str(data.get("sheet_webhook_url") or "").strip())
            if str(data.get("sheet_exact_policy") or "") in SHEET_EXACT_POLICY_KEY_TO_LABEL:
                self.sheet_exact_policy_var.set(str(data["sheet_exact_policy"]))
            if str(data.get("sheet_approx_policy") or "") in SHEET_APPROX_POLICY_KEY_TO_LABEL:
                self.sheet_approx_policy_var.set(str(data["sheet_approx_policy"]))
            if str(data.get("sheet_invalid_policy") or "") in SHEET_INVALID_POLICY_KEY_TO_LABEL:
                self.sheet_invalid_policy_var.set(str(data["sheet_invalid_policy"]))
            if "glossary_ai_select" in data:
                self.glossary_ai_select_var.set(bool(data["glossary_ai_select"]))
            if isinstance(data.get("whisper_glossary_groups"), list):
                parsed_wg: List[dict[str, Any]] = []
                for g in data["whisper_glossary_groups"]:
                    if isinstance(g, dict) and str(g.get("name", "")).strip():
                        sc = str(g.get("scope", "")).strip()
                        wg_item: dict[str, Any] = {
                            "name": str(g.get("name", "")).strip(),
                            "color": str(g.get("color", "")).strip(),
                            "scope": sc if sc in GLOSSARY_SCOPE_KEY_TO_LABEL else GLOSSARY_SCOPE_DAILY,
                            "match_hint": str(g.get("match_hint", "")).strip(),
                            "enabled": bool(g.get("enabled", True)),
                            "terms": str(g.get("terms", "")).strip(),
                        }
                        gp = str(g.get("parent", "")).strip()
                        if gp:
                            wg_item["parent"] = gp
                        parsed_wg.append(wg_item)
                if parsed_wg:
                    self.whisper_glossary_groups = parsed_wg
            elif str(data.get("whisper_glossary") or "").strip():
                # 相容遷移舊版單欄詞庫至第一個群組
                self.whisper_glossary_groups[0]["terms"] = str(data["whisper_glossary"]).strip()
            self.srt_glossary_group_override = str(data.get("srt_glossary_group_override") or "")
            self._refresh_srt_glossary_choices()
            self._update_auto_group_badge()
            self._update_cloud_cut_btn_label()

        _load_field("ui_and_sheet", _load_ui_and_sheet)

        def _load_generic_quality() -> None:
            if "generic_quality" in data:
                saved_gq = to_canonical_zh(str(data["generic_quality"]).strip())
                if saved_gq in GENERIC_QUALITY_MAP:
                    self.generic_quality_var.set(tr_text(saved_gq))

        _load_field("generic_quality", _load_generic_quality)

        _set_float_field("multiplier", self.multiplier_var, min_val=0.1)
        _set_int_field("top_k", self.top_k_var, min_val=1)
        _set_int_field("merge_gap", self.merge_gap_var, min_val=0)
        _set_int_field("before_sec", self.before_sec_var, min_val=0)
        _set_int_field("after_sec", self.after_sec_var, min_val=0)
        _set_float_field("offset", self.offset_var)
        _set_float_field("padding", self.padding_var, min_val=0.0)

        def _load_llm_and_preset() -> None:
            if "model" in data:
                self.model_var.set(str(data["model"]))
            if "llm_provider" in data:
                prov = str(data["llm_provider"]).strip()
                if prov in (LLM_PROVIDER_GEMINI, LLM_PROVIDER_OPENAI):
                    self.llm_provider_var.set(prov)
            if "llm_base_url" in data:
                burl = str(data["llm_base_url"]).strip()
                if burl:
                    self.llm_base_url_var.set(burl)
            if isinstance(data.get("discovered_gemini_models"), list):
                self._discovered_gemini_models = [str(m).strip() for m in data["discovered_gemini_models"] if str(m).strip()]
            if isinstance(data.get("discovered_openai_models"), list):
                self._discovered_openai_models = [str(m).strip() for m in data["discovered_openai_models"] if str(m).strip()]
            if "preset" in data:
                saved_p = to_canonical_zh(str(data["preset"]).strip())
                if saved_p == BATCH_PRESET_AUTO or saved_p in PRESETS:
                    self.preset_var.set(tr_text(saved_p))
            # 拆歌模式啟動時一律預設上鎖防誤觸（不恢復上次未關的拆歌狀態）
            self._lock_song_split_mode(silent=True)
            if "cookies_browser" in data:
                saved_b = str(data["cookies_browser"]).strip().lower()
                self.cookies_browser_var.set(YT_LOGIN_BROWSER_TO_LABEL.get(saved_b, "chrome（專屬登入，免裝其他瀏覽器）"))

        _load_field("llm_and_preset", _load_llm_and_preset)

        def _load_batch_queue() -> None:
            if isinstance(data.get("batch_queue"), list):
                loaded_jobs: List[BatchJob] = []
                for item in data["batch_queue"]:
                    if isinstance(item, dict) and str(item.get("url", "")).strip():
                        status = str(item.get("status", "待處理"))
                        if status == "執行中":
                            status = "待處理"
                        loaded_jobs.append(
                            BatchJob(
                                url=str(item["url"]).strip(),
                                status=status,
                                preset=to_canonical_zh(str(item.get("preset", BATCH_PRESET_AUTO)).strip()) or BATCH_PRESET_AUTO,
                                song_mode=to_canonical_zh(str(item.get("song_mode", BATCH_PRESET_CURRENT)).strip()) or BATCH_PRESET_CURRENT,
                                title=str(item.get("title", "")),
                                clip_count=_safe_parse_int(item.get("clip_count", 0), 0, min_val=0),
                                note=str(item.get("note", "")),
                            )
                        )
                self.batch_jobs = loaded_jobs

        _load_field("batch_queue", _load_batch_queue)

        if hasattr(self, "vocal_sep_tab") and self.vocal_sep_tab is not None:
            _load_field("vocal_sep", lambda: self.vocal_sep_tab.apply_settings(data))

        if bad_fields:
            self.log(tr_log(f"[警告] 設定檔部分欄位格式異常已略過（保留預設值）：{', '.join(bad_fields)}"))
        self.log(tr_log(f"[設定] 已自動載入上次儲存的參數（{CONFIG_PATH.name}）。"))

    def _schedule_save_config(self, delay_ms: int = 300) -> None:
        """防抖自動持久化：合併快速連續變動為單次寫入，並於關閉或啟動任務前立即 flush。"""
        if getattr(self, "_shutdown_started", False):
            return
        pending = getattr(self, "_save_config_job", None)
        if pending is not None:
            try:
                self.after_cancel(pending)
            except Exception:
                pass
            self._save_config_job = None
        try:
            self._save_config_job = self.after(max(1, int(delay_ms)), self._flush_scheduled_save_config)
        except Exception:
            self._save_config_job = None

    def _flush_scheduled_save_config(self) -> None:
        self._save_config_job = None
        if getattr(self, "_shutdown_started", False):
            return
        try:
            if hasattr(self, "winfo_exists") and not self.winfo_exists():
                return
        except Exception:
            return
        self._save_config()

    def _cancel_scheduled_save_config(self, *, flush: bool = False) -> None:
        pending = getattr(self, "_save_config_job", None)
        self._save_config_job = None
        if pending is not None:
            try:
                self.after_cancel(pending)
            except Exception:
                pass
            if flush:
                self._save_config()

    def _save_config(self) -> None:
        pending = getattr(self, "_save_config_job", None)
        if pending is not None:
            self._save_config_job = None
            try:
                self.after_cancel(pending)
            except Exception:
                pass
        if hasattr(self, "srt_glossary_cb"):
            self._refresh_srt_glossary_choices()
        try:
            data = {
                "background_run": bool(self.background_run_var.get()),
                "bridge_stream_mode": self.bridge_stream_mode_var.get().strip() or "full_analyze",
                "bridge_video_quality": to_canonical_zh(self.bridge_video_quality_var.get().strip()) or "最高畫質 MP4（預設）",
                "bridge_enabled": bool(self.bridge_enabled_var.get()),
                "bridge_port": _safe_get_tk_int(self.bridge_port_var, DEFAULT_BRIDGE_PORT, min_val=1024, max_val=65535),
                "bridge_token": self.bridge_token_var.get().strip(),
                "bridge_pending_markers": {
                    key: list(markers) for key, markers in self.bridge_pending_markers.items()
                },
                "out_dir": self.out_dir_var.get().strip(),
                "generic_out_dir": self.generic_out_dir_var.get().strip(),
                "media_out_dir": self.media_out_dir_var.get().strip(),
                "media_webp_auto": to_canonical_zh(self.media_webp_auto_var.get().strip()) if hasattr(self, "media_webp_auto_var") else "自動轉為 PNG",
                "generic_quality": to_canonical_zh(self.generic_quality_var.get().strip()),
                "cloud_cut_mode": bool(self.cloud_cut_mode_var.get()),
                "live_from_start": bool(self.live_from_start_var.get()),
                "trim_shortcut_preset": self.trim_shortcut_preset,
                "trim_custom_shortcuts": dict(self.trim_custom_shortcuts),
                "vod_groups": list(self.vod_groups),
                "vod_group_map": dict(self.vod_group_map),
                "external_vod_records": {
                    key: dict(record) for key, record in self.external_vod_records.items()
                },
                "vod_library_overrides": {
                    key: dict(record) for key, record in self.vod_library_overrides.items()
                },
                "vod_tags_map": dict(self.vod_tags_map),
                "custom_game_tags": list(self.custom_game_tags),
                "auto_group_enabled": bool(self.auto_group_enabled_var.get()),
                "auto_group_priority": self.auto_group_priority_var.get().strip() or "uploader_first",
                "auto_group_create_streamer": bool(self.auto_group_create_streamer_var.get()),
                "auto_group_streamer_root": self.auto_group_streamer_root_var.get().strip() or "主播",
                "skip_download_confirm": bool(self.skip_download_confirm_var.get()),
                "prefer_streamlink_twitch": (
                    bool(self.prefer_streamlink_twitch_var.get())
                    if getattr(self, "prefer_streamlink_twitch_var", None) is not None
                    else True
                ),
                "youtube_sponsorblock": (
                    bool(self.youtube_sponsorblock_var.get())
                    if getattr(self, "youtube_sponsorblock_var", None) is not None
                    else False
                ),
                "auto_check_updates": (
                    bool(self.auto_check_updates_var.get())
                    if getattr(self, "auto_check_updates_var", None) is not None
                    else True
                ),
                "max_concurrent_live_records": clamp_max_concurrent_live_records(
                    getattr(self, "MAX_CONCURRENT_LIVE_RECORDS", 3), default=3
                ),
                "skipped_update_version": str(getattr(self, "skipped_update_version", "") or "").strip(),
                "last_update_check_ts": float(getattr(self, "last_update_check_ts", 0.0) or 0.0),
                "streamer_memory_enabled": bool(self.streamer_memory_enabled_var.get()),
                "srt_engine": _resolve_asr_engine_key(self.srt_engine_lbl_var.get()),
                "tab1_asr_engine": _resolve_asr_engine_key(self.tab1_asr_engine_lbl_var.get()),
                "whisper_device": (
                    getattr(self, "whisper_device_var", None).get()
                    if getattr(self, "whisper_device_var", None) is not None
                    and getattr(self, "whisper_device_var", None).get() in ("auto", "cuda", "cpu")
                    else "auto"
                ),
                "cuda_runtime_prompt_dismissed": bool(getattr(self, "cuda_runtime_prompt_dismissed", False)),
                "env_check_dismissed": bool(getattr(self, "env_check_dismissed", False)),
                "srt_model": self.srt_model_var.get().strip(),
                "srt_lang": LANGUAGE_LABEL_TO_CODE.get(to_canonical_zh(self.srt_lang_lbl_var.get()), ""),
                "srt_output_langs": [c for c, v in self.srt_out_lang_vars.items() if bool(v.get())],
                "srt_ggml_model": self.srt_ggml_model_var.get().strip(),
                "srt_ggml_cli": self.srt_ggml_cli_var.get().strip(),
                "srt_same_dir": bool(self.srt_same_dir_var.get()),
                "srt_out_dir": self.srt_out_dir_var.get().strip(),
                "srt_use_glossary": bool(self.srt_use_glossary_var.get()),
                "srt_glossary_group_override": getattr(self, "srt_glossary_group_override", ""),
                "srt_ai_proofread": bool(self.srt_ai_proofread_var.get()),
                "srt_disable_vad": (
                    bool(self.srt_disable_vad_var.get())
                    if getattr(self, "srt_disable_vad_var", None) is not None
                    else False
                ),
                "srt_diarize_enabled": (
                    bool(self.srt_diarize_enabled_var.get())
                    if getattr(self, "srt_diarize_enabled_var", None) is not None
                    else False
                ),
                "srt_diarize_speakers": (
                    str(getattr(self, "srt_diarize_speakers_key", "2") or "2").strip().lower()
                    if str(getattr(self, "srt_diarize_speakers_key", "2") or "2").strip().lower() in ("2", "3", "4", "5", "6")
                    else "2"
                ),
                "srt_diarize_output_mode": str(getattr(self, "srt_diarize_output_mode_key", "merged") or "merged").strip().lower(),
                "ai_chunk_size": _safe_get_tk_int(self.ai_chunk_size_var, 5, min_val=1, max_val=30),
                "ai_timeout_sec": _safe_get_tk_int(self.ai_timeout_sec_var, 90, min_val=20, max_val=300),
                "song_lyrics_fallback": bool(self.song_lyrics_fallback_var.get()),
                "auto_sync_models_on_startup": bool(self.auto_sync_models_on_startup_var.get()),
                "accurate_cut": bool(self.accurate_cut_var.get()) if hasattr(self, "accurate_cut_var") else False,
                "local_only_privacy": bool(self.local_only_privacy_var.get()),
                "ui_theme": resolve_theme_name(to_canonical_zh(self.ui_theme_var.get())),
                "ui_language": getattr(self, "_pending_ui_language", None) or get_language(),
                "mcp_enabled": bool(self.mcp_enabled_var.get()),
                "mcp_allow_pipeline": (
                    bool(self.mcp_allow_pipeline_var.get())
                    if getattr(self, "mcp_allow_pipeline_var", None) is not None
                    else False
                ),
                "mcp_transport": self.mcp_transport_var.get().strip() or "http",
                "mcp_endpoint": self.mcp_endpoint_var.get().strip(),
                "sheet_google_url": self.sheet_google_url_var.get().strip(),
                "sheet_webhook_url": self.sheet_webhook_url_var.get().strip(),
                "sheet_exact_policy": self.sheet_exact_policy_var.get().strip() or "only_specified",
                "sheet_approx_policy": self.sheet_approx_policy_var.get().strip() or "ai_around_only",
                "sheet_invalid_policy": self.sheet_invalid_policy_var.get().strip() or "ai_full",
                "glossary_ai_select": bool(self.glossary_ai_select_var.get()),
                "whisper_glossary_groups": list(self.whisper_glossary_groups),
                "multiplier": _safe_get_tk_float(self.multiplier_var, 2.5, min_val=0.1),
                "top_k": _safe_get_tk_int(self.top_k_var, 8, min_val=1),
                "merge_gap": _safe_get_tk_int(self.merge_gap_var, 90, min_val=0),
                "before_sec": _safe_get_tk_int(self.before_sec_var, 210, min_val=0),
                "after_sec": _safe_get_tk_int(self.after_sec_var, 45, min_val=0),
                "offset": _safe_get_tk_float(self.offset_var, 0.0),
                "padding": _safe_get_tk_float(self.padding_var, 3.0, min_val=0.0),
                "model": self.model_var.get().strip(),
                "llm_provider": self.llm_provider_var.get().strip() or LLM_PROVIDER_GEMINI,
                "llm_base_url": self.llm_base_url_var.get().strip() or DEFAULT_OPENAI_BASE_URL,
                "discovered_gemini_models": self._discovered_gemini_models,
                "discovered_openai_models": self._discovered_openai_models,
                "preset": to_canonical_zh(self.preset_var.get().strip()) or BATCH_PRESET_AUTO,
                "song_split_mode": (
                    to_canonical_zh(self.song_split_mode_var.get().strip())
                    if to_canonical_zh(self.song_split_mode_var.get().strip()) in SONG_SPLIT_MODES
                    else "一般精華（不拆歌）"
                ),
                "cookies_browser": self._get_selected_browser(),
                "batch_queue": [
                    {
                        "url": j.url,
                        "status": j.status,
                        "preset": j.preset,
                        "song_mode": getattr(j, "song_mode", BATCH_PRESET_CURRENT) or BATCH_PRESET_CURRENT,
                        "title": j.title,
                        "clip_count": j.clip_count,
                        "note": j.note,
                    }
                    for j in self.batch_jobs
                ],
            }
            if hasattr(self, "vocal_sep_tab") and self.vocal_sep_tab is not None:
                data.update(self.vocal_sep_tab.export_settings())
            _atomic_write_text(CONFIG_PATH, json.dumps(data, ensure_ascii=False, indent=2))
        except Exception as exc:
            try:
                self.log(tr_log(f"[警告] 儲存設定檔失敗（{CONFIG_PATH.name}）：{exc}"))
            except Exception:
                pass

    def _load_transcript_cache(self) -> None:
        if not TRANSCRIPT_CACHE_PATH.is_file():
            return
        try:
            data = json.loads(TRANSCRIPT_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.transcript_cache = data
                self.log(tr_log(f"[快取] 已載入 {len(self.transcript_cache)} 筆本機 Whisper 逐字稿快取。"))
        except Exception as exc:
            self.log(tr_log(f"[警告] 讀取逐字稿快取失敗：{exc}"))

    def _save_transcript_cache(self) -> None:
        try:
            if len(self.transcript_cache) > TRANSCRIPT_CACHE_MAX_ENTRIES:
                # 只保留最近寫入的 TRANSCRIPT_CACHE_MAX_ENTRIES 筆，避免快取檔無限膨脹
                recent_keys = list(self.transcript_cache.keys())[-TRANSCRIPT_CACHE_MAX_ENTRIES:]
                self.transcript_cache = {k: self.transcript_cache[k] for k in recent_keys}
            _atomic_write_text(
                TRANSCRIPT_CACHE_PATH,
                json.dumps(self.transcript_cache, ensure_ascii=False, indent=2),
            )
        except Exception as exc:
            try:
                self.log(tr_log(f"[警告] 儲存逐字稿快取失敗（{TRANSCRIPT_CACHE_PATH.name}）：{exc}"))
            except Exception:
                pass

    def _refresh_model_choices(self) -> None:
        prov = self.llm_provider_var.get().strip() or LLM_PROVIDER_GEMINI
        if prov == LLM_PROVIDER_OPENAI:
            choices = self._discovered_openai_models if self._discovered_openai_models else OPENAI_MODEL_CHOICES
        else:
            choices = self._discovered_gemini_models if self._discovered_gemini_models else GEMINI_MODEL_CHOICES
        self.model_cb.configure(values=choices)

    def _ensure_video_duration_async(self, video_path: Optional[Path]) -> None:
        """背景偵測目前直播影片總時長，完成後自動重繪整場熱點總覽條"""
        self._cached_video_duration = None
        if not video_path or not video_path.is_file():
            return
        target = video_path

        def _probe() -> None:
            dur = get_video_duration(target)
            if dur and dur > 0:
                self._cached_video_duration = dur
                try:
                    self.after(0, self._redraw_overview_timeline)
                except (tk.TclError, RuntimeError):
                    pass

        self._run_in_thread(_probe)

    def _set_preview_media_source(self, media_path: Path) -> None:
        """載入影片或純音訊並立即更新試剪、切片按鈕狀態。"""
        self.video_var.set(str(media_path))
        self._ensure_video_duration_async(media_path)
        self._sync_ui_button_states()

    def _get_overview_total_sec(self) -> float:
        max_clip = max((float(c.end_time) for c in self.clips), default=0.0)
        max_cluster = max((float(c.end_sec) for c in self.clusters), default=0.0)
        max_hm = max((float(seg.get("end_time", 0.0)) for seg in (self._current_heatmap or [])), default=0.0)
        max_chat_curve = max((float(seg.get("end_time", 0.0)) for seg in (getattr(self, "_chat_preview_curve", None) or [])), default=0.0)
        base = max(max_clip, max_cluster, max_hm, max_chat_curve)
        if self._cached_video_duration and self._cached_video_duration > 0:
            return max(float(self._cached_video_duration), base)
        return max(base * 1.02, 60.0) if base > 0 else 0.0

    def _get_overview_heat_at(self, rel_sec: float) -> Optional[float]:
        """查詢目前載入的熱力圖或彈幕密度曲線在指定片內秒數的熱度值（0.0..1.0）。"""
        curve = self._current_heatmap or getattr(self, "_chat_preview_curve", None) or []
        if not curve:
            return None
        for seg in curve:
            st = float(seg.get("start_time", 0.0))
            et = float(seg.get("end_time", st))
            if st <= rel_sec <= et:
                return max(0.0, min(1.0, float(seg.get("value", 0.0))))
        return None

    def _load_overview_preview_curve_async(
        self,
        video_path: Optional[Path] = None,
        chat_path: Optional[Path] = None,
        info_path: Optional[Path] = None,
    ) -> None:
        """載入素材時立即嘗試載入 YouTube 熱力圖或背景快速解析彈幕曲線並繪製到總覽條。"""
        self._overview_curve_gen = int(getattr(self, "_overview_curve_gen", 0)) + 1
        cur_gen = self._overview_curve_gen
        self._chat_preview_curve = []

        # 讀取 .info.json 的 _range_offset_sec 與 duration 作為即時基準
        probe_candidates: List[Path] = []
        if info_path is not None and info_path.is_file():
            probe_candidates.append(info_path)
        if video_path is not None and video_path.is_file():
            probe_candidates.append(video_path)
        if chat_path is not None and chat_path.is_file():
            probe_candidates.append(chat_path)

        offset_sec = 0.0
        info_dur: Optional[float] = None
        for cand in probe_candidates:
            info_f: Optional[Path] = None
            if cand.name.endswith(".info.json") and cand.is_file():
                info_f = cand
            elif cand.is_file():
                same_stem = cand.with_suffix(".info.json")
                if same_stem.is_file():
                    info_f = same_stem
                else:
                    found_infos = sorted(cand.parent.glob("*.info.json"))
                    if found_infos:
                        info_f = found_infos[0]
            if info_f is not None and info_f.is_file():
                offset_sec = read_video_range_offset_sec(info_f)
                try:
                    info_d = json.loads(info_f.read_text(encoding="utf-8", errors="ignore"))
                    if isinstance(info_d, dict) and info_d.get("duration"):
                        d_val = float(info_d["duration"])
                        if d_val > 0:
                            info_dur = d_val
                except Exception:
                    pass
                break
        self._range_offset_sec = offset_sec
        if info_dur and (not self._cached_video_duration or self._cached_video_duration <= 0):
            self._cached_video_duration = info_dur

        # 1. 優先直接載入 YouTube 熱力圖（同步、極快）
        loaded_hm: List[dict[str, float]] = []
        for cand in probe_candidates:
            loaded_hm = load_youtube_heatmap(cand)
            if loaded_hm:
                break
        if loaded_hm:
            self._current_heatmap = loaded_hm
            self._redraw_overview_timeline()
            return

        # 若無 YouTube 熱力圖，清空舊熱力圖避免殘留
        self._current_heatmap = []
        self._redraw_overview_timeline()

        # 2. 若有彈幕檔，於背景執行緒快速計算彈幕密度預覽曲線
        if chat_path is not None and chat_path.is_file():
            target_chat = Path(chat_path)
            dur_hint = self._cached_video_duration

            def _parse_chat_curve() -> None:
                curve = build_chat_density_curve(target_chat, bins=120, total_duration_hint=dur_hint)
                if not curve:
                    return

                def _apply_curve() -> None:
                    if int(getattr(self, "_overview_curve_gen", 0)) != cur_gen:
                        return
                    if self._current_heatmap:
                        return
                    self._chat_preview_curve = curve
                    self._redraw_overview_timeline()

                try:
                    self.after(0, _apply_curve)
                except (tk.TclError, RuntimeError):
                    pass

            self._run_in_thread(_parse_chat_curve)

    def _reset_overview_info(self) -> None:
        total_sec = self._get_overview_total_sec()
        dur_str = format_seconds(int(total_sec)) if total_sec > 0 else "--:--:--"
        if self.clips:
            sel_cnt = sum(1 for c in self.clips if c.selected)
            self.overview_info_var.set(
                t("overview.info_clips_ready", dur=dur_str, count=len(self.clips), selected=sel_cnt)
            )
        elif self.clusters:
            self.overview_info_var.set(
                t("overview.info_clusters_ready", dur=dur_str, count=len(self.clusters))
            )
        elif self._current_heatmap or getattr(self, "_chat_preview_curve", None):
            self.overview_info_var.set(
                t("overview.info_curve_ready", dur=dur_str)
            )
        else:
            self.overview_info_var.set(t("overview.info_empty"))

    def _redraw_overview_timeline(self) -> None:
        if not hasattr(self, "overview_canvas") or not self.overview_canvas.winfo_exists():
            return
        c = self.overview_canvas
        c.delete("all")
        self._timeline_rects.clear()
        w = max(200, c.winfo_width())
        h = max(28, c.winfo_height())
        pad_x = 8
        bar_w = max(10, w - pad_x * 2)
        total_sec = self._get_overview_total_sec()
        self._reset_overview_info()

        # 繪製底線
        c.create_line(pad_x, h - 10, w - pad_x, h - 10, fill="#3c3c3c", width=1)
        if total_sec <= 0:
            return

        # 優先順序：YouTube「最多人重播」金色熱力圖 → 彈幕快速預覽青藍曲線 → Step 1 熱點分布曲線
        chat_curve = getattr(self, "_chat_preview_curve", None) or []
        if self._current_heatmap:
            base_y = h - 12
            max_hm_h = max(6.0, float(h - 16))
            pts: List[float] = [pad_x, base_y]
            for seg in self._current_heatmap:
                mid_t = (seg["start_time"] + seg["end_time"]) * 0.5
                if mid_t < 0 or mid_t > total_sec:
                    continue
                px = pad_x + (mid_t / total_sec) * bar_w
                py = base_y - max(0.0, min(1.0, seg["value"])) * max_hm_h
                pts.extend([px, py])
            pts.extend([w - pad_x, base_y])
            if len(pts) >= 8:
                c.create_polygon(*pts, fill="#3d3422", outline="#a88b4a", width=1)
        elif chat_curve:
            base_y = h - 12
            max_hm_h = max(6.0, float(h - 16))
            pts = [pad_x, base_y]
            for seg in chat_curve:
                mid_t = (seg["start_time"] + seg["end_time"]) * 0.5
                if mid_t < 0 or mid_t > total_sec:
                    continue
                px = pad_x + (mid_t / total_sec) * bar_w
                py = base_y - max(0.0, min(1.0, seg["value"])) * max_hm_h
                pts.extend([px, py])
            pts.extend([w - pad_x, base_y])
            if len(pts) >= 8:
                c.create_polygon(*pts, fill="#1b3440", outline="#38bdf8", width=1)
        elif self.clusters:
            base_y = h - 12
            max_hm_h = max(6.0, float(h - 16))
            max_cnt = max((float(getattr(cl, "peak_count", 1) or 1) for cl in self.clusters), default=1.0)
            max_cnt = max(1.0, max_cnt)
            bins = 120
            bin_vals = [0.0] * bins
            for cl in self.clusters:
                mid_t = (float(cl.start_sec) + float(cl.end_sec)) * 0.5
                b_idx = int(max(0, min(bins - 1, (mid_t / total_sec) * bins)))
                val = min(1.0, float(getattr(cl, "peak_count", 1) or 1) / max_cnt)
                if val > bin_vals[b_idx]:
                    bin_vals[b_idx] = val
                # 稍微向左右平滑擴散，呈現波浪質感
                for off, decay in ((-1, 0.45), (1, 0.45)):
                    nb = b_idx + off
                    if 0 <= nb < bins:
                        bin_vals[nb] = max(bin_vals[nb], val * decay)
            pts = [pad_x, base_y]
            for bi, bv in enumerate(bin_vals):
                px = pad_x + ((bi + 0.5) / bins) * bar_w
                py = base_y - bv * max_hm_h
                pts.extend([px, py])
            pts.extend([w - pad_x, base_y])
            if len(pts) >= 8:
                c.create_polygon(*pts, fill="#1b3440", outline="#38bdf8", width=1)

        # 繪製每小時（或半小時）時間刻度（含 _range_offset_sec 顯示偏移）
        offset_sec = max(0.0, float(getattr(self, "_range_offset_sec", 0.0) or 0.0))
        step = 3600 if total_sec >= 5400 else (1800 if total_sec >= 1800 else 600)
        t_tick = 0
        while t_tick <= total_sec:
            x = pad_x + (t_tick / total_sec) * bar_w
            c.create_line(x, h - 12, x, h - 7, fill="#666")
            disp_t = int(round(t_tick + offset_sec))
            lbl = f"{disp_t // 3600}h" if (step == 3600 and disp_t % 3600 == 0) else format_seconds(disp_t)[:5]
            anchor = "w" if t_tick == 0 else ("e" if x > w - 34 else "center")
            c.create_text(x, h - 1, text=lbl, fill="#888", font=("Consolas", 7), anchor=f"s{anchor}" if anchor != "center" else "s")
            t_tick += step

        # 若有 clips 畫出精華色塊；否則若只有 clusters 畫出淡藍色熱點分布
        if self.clips:
            for idx, clip in enumerate(self.clips):
                x1 = pad_x + (max(0.0, clip.start_time) / total_sec) * bar_w
                x2 = pad_x + (min(total_sec, max(clip.start_time, clip.end_time)) / total_sec) * bar_w
                if x2 - x1 < 4:
                    x2 = min(w - pad_x, x1 + 4)
                is_fallback = clip.title.startswith(("[保底候選]", "[Fallback]", "[フォールバック候補]", "[대체 후보]"))
                is_hotspot_only = clip.title.startswith(("[純熱點]", "[Hotspot Only]", "[ホットスポットのみ]", "[핫스팟 전용]"))
                if clip.selected:
                    if is_fallback:
                        fill = "#f39c12"
                    elif is_hotspot_only:
                        fill = "#06b6d4"
                    else:
                        fill = "#2ecc71"
                else:
                    fill = "#555555"
                is_cur = (self._selected_clip_idx == idx)
                outline = "#f1c40f" if is_cur else "#111111"
                outline_w = 2 if is_cur else 1
                c.create_rectangle(x1, 4, x2, h - 13, fill=fill, outline=outline, width=outline_w)
                self._timeline_rects.append((x1, x2, idx))
        elif self.clusters:
            for cl in self.clusters:
                x1 = pad_x + (max(0.0, float(cl.start_sec)) / total_sec) * bar_w
                x2 = pad_x + (min(total_sec, float(cl.end_sec)) / total_sec) * bar_w
                if x2 - x1 < 4:
                    x2 = min(w - pad_x, x1 + 4)
                c.create_rectangle(x1, 6, x2, h - 13, fill="#3498db", outline="#1a5276", width=1)

    def _hit_test_overview(self, x: float) -> Optional[int]:
        for x1, x2, idx in reversed(self._timeline_rects):
            if (x1 - 2) <= x <= (x2 + 2):
                return idx
        return None

    def _has_overview_preview_source(self) -> tuple[bool, Optional[Path], Optional[Path], str]:
        """檢查目前是否具備可供總覽條開啟試聽預覽的媒體來源：(has_local_video, video_path, audio_path, vod_url)。"""
        video_str = self.video_var.get().strip() if hasattr(self, "video_var") else ""
        media_path = Path(video_str) if video_str else Path()
        _video_exts = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".ts", ".flv", ".avi", ".mpg", ".mpeg", ".m2ts"}
        _audio_exts = {".mp3", ".m4a", ".wav", ".opus", ".m4b", ".aac", ".flac"}
        has_local_video = bool(media_path.is_file() and media_path.suffix.lower() in _video_exts)
        has_local_audio = bool(media_path.is_file() and media_path.suffix.lower() in _audio_exts)
        vod_url = self._resolve_current_vod_url()
        return (
            has_local_video,
            media_path if has_local_video else None,
            media_path if has_local_audio else None,
            vod_url,
        )

    def _commit_overview_candidate(self, clip: HighlightClip) -> int:
        """總覽條點擊／拖曳預覽確認（按套用）後才寫入候選清單，並套用既有去重防呆。"""
        dup_idx = ClipperApp._find_duplicate_in_candidates(self.clips, clip)
        self._push_clip_undo()
        if dup_idx is None:
            self.clips.append(clip)
            dup_idx = len(self.clips) - 1
            msg = t(
                "overview.added_candidate_log",
                start=format_seconds(int(clip.start_time)),
                end=format_seconds(int(clip.end_time)),
                title=clip.title,
            )
        else:
            old = self.clips[dup_idx]
            old.start_time, old.end_time = clip.start_time, clip.end_time
            old.peak_sec = clip.peak_sec
            old.manual_trimmed = True
            msg = t("overview.duplicate_candidate_log")
        self._selected_clip_idx = dup_idx
        self._refresh_clip_tree()
        if hasattr(self, "clip_tree") and self.clip_tree.winfo_exists():
            self.clip_tree.selection_set(str(dup_idx))
            self.clip_tree.see(str(dup_idx))
            self._on_clip_select()
        self._redraw_overview_timeline()
        self._save_clips_draft()
        self._sync_ui_button_states()
        self.log(msg)
        return dup_idx

    def _open_overview_selection_preview(
        self,
        start_sec: float,
        end_sec: float,
        center_sec: float,
        *,
        is_drag: bool = False,
    ) -> bool:
        """以總覽條點擊／拖曳產生的暫存區間開啟試聽預覽；按套用才加入候選清單，取消不新增。"""
        if end_sec <= start_sec:
            return False
        has_local_video, video_path, audio_path, vod_url = self._has_overview_preview_source()
        if not has_local_video and not vod_url and audio_path is None:
            self.log(t("overview.preview_unavailable_log"))
            return False

        tag = t("overview.manual_clip_tag")
        reason = t("overview.manual_clip_reason_drag") if is_drag else t("overview.manual_clip_reason_click")
        pending_clip = HighlightClip(
            is_highlight=True,
            start_time=float(start_sec),
            end_time=float(end_sec),
            title=f"{tag} {format_seconds(int(max(0.0, center_sec)))}",
            reason=reason,
            peak_sec=int(round(max(0.0, center_sec))),
            selected=True,
            manual_trimmed=True,
        )
        if has_local_video and video_path is not None:
            return bool(
                self.open_local_trim_preview(
                    len(self.clips),
                    video_path,
                    prefer_qt=True,
                    initial_playhead_sec=center_sec,
                    clip_override=pending_clip,
                    on_apply=self._commit_overview_candidate,
                )
            )
        if vod_url:
            self._open_cloud_clip_trim_dialog(
                len(self.clips),
                vod_url,
                open_browser_now=True,
                pending_clip=pending_clip,
                on_apply=self._commit_overview_candidate,
            )
            return True
        if audio_path is not None:
            return bool(
                self.open_local_trim_preview(
                    len(self.clips),
                    audio_path,
                    prefer_qt=True,
                    initial_playhead_sec=center_sec,
                    clip_override=pending_clip,
                    on_apply=self._commit_overview_candidate,
                )
            )
        return False

    def _clear_overview_drag_visuals(self) -> None:
        if hasattr(self, "overview_canvas") and self.overview_canvas.winfo_exists():
            self.overview_canvas.delete("overview_drag_sel")

    def _on_overview_press(self, event: tk.Event) -> None:
        total_sec = self._get_overview_total_sec()
        if total_sec <= 0:
            self._overview_drag_state = None
            return
        self._overview_drag_state = {
            "start_x": float(event.x),
            "cur_x": float(event.x),
            "dragging": False,
            "hit_idx": self._hit_test_overview(event.x),
        }

    def _on_overview_drag(self, event: tk.Event) -> None:
        state = getattr(self, "_overview_drag_state", None)
        if not state:
            return
        total_sec = self._get_overview_total_sec()
        if total_sec <= 0 or not hasattr(self, "overview_canvas") or not self.overview_canvas.winfo_exists():
            return
        cur_x = float(event.x)
        state["cur_x"] = cur_x
        if abs(cur_x - float(state["start_x"])) < 6.0:
            return
        state["dragging"] = True
        c = self.overview_canvas
        w = max(200, c.winfo_width())
        h = max(28, c.winfo_height())
        pad_x = 8.0
        x1 = max(pad_x, min(float(w) - pad_x, min(float(state["start_x"]), cur_x)))
        x2 = max(pad_x, min(float(w) - pad_x, max(float(state["start_x"]), cur_x)))
        c.delete("overview_drag_sel")
        c.create_rectangle(
            x1, 2, x2, h - 11,
            fill="#38bdf8",
            stipple="gray25",
            outline="#facc15",
            width=2,
            tags="overview_drag_sel",
        )
        offset_sec = max(0.0, float(getattr(self, "_range_offset_sec", 0.0) or 0.0))
        s_rel, e_rel = build_overview_drag_range(
            x1, x2, float(w), total_sec, pad_x=pad_x, min_duration_sec=3.0, range_offset_sec=0.0, apply_offset=False
        )
        s_disp = s_rel + offset_sec
        e_disp = e_rel + offset_sec
        self.overview_info_var.set(
            t(
                "overview.drag_hint",
                start=format_seconds(int(s_disp)),
                end=format_seconds(int(e_disp)),
                sec=max(1, int(round(e_rel - s_rel))),
            )
        )

    def _on_overview_release(self, event: tk.Event) -> None:
        ClipperApp._clear_overview_drag_visuals(self)
        if getattr(self, "_overview_skip_next_release", False):
            self._overview_skip_next_release = False
            self._overview_drag_state = None
            return
        state = getattr(self, "_overview_drag_state", None)
        self._overview_drag_state = None
        if not state:
            return
        total_sec = self._get_overview_total_sec()
        if total_sec <= 0 or not hasattr(self, "overview_canvas") or not self.overview_canvas.winfo_exists():
            return
        w = max(200, self.overview_canvas.winfo_width())
        pad_x = 8.0
        start_x = float(state["start_x"])
        end_x = float(event.x)
        offset_sec = max(0.0, float(getattr(self, "_range_offset_sec", 0.0) or 0.0))
        has_local_video, _vp, audio_path, _vod_url = self._has_overview_preview_source()
        apply_offset = (not has_local_video) and (audio_path is None) and (offset_sec > 0.0)

        if state.get("dragging") and abs(end_x - start_x) >= 6.0:
            s_sec, e_sec = build_overview_drag_range(
                start_x,
                end_x,
                float(w),
                total_sec,
                pad_x=pad_x,
                min_duration_sec=3.0,
                range_offset_sec=offset_sec,
                apply_offset=apply_offset,
            )
            self._reset_overview_info()
            self._open_overview_selection_preview(s_sec, e_sec, (s_sec + e_sec) * 0.5, is_drag=True)
            return

        hit_idx = state.get("hit_idx")
        if hit_idx is not None and (0 <= hit_idx < len(self.clips)):
            self.clip_tree.selection_set(str(hit_idx))
            self.clip_tree.see(str(hit_idx))
            self._on_clip_select()
            return

        rel_sec, abs_sec = overview_x_to_sec(end_x, float(w), total_sec, pad_x=pad_x, range_offset_sec=offset_sec)
        before_sec = _safe_get_tk_float(getattr(self, "before_sec_var", None), 40.0, min_val=0.0)
        after_sec = _safe_get_tk_float(getattr(self, "after_sec_var", None), 30.0, min_val=0.0)
        s_sec, e_sec = build_overview_click_range(
            rel_sec,
            before_sec,
            after_sec,
            total_sec,
            min_duration_sec=3.0,
            range_offset_sec=offset_sec,
            apply_offset=apply_offset,
        )
        center = abs_sec if apply_offset else rel_sec
        self._open_overview_selection_preview(s_sec, e_sec, center, is_drag=False)

    def _on_overview_click(self, event: tk.Event) -> None:
        """向後相容既有呼叫入口：定位候選列。"""
        idx = self._hit_test_overview(event.x)
        if idx is None or not (0 <= idx < len(self.clips)):
            return
        self.clip_tree.selection_set(str(idx))
        self.clip_tree.see(str(idx))
        self._on_clip_select()

    def _on_overview_double_click(self, event: tk.Event) -> None:
        self._clear_overview_drag_visuals()
        self._overview_drag_state = None
        self._overview_skip_next_release = True
        idx = self._hit_test_overview(event.x)
        if idx is not None and (0 <= idx < len(self.clips)):
            self.clip_tree.selection_set(str(idx))
            self._on_clip_select()
            self.open_trim_dialog()
            return
        total_sec = self._get_overview_total_sec()
        if total_sec <= 0 or not hasattr(self, "overview_canvas") or not self.overview_canvas.winfo_exists():
            return
        w = max(200, self.overview_canvas.winfo_width())
        offset_sec = max(0.0, float(getattr(self, "_range_offset_sec", 0.0) or 0.0))
        has_local_video, _vp, audio_path, _vod_url = self._has_overview_preview_source()
        apply_offset = (not has_local_video) and (audio_path is None) and (offset_sec > 0.0)
        rel_sec, abs_sec = overview_x_to_sec(float(event.x), float(w), total_sec, pad_x=8.0, range_offset_sec=offset_sec)
        before_sec = _safe_get_tk_float(getattr(self, "before_sec_var", None), 40.0, min_val=0.0)
        after_sec = _safe_get_tk_float(getattr(self, "after_sec_var", None), 30.0, min_val=0.0)
        s_sec, e_sec = build_overview_click_range(
            rel_sec,
            before_sec,
            after_sec,
            total_sec,
            min_duration_sec=3.0,
            range_offset_sec=offset_sec,
            apply_offset=apply_offset,
        )
        center = abs_sec if apply_offset else rel_sec
        self._open_overview_selection_preview(s_sec, e_sec, center, is_drag=False)

    def _on_overview_hover(self, event: tk.Event) -> None:
        state = getattr(self, "_overview_drag_state", None)
        if state and state.get("dragging"):
            return
        idx = self._hit_test_overview(event.x)
        if idx is not None and (0 <= idx < len(self.clips)):
            clip = self.clips[idx]
            state_lbl = "已勾選" if clip.selected else "未勾選"
            self.overview_info_var.set(
                f"#{idx + 1:02d} [{state_lbl}] {format_seconds(int(clip.start_time))} ~ {format_seconds(int(clip.end_time))}｜{clip.title}"
            )
            return
        total_sec = self._get_overview_total_sec()
        if total_sec > 0 and hasattr(self, "overview_canvas") and self.overview_canvas.winfo_exists():
            w = max(200, self.overview_canvas.winfo_width())
            offset_sec = max(0.0, float(getattr(self, "_range_offset_sec", 0.0) or 0.0))
            rel_sec, abs_sec = overview_x_to_sec(float(event.x), float(w), total_sec, pad_x=8.0, range_offset_sec=offset_sec)
            heat = self._get_overview_heat_at(rel_sec)
            disp_str = format_seconds(int(abs_sec))
            if heat is not None:
                self.overview_info_var.set(
                    t("overview.hover_time_heat_hint", time=disp_str, pct=int(round(heat * 100.0)))
                )
            else:
                self.overview_info_var.set(t("overview.hover_time_hint", time=disp_str))
            return
        self._reset_overview_info()

    def _on_overview_leave(self, _event: tk.Event) -> None:
        state = getattr(self, "_overview_drag_state", None)
        if state and state.get("dragging"):
            return
        self._reset_overview_info()

    def _resolve_active_sheet_state_target(
        self,
    ) -> tuple[Path, Optional[dict[str, Any]], Optional[dict[str, Any]], Path]:
        """依 sheet_profiles.json 解析目前作用中表單設定檔與狀態檔路徑。"""
        base_dir = Path(__file__).resolve().parent
        default_state_path = base_dir / "sheet_batch_state.json"
        profiles_path = base_dir / "sheet_profiles.json"
        pdata = load_sheet_profiles(profiles_path)
        profiles = list(pdata.get("profiles") or [])
        active_id = str(pdata.get("active_id") or "").strip()
        active_prof: Optional[dict[str, Any]] = None
        if profiles:
            for prof in profiles:
                if str(prof.get("id") or "").strip() == active_id:
                    active_prof = prof
                    break
            if active_prof is None:
                active_prof = profiles[0]
        state_path = default_state_path
        if active_prof is not None:
            raw_sp = str(active_prof.get("state_path") or "").strip()
            if raw_sp:
                cand = Path(raw_sp)
                state_path = cand if cand.is_absolute() else (base_dir / cand)
        return state_path, (pdata if active_prof is not None else None), active_prof, profiles_path

    def _auto_sync_clips_to_sheet(self) -> None:
        """主畫面修改精華後自動同步至表格視窗（若未開啟表格視窗則依 sheet_profiles.json 更新作用中表單）"""
        if not self.clips:
            return
        if self._sheet_window and self._sheet_window.winfo_exists():
            if not self._sheet_window._running:
                self._sheet_window.auto_sync_from_main(silent=True)
            return

        state_path, pdata, active_prof, profiles_path = self._resolve_active_sheet_state_target()
        rows: List[SheetTaskRow] = []
        if active_prof is not None and not str(active_prof.get("state_path") or "").strip():
            raw_rows = active_prof.get("rows") if isinstance(active_prof.get("rows"), list) else []
            rows = [
                SheetTaskRow.from_dict(item)
                for item in raw_rows
                if isinstance(item, dict) and item.get("url")
            ]
        if not rows:
            rows = load_sheet_state(state_path)
        if not rows:
            return
        main_url = (self._current_vod_url or self.url_var.get() or "").strip()
        main_vid = extract_video_id(main_url) if main_url else ""
        main_title = sanitize_download_title(self.vod_title_var.get().strip()).lower()
        target_row: Optional[SheetTaskRow] = None
        for r in rows:
            if r.mode == "已登記精華":
                continue
            if main_vid and extract_video_id(r.url) == main_vid:
                target_row = r
                break
        if target_row is None and main_title:
            for r in rows:
                if r.mode == "已登記精華":
                    continue
                rt = sanitize_download_title(r.title).lower() if r.title else ""
                if rt and (rt == main_title or rt in main_title or main_title in rt):
                    target_row = r
                    break
        if target_row is None:
            return
        selected_clips = [c for c in self.clips if c.selected]
        if not selected_clips:
            return
        new_range = "\n".join(
            f"{format_seconds(int(c.start_time))}-{format_seconds(int(c.end_time))} {c.title}".strip()
            for c in selected_clips
        )
        if (target_row.time_range or "").strip() == new_range.strip():
            return
        target_row.time_range = new_range
        target_row.dirty = True
        target_row.status = "已修改(待回寫)"
        target_row.summary = f"已自動同步主畫面 {len(selected_clips)} 支修改後精華（待回寫試算表）"
        out_dir = self._get_target_clip_dir()
        if out_dir.is_dir():
            target_row.output_file = str(out_dir)
        save_sheet_state(rows, state_path)
        if pdata is not None and active_prof is not None:
            active_prof["rows"] = [r.to_dict() for r in rows]
            save_sheet_profiles(pdata, profiles_path)

    def _refresh_clip_tree(self, sync_sheet: bool = True, save_draft: bool = True) -> None:
        for item in self.clip_tree.get_children():
            self.clip_tree.delete(item)
        default_streamers, _ = self.get_vod_meta_tags(
            self._current_vod_folder,
            title=self.vod_title_var.get().strip(),
            uploader=self._current_vod_uploader,
        )
        for idx, clip in enumerate(self.clips):
            dur = max(0, int(clip.end_time - clip.start_time))
            is_song = getattr(clip, "clip_type", "talk") == "song"
            if is_song:
                summary = format_clip_summary(clip)
                disp_title = format_song_display_title(clip)
            else:
                summary = format_clip_summary(clip)
                disp_title = clip.title
            eff_cast = clip.streamers if clip.streamers else default_streamers
            cast_txt = "、".join(eff_cast) if eff_cast else "—"
            self.clip_tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(
                    f"{idx + 1:02d}",
                    format_seconds(int(clip.start_time)),
                    format_seconds(int(clip.end_time)),
                    f"{dur}s",
                    cast_txt,
                    disp_title,
                    summary,
                ),
                tags=("song",) if is_song else (),
            )
        self._redraw_overview_timeline()
        self._sync_ui_button_states()
        if save_draft:
            self._save_clips_draft()
        if sync_sheet:
            self._auto_sync_clips_to_sheet()

    def _get_clips_draft_file(self) -> Path:
        d = Path(__file__).resolve().parent / "cache"
        d.mkdir(parents=True, exist_ok=True)
        return d / "clips_drafts.json"

    def _get_current_draft_key(self) -> str:
        if self._current_vod_folder.strip():
            return self._current_vod_folder.strip()
        v_str = self.video_var.get().strip() if hasattr(self, "video_var") else ""
        if v_str:
            p = Path(v_str)
            if p.parent and p.parent.name and p.parent.name.lower() != "downloads":
                return p.parent.name
            return p.stem
        vt = self.vod_title_var.get().strip() if hasattr(self, "vod_title_var") else ""
        return sanitize_filename(vt) if vt else ""

    @staticmethod
    def _normalized_keyword_text(value: str) -> str:
        return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())

    def _find_duplicate_candidate(self, clip: HighlightClip) -> Optional[int]:
        """以來源命中錨點或近似 IN／OUT 區間尋找既有候選。"""
        return ClipperApp._find_duplicate_in_candidates(self.clips, clip)

    @staticmethod
    def _find_duplicate_in_candidates(candidates: Sequence[HighlightClip], clip: HighlightClip) -> Optional[int]:
        anchor = getattr(clip, "keyword_anchor", None)
        text = ClipperApp._normalized_keyword_text(getattr(clip, "keyword_text", ""))
        for idx, existing in enumerate(candidates):
            old_anchor = getattr(existing, "keyword_anchor", None)
            old_text = ClipperApp._normalized_keyword_text(getattr(existing, "keyword_text", ""))
            same_hit = (anchor is not None and old_anchor is not None and
                        abs(float(anchor) - float(old_anchor)) <= 1.0 and text and text == old_text)
            same_range = (abs(float(existing.start_time) - float(clip.start_time)) <= 1.0 and
                          abs(float(existing.end_time) - float(clip.end_time)) <= 1.0)
            if same_hit or same_range:
                return idx
        return None

    def _activate_keyword_hit_context(self, hit: SearchHit) -> None:
        """切到搜尋命中所屬直播前先保存舊草稿，再還原目標場次草稿。"""
        target_path = hit.video_path if hit.video_path and hit.video_path.is_file() else None
        if target_path:
            target_key = target_path.stem if target_path.parent.name.lower() == "downloads" else target_path.parent.name
        else:
            target_key = sanitize_filename(hit.vod_title or "")
        if not target_key:
            target_key = sanitize_filename(hit.vod_url or "搜尋結果")
        current_key = self._get_current_draft_key()
        if current_key.casefold() != target_key.casefold():
            self._save_clips_draft()
            if target_path:
                self.video_var.set(str(target_path))
                self._auto_fill_companion_assets(target_path)
            else:
                self.video_var.set("")
                self.chat_var.set("")
                self.sub_var.set("")
            self._current_vod_folder = target_key
            self.vod_title_var.set(hit.vod_title or target_key)
            self.clips = self._load_clips_draft_for_key(target_key)
            self._selected_clip_idx = 0 if self.clips else None
            self._refresh_clip_tree(sync_sheet=False, save_draft=False)
        elif target_path and self.video_var.get().strip() != str(target_path):
            self.video_var.set(str(target_path))
            self._auto_fill_companion_assets(target_path)
        if hit.vod_url:
            self._current_vod_url = hit.vod_url
            self.url_var.set(hit.vod_url)
            video_exts = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".ts", ".flv", ".avi", ".mpg", ".mpeg", ".m2ts"}
            use_cloud = not (target_path and target_path.suffix.lower() in video_exts)
            self._cloud_cut_active = use_cloud
            self.cloud_cut_mode_var.set(use_cloud)

    def _commit_keyword_candidate(self, clip: HighlightClip, preferred_idx: Optional[int] = None) -> int:
        """確認搜尋預覽後才加入或原地更新候選，並立即保存草稿。"""
        dup_idx = preferred_idx if preferred_idx is not None and 0 <= preferred_idx < len(self.clips) else ClipperApp._find_duplicate_in_candidates(self.clips, clip)
        self._push_clip_undo()
        if dup_idx is None:
            self.clips.append(clip)
            dup_idx = len(self.clips) - 1
            message = "[關鍵字搜尋] 已將預覽片段加入候選精華清單。"
        else:
            old = self.clips[dup_idx]
            old.start_time, old.end_time = clip.start_time, clip.end_time
            old.title, old.reason = clip.title, clip.reason
            old.peak_sec = clip.peak_sec
            old.manual_trimmed = True
            old.keyword_anchor = getattr(clip, "keyword_anchor", None)
            old.keyword_text = getattr(clip, "keyword_text", "")
            message = "[關鍵字搜尋] " + t("keyword_search.duplicate_notice")
        self._selected_clip_idx = dup_idx
        self._refresh_clip_tree()
        self.clip_tree.selection_set(str(dup_idx))
        self._on_clip_select()
        self._save_clips_draft()
        self.log(tr_log(message))
        return dup_idx

    def _load_clips_drafts_store(self) -> dict[str, Any]:
        p = self._get_clips_draft_file()
        if not p.is_file():
            return {"last_vod_key": "", "drafts": {}}
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, dict) and isinstance(data.get("drafts"), dict):
                return data
        except Exception as exc:
            self.log(tr_log(f"[警告] 讀取候選精華草稿失敗（{p.name}）：{exc}"))
            try:
                corrupt_bak = p.with_suffix(p.suffix + ".corrupt")
                shutil.copy2(p, corrupt_bak)
                self.log(tr_log(f"[警告] 已將損毀的草稿檔備份至：{corrupt_bak}"))
            except Exception:
                pass
        return {"last_vod_key": "", "drafts": {}}

    def _save_clips_drafts_store(self, store: dict[str, Any]) -> None:
        """以原子寫入保存候選精華草稿庫（cache/clips_drafts.json）。"""
        _atomic_write_text(
            self._get_clips_draft_file(),
            json.dumps(store, ensure_ascii=False, indent=2),
        )

    def _clear_last_clips_draft_pointer(self) -> None:
        """清除啟動時自動還原的草稿指標，但保留各場草稿內容。"""
        try:
            store = self._load_clips_drafts_store()
            if str(store.get("last_vod_key") or "").strip():
                store["last_vod_key"] = ""
                self._save_clips_drafts_store(store)
        except Exception as exc:
            self.log(tr_log(f"[警告] 清除上次候選精華還原狀態失敗：{exc}"))

    def _save_clips_draft(self) -> None:
        """自動將目前候選精華清單存為本機草稿（未切片重開也能直接還原，免重跑 AI）"""
        if getattr(self, "_restoring_draft", False):
            return
        key = self._get_current_draft_key()
        if not key:
            return
        cur_lang = get_language()
        lang_key = f"{key}::{cur_lang}" if cur_lang != DEFAULT_LANGUAGE else key
        try:
            store = self._load_clips_drafts_store()
            drafts: dict[str, Any] = store.get("drafts") or {}
            if self.clips:
                drafts[lang_key] = {
                    "updated_at": time.time(),
                    "ui_language": cur_lang,
                    "vod_title": self.vod_title_var.get().strip(),
                    "vod_folder": self._current_vod_folder.strip() or key,
                    "video_path": self.video_var.get().strip(),
                    "chat_path": self.chat_var.get().strip(),
                    "sub_path": self.sub_var.get().strip(),
                    "vod_url": self._current_vod_url.strip(),
                    "clips": [clip_to_draft_dict(c) for c in self.clips],
                }
                store["last_vod_key"] = lang_key
                # 保留最近 50 場直播草稿，避免檔案無限膨脹
                if len(drafts) > 50:
                    ranked = sorted(
                        drafts.items(),
                        key=lambda kv: float((kv[1] or {}).get("updated_at", 0.0)),
                        reverse=True,
                    )
                    drafts = dict(ranked[:50])
            else:
                drafts.pop(lang_key, None)
                if store.get("last_vod_key") == lang_key:
                    store["last_vod_key"] = ""
            store["drafts"] = drafts
            self._save_clips_drafts_store(store)
        except Exception as exc:
            self.log(tr_log(f"[警告] 儲存候選精華草稿失敗：{exc}"))

    def _load_clips_draft_for_key(self, vod_key: str) -> List[HighlightClip]:
        k = (vod_key or "").strip()
        if not k:
            return []
        cur_lang = get_language()
        lang_key = f"{k}::{cur_lang}" if cur_lang != DEFAULT_LANGUAGE else k
        store = self._load_clips_drafts_store()
        drafts = store.get("drafts") or {}
        item = drafts.get(lang_key)
        if not isinstance(item, dict) and cur_lang == DEFAULT_LANGUAGE:
            item = drafts.get(k)
        if not isinstance(item, dict):
            return []
        # 若草稿有記錄語系且與目前語系不符，不混用不同語系的舊草稿
        draft_lang = str(item.get("ui_language") or DEFAULT_LANGUAGE).strip()
        if draft_lang and draft_lang != cur_lang:
            return []
        out: List[HighlightClip] = []
        for raw_c in item.get("clips") or []:
            c = clip_from_draft_dict(raw_c)
            if c is not None:
                out.append(c)
        return out

    def _restore_last_clips_draft_async(self) -> None:
        """背景讀取上次未切片草稿並檢查本機檔案存在性，完成後透過 after(0, ...) 安全回填。"""
        if getattr(self, "_shutdown_started", False):
            return
        gen = int(getattr(self, "_draft_restore_generation", 0))
        cur_lang = get_language()

        def _bg() -> None:
            if getattr(self, "_shutdown_started", False):
                return
            store = self._load_clips_drafts_store()
            last_key = str(store.get("last_vod_key") or "").strip()
            if not last_key:
                return
            item = (store.get("drafts") or {}).get(last_key)
            if not isinstance(item, dict):
                return
            v_str = str(item.get("video_path") or "").strip()
            if v_str and not Path(v_str).exists():
                store["last_vod_key"] = ""
                try:
                    self._save_clips_drafts_store(store)
                except Exception as exc:
                    self.after(0, lambda e=exc: self.log(tr_log(f"[警告] 更新候選精華草稿失敗：{e}")))
                return
            missing_companion = False
            for field_name in ("chat_path", "sub_path"):
                companion = str(item.get(field_name) or "").strip()
                if companion and not Path(companion).is_file():
                    item[field_name] = ""
                    missing_companion = True
            if missing_companion:
                try:
                    self._save_clips_drafts_store(store)
                except Exception as exc:
                    self.after(0, lambda e=exc: self.log(tr_log(f"[警告] 更新候選精華草稿失敗：{e}")))
            draft_lang = str(item.get("ui_language") or DEFAULT_LANGUAGE).strip()
            if draft_lang and draft_lang != cur_lang:
                return
            restored: List[HighlightClip] = []
            pruned_deleted = 0
            for raw_c in item.get("clips") or []:
                raw_src = str(raw_c.get("source_clip_path") or "").strip() if isinstance(raw_c, dict) else ""
                if raw_src and not Path(raw_src).is_file():
                    pruned_deleted += 1
                    continue
                c = clip_from_draft_dict(raw_c)
                if c is None:
                    continue
                if c.source_clip_path is not None and not c.source_clip_path.is_file():
                    pruned_deleted += 1
                    continue
                restored.append(c)
            if not restored:
                if pruned_deleted > 0:
                    store.get("drafts", {}).pop(last_key, None)
                    if store.get("last_vod_key") == last_key:
                        store["last_vod_key"] = ""
                    try:
                        self._save_clips_drafts_store(store)
                    except Exception as exc:
                        self.after(0, lambda e=exc: self.log(tr_log(f"[警告] 更新候選精華草稿失敗：{e}")))
                return
            c_str = str(item.get("chat_path") or "").strip()
            s_str = str(item.get("sub_path") or "").strip()
            vod_url = str(item.get("vod_url") or "").strip()
            has_v = bool(v_str and Path(v_str).is_file())
            has_c = bool(c_str and Path(c_str).is_file())
            has_s = bool(s_str and Path(s_str).is_file())
            if not (has_v or has_c or has_s or vod_url):
                return
            payload = {
                "last_key": last_key,
                "item": dict(item),
                "restored": restored,
                "v_str": v_str,
                "c_str": c_str,
                "s_str": s_str,
                "vod_url": vod_url,
                "has_v": has_v,
                "has_c": has_c,
                "has_s": has_s,
            }

            def _apply_restored(pl: dict[str, Any] = payload) -> None:
                if getattr(self, "_shutdown_started", False):
                    return
                # 防競態保護：若使用者已清空素材、切換場次或已有新影片／候選，捨棄舊還原結果
                if int(getattr(self, "_draft_restore_generation", 0)) != gen:
                    return
                if self.clips or self.video_var.get().strip() or self._current_vod_url.strip():
                    return
                self._restoring_draft = True
                try:
                    if pl["has_v"]:
                        self.video_var.set(pl["v_str"])
                        self._auto_fill_companion_assets(Path(pl["v_str"]))
                    else:
                        self.video_var.set("")
                        self.chat_var.set(pl["c_str"] if pl["has_c"] else "")
                        self.sub_var.set(pl["s_str"] if pl["has_s"] else "")
                        self.vod_title_var.set(str(pl["item"].get("vod_title") or pl["last_key"]))
                        self._update_asset_status_label()
                    self._current_vod_folder = str(pl["item"].get("vod_folder") or pl["last_key"])
                    if pl["vod_url"]:
                        self._current_vod_url = pl["vod_url"]
                        self.url_var.set(pl["vod_url"])
                    self.clips = pl["restored"]
                    self._selected_clip_idx = 0
                    self._refresh_clip_tree(sync_sheet=False)
                    if self.clip_tree.exists("0"):
                        self.clip_tree.selection_set("0")
                        self._on_clip_select()
                    title_disp = (self.vod_title_var.get().strip() or pl["last_key"])[:40]
                    self.log(tr_log(f"[草稿還原] 已自動還原上次未切片的 {len(pl['restored'])} 支候選精華（「{title_disp}」），無需重跑 AI！"))
                    restored_bridge_url = self._current_vod_url.strip() or self.url_var.get().strip()
                    if restored_bridge_url:
                        self.after_idle(lambda url=restored_bridge_url: self._maybe_offer_bridge_markers(url))
                finally:
                    self._restoring_draft = False

            try:
                self.after(0, _apply_restored)
            except (tk.TclError, RuntimeError):
                pass

        self._run_in_thread(_bg)

    def _restore_last_clips_draft(self) -> None:
        """啟動程式時，若上次離開前有尚未清空的候選精華草稿，自動還原至主畫面（免重跑 AI）"""
        store = self._load_clips_drafts_store()
        last_key = str(store.get("last_vod_key") or "").strip()
        if not last_key:
            return
        item = (store.get("drafts") or {}).get(last_key)
        if not isinstance(item, dict):
            return
        # 原片路徑是本機檔案識別依據。檔案已刪除時不以舊 URL 或聊天室／字幕伴隨檔
        # 復活舊場畫面；只清啟動指標，讓草稿保留供使用者日後從直播庫重新載入。
        v_str = str(item.get("video_path") or "").strip()
        if v_str and not Path(v_str).exists():
            store["last_vod_key"] = ""
            try:
                self._save_clips_drafts_store(store)
            except Exception as exc:
                self.log(tr_log(f"[警告] 更新候選精華草稿失敗：{exc}"))
            return
        # 僅伴隨檔失效時，清掉該路徑並保留原片及候選草稿。
        missing_companion = False
        for field_name in ("chat_path", "sub_path"):
            companion = str(item.get(field_name) or "").strip()
            if companion and not Path(companion).is_file():
                item[field_name] = ""
                missing_companion = True
        if missing_companion:
            try:
                self._save_clips_drafts_store(store)
            except Exception as exc:
                self.log(tr_log(f"[警告] 更新候選精華草稿失敗：{exc}"))
        # 啟動還原草稿時亦比對目前介面語系，避免載入舊語系殘留標題
        draft_lang = str(item.get("ui_language") or DEFAULT_LANGUAGE).strip()
        if draft_lang and draft_lang != get_language():
            return
        restored: List[HighlightClip] = []
        pruned_deleted = 0
        for raw_c in item.get("clips") or []:
            raw_src = str(raw_c.get("source_clip_path") or "").strip() if isinstance(raw_c, dict) else ""
            if raw_src and not Path(raw_src).is_file():
                pruned_deleted += 1
                continue
            c = clip_from_draft_dict(raw_c)
            if c is None:
                continue
            # 若此切片曾匯出為實體檔，但使用者已在資料夾刪除該 .mp4，則不再還原進清單
            if c.source_clip_path is not None and not c.source_clip_path.is_file():
                pruned_deleted += 1
                continue
            restored.append(c)
        if not restored:
            if pruned_deleted > 0:
                store.get("drafts", {}).pop(last_key, None)
                if store.get("last_vod_key") == last_key:
                    store["last_vod_key"] = ""
                try:
                    self._save_clips_drafts_store(store)
                except Exception as exc:
                    self.log(tr_log(f"[警告] 更新候選精華草稿失敗：{exc}"))
            return

        v_str = str(item.get("video_path") or "").strip()
        c_str = str(item.get("chat_path") or "").strip()
        s_str = str(item.get("sub_path") or "").strip()
        vod_url = str(item.get("vod_url") or "").strip()
        has_v = bool(v_str and Path(v_str).is_file())
        has_c = bool(c_str and Path(c_str).is_file())
        has_s = bool(s_str and Path(s_str).is_file())
        if not (has_v or has_c or has_s or vod_url):
            return

        self._restoring_draft = True
        try:
            if has_v:
                self.video_var.set(v_str)
                self._auto_fill_companion_assets(Path(v_str))
            else:
                self.video_var.set("")
                self.chat_var.set(c_str if has_c else "")
                self.sub_var.set(s_str if has_s else "")
                self.vod_title_var.set(str(item.get("vod_title") or last_key))
                self._update_asset_status_label()
            self._current_vod_folder = str(item.get("vod_folder") or last_key)
            if vod_url:
                self._current_vod_url = vod_url
                self.url_var.set(vod_url)
            self.clips = restored
            self._selected_clip_idx = 0
            self._refresh_clip_tree(sync_sheet=False)
            if self.clip_tree.exists("0"):
                self.clip_tree.selection_set("0")
                self._on_clip_select()
            title_disp = (self.vod_title_var.get().strip() or last_key)[:40]
            self.log(tr_log(f"[草稿還原] 已自動還原上次未切片的 {len(restored)} 支候選精華（「{title_disp}」），無需重跑 AI！"))
        finally:
            self._restoring_draft = False

    def _on_main_focus_in(self, event: tk.Event) -> None:
        """切回主視窗前景時自動同步（900ms 去抖動）：剪輯清單、分頁 1 載入狀態、分頁 4/5 歷史與本機直播庫。"""
        if event.widget is not self or getattr(self, "_shutdown_started", False):
            return
        try:
            if self.state() == "withdrawn":
                return
        except tk.TclError:
            return
        now = time.monotonic()
        if now - self._last_clip_prune_ts < 0.9:
            return
        self._last_clip_prune_ts = now
        self._prune_deleted_exported_clips()
        self._check_loaded_media_existence()
        self._auto_refresh_histories(debounce_sec=0.0)
        lib_win = getattr(self, "_library_window", None)
        if lib_win is not None:
            try:
                if lib_win.winfo_exists() and hasattr(lib_win, "_queue_focus_refresh"):
                    lib_win._queue_focus_refresh()
            except tk.TclError:
                pass

    def _prune_deleted_exported_clips(self) -> int:
        """移除『已切出過實體檔案（source_clip_path 非空）但磁碟上已被刪除』的幽靈切片"""
        if not self.clips:
            return 0
        kept: List[HighlightClip] = []
        removed = 0
        for c in self.clips:
            if c.source_clip_path is not None and not c.source_clip_path.is_file():
                removed += 1
            else:
                kept.append(c)
        if removed <= 0:
            return 0
        self.clips = kept
        if not self.clips:
            self._selected_clip_idx = None
        elif self._selected_clip_idx is None or self._selected_clip_idx >= len(self.clips):
            self._selected_clip_idx = 0
        self._refresh_clip_tree(sync_sheet=False)
        self._redraw_overview_timeline()
        self._sync_ui_button_states()
        self._save_clips_draft()
        self.log(tr_log(f"[自動同步] 偵測到 {removed} 支已切出的 Clip 已於資料夾中被刪除，已自動自精華清單移除。"))
        return removed

    def _on_clip_select(self, _event: object = None) -> None:
        sel = self.clip_tree.selection()
        if not sel:
            self._selected_clip_idx = None
            self._redraw_overview_timeline()
            self._sync_ui_button_states()
            return
        idx = int(sel[0])
        if 0 <= idx < len(self.clips):
            self._selected_clip_idx = idx
            self._redraw_overview_timeline()
        self._sync_ui_button_states()

    def _on_clip_drag_start(self, event: tk.Event) -> None:
        """左鍵按下時記錄拖曳起點（按住 Ctrl 或 Shift 時交由系統原生多選處理）"""
        state = int(getattr(event, "state", 0) or 0)
        # Shift (0x0001) 或 Ctrl (0x0004) 按住時不介入，保留原生多選
        if state & (0x0001 | 0x0004):
            if state & 0x0001:
                self._clip_drag_anchor = None
                return
        region = self.clip_tree.identify("region", event.x, event.y)
        row_id = self.clip_tree.identify_row(event.y)
        if region == "cell" and row_id and row_id.isdigit():
            self._clip_drag_anchor = int(row_id)
            self._clip_drag_start_xy = (event.x_root, event.y_root)
            self._clip_drag_ctrl = bool(state & 0x0004)
        else:
            self._clip_drag_anchor = None

    def _on_clip_drag_motion(self, event: tk.Event) -> Optional[str]:
        """按住左鍵上下拖曳時，連續框選區間內所有 Clip"""
        if self._clip_drag_anchor is None:
            return None
        if abs(event.x_root - self._clip_drag_start_xy[0]) + abs(event.y_root - self._clip_drag_start_xy[1]) < 5:
            return None
        row_id = self.clip_tree.identify_row(event.y)
        if not row_id or not row_id.isdigit():
            return None
        cur_idx = int(row_id)
        lo = min(self._clip_drag_anchor, cur_idx)
        hi = max(self._clip_drag_anchor, cur_idx)
        iids = [str(i) for i in range(lo, hi + 1) if self.clip_tree.exists(str(i))]
        if iids:
            if self._clip_drag_ctrl:
                self.clip_tree.selection_add(iids)
            else:
                self.clip_tree.selection_set(iids)
            self.clip_tree.see(row_id)
        return "break"

    def _on_clip_drag_end(self, _event: tk.Event) -> None:
        self._clip_drag_anchor = None

    def _on_clip_double_click(self, event: Optional[tk.Event] = None) -> None:
        """點兩下候選列直接進入「▶ 試聽與剪裁」"""
        if event is not None:
            row_id = self.clip_tree.identify_row(event.y)
            if not row_id or not row_id.isdigit():
                return
            idx = int(row_id)
            if 0 <= idx < len(self.clips):
                self._selected_clip_idx = idx
                self.clip_tree.selection_set(row_id)
                self._on_clip_select()
        self.open_trim_dialog()

    def _push_clip_undo(self) -> None:
        self._clip_undo_stack.append(copy.deepcopy(self.clips))
        if len(self._clip_undo_stack) > 30:
            self._clip_undo_stack = self._clip_undo_stack[-30:]
        self._clip_redo_stack.clear()

    def _undo_clips(self, _event: Optional[tk.Event] = None) -> Optional[str]:
        focused = self.focus_get()
        if focused is not None and focused.winfo_class() in ("Entry", "TEntry", "Text", "TCombobox"):
            return None
        try:
            sel_id = self.notebook.select()
        except Exception:
            sel_id = ""

        # 分頁 3：復原字幕轉檔清單
        if sel_id == str(getattr(self, "_srt_tab", "")):
            if self._srt_running or not self._srt_undo_stack:
                return None
            self._srt_items = self._srt_undo_stack.pop()
            self._srt_refresh_tree()
            self._srt_log(t("log.undo_srt", steps=len(self._srt_undo_stack)))
            return "break"

        # 分頁 2：復原人聲／背景分離佇列
        if sel_id == str(getattr(self, "vocal_sep_tab", "")):
            if hasattr(self, "vocal_sep_tab") and self.vocal_sep_tab.undo_queue():
                return "break"
            return None

        # 分頁 4：復原全平台下載佇列
        if sel_id == str(getattr(self, "_dl_tab", "")):
            if not self._generic_undo_stack:
                return None
            with self._generic_queue_lock:
                self._generic_tasks = self._generic_undo_stack.pop()
            self._refresh_generic_queue_tree()
            self.log_generic(t("log.undo_generic", steps=len(self._generic_undo_stack)))
            return "break"

        # 分頁 1：復原候選精華清單
        if not self._clip_undo_stack:
            return None
        self._clip_redo_stack.append(copy.deepcopy(self.clips))
        self.clips = self._clip_undo_stack.pop()
        self._selected_clip_idx = 0 if self.clips else None
        self._refresh_clip_tree()
        self._redraw_overview_timeline()
        self.log(t("log.undo_clips", steps=len(self._clip_undo_stack)))
        return "break"

    def _redo_clips(self, _event: Optional[tk.Event] = None) -> Optional[str]:
        focused = self.focus_get()
        if focused is not None and focused.winfo_class() in ("Entry", "TEntry", "Text", "TCombobox"):
            return None
        if not self._clip_redo_stack:
            return None
        self._clip_undo_stack.append(copy.deepcopy(self.clips))
        self.clips = self._clip_redo_stack.pop()
        self._selected_clip_idx = 0 if self.clips else None
        self._refresh_clip_tree()
        self._redraw_overview_timeline()
        self.log(tr_log(f"[重做 Ctrl+Y] 已套用下一個候選清單狀態（剩餘可重做 {len(self._clip_redo_stack)} 步）。"))
        return "break"

    def _get_selected_clip_indices(self) -> List[int]:
        sel = self.clip_tree.selection()
        return [int(i) for i in sel if i.isdigit() and 0 <= int(i) < len(self.clips)]

    def _remove_selected_clips_from_list(self) -> None:
        """從候選精華清單中取消載入／移除所選項目（不會刪除硬碟上的實體檔案）"""
        indices = self._get_selected_clip_indices()
        if not indices:
            return
        self._push_clip_undo()
        for idx in sorted(set(indices), reverse=True):
            removed_c = self.clips.pop(idx)
            self._learn_from_clip_rejected(removed_c)
        self._selected_clip_idx = None
        self._refresh_clip_tree()
        self._redraw_overview_timeline()
        self.log(t("log.clips_removed", count=len(indices)))

    def _clear_candidate_clips(self) -> None:
        """清空目前候選清單但保留硬碟檔案，並提供 Ctrl+Z 復原。"""
        if not self.clips:
            return
        removed = len(self.clips)
        self._push_clip_undo()
        self.clips = []
        self._selected_clip_idx = None
        self._refresh_clip_tree()
        self._redraw_overview_timeline()
        self._sync_ui_button_states()
        self._save_clips_draft()
        self.log(t("log.clips_cleared", count=removed))

    def _clear_loaded_media(self) -> bool:
        """卸載分頁 1 素材與候選畫面；不寫入舊素材草稿、不刪除任何檔案。"""
        if self._step1_running or self._step2_running or self._batch_running or self._vod_cancel_token is not None:
            messagebox.showwarning(tr_log("提示"), t("ui.clear_loaded_media_busy"))
            return False
        # 解除目前草稿綁定後才清空畫面，避免把空清單存回舊影片的草稿。
        self._draft_restore_generation = int(getattr(self, "_draft_restore_generation", 0)) + 1
        self._current_vod_url = ""
        self._current_vod_folder = ""
        self._current_vod_mmdd = ""
        self._range_offset_sec = 0.0
        self._existing_clip_intervals = []
        self._detected_song_clips = []
        self._song_exclude_intervals = []
        self._cached_video_duration = None
        self._current_heatmap = []
        self._chat_preview_curve = []
        self._overview_curve_gen = int(getattr(self, "_overview_curve_gen", 0)) + 1
        self._overview_drag_state = None
        self._overview_skip_next_release = False
        self._timeline_rects = []
        self.url_var.set("")
        self.video_var.set("")
        self.chat_var.set("")
        self.sub_var.set("")
        self.vod_title_var.set("")
        self.asset_status_var.set("")
        self.clips = []
        self.clusters = []
        self._clip_undo_stack.clear()
        self._clip_redo_stack.clear()
        self._selected_clip_idx = None
        # 清空只是卸載畫面；保留 drafts 內每場候選內容，只解除自動還原指標。
        self._clear_last_clips_draft_pointer()
        # config.json 目前不保存分頁 1 素材路徑；仍立即寫回一般設定，避免舊版欄位殘留。
        self._save_config()
        self._refresh_clip_tree(sync_sheet=False, save_draft=False)
        self._redraw_overview_timeline()
        self._reset_overview_info()
        self._sync_ui_button_states()
        notice = t("log.loaded_media_cleared")
        self.status_var.set(notice)
        self.log(notice)
        return True

    def _unload_media_for_deleted_targets(
        self,
        targets: Sequence[Path],
        folder_names: Sequence[str] = (),
    ) -> bool:
        """若分頁 1 目前載入的素材屬於即將刪除的目標，先安全卸載釋放控制碼並避免回寫舊草稿。"""
        norm_targets: List[str] = []
        for tp in targets:
            try:
                norm_targets.append(os.path.normcase(str(Path(tp).resolve())))
            except OSError:
                norm_targets.append(os.path.normcase(str(tp)))
        folder_set = {str(fn).strip() for fn in folder_names if str(fn).strip()}

        def _matches_target(raw_path: str) -> bool:
            s = str(raw_path or "").strip()
            if not s:
                return False
            try:
                np = os.path.normcase(str(Path(s).resolve()))
            except OSError:
                np = os.path.normcase(s)
            return any(np == nt or np.startswith(nt + os.sep) for nt in norm_targets)

        cur_folder = str(getattr(self, "_current_vod_folder", "") or "").strip()
        hit = (
            (cur_folder in folder_set)
            or _matches_target(self.video_var.get() if hasattr(self, "video_var") else "")
            or _matches_target(self.chat_var.get() if hasattr(self, "chat_var") else "")
            or _matches_target(self.sub_var.get() if hasattr(self, "sub_var") else "")
        )
        if not hit:
            return False
        return self._clear_loaded_media()

    def _cleanup_deleted_vod_metadata(
        self,
        folder_names: Sequence[str],
        deleted_paths: Sequence[Path],
        *,
        remove_external: bool = False,
        search_db_path: Optional[Path] = None,
    ) -> dict[str, int]:
        """永久刪除直播後同步清理 config 中繼鍵、cache/clips_drafts.json 對應草稿與 search_index.db 失效索引。"""
        folder_set = {str(fn).strip() for fn in folder_names if str(fn).strip()}
        norm_deleted: List[str] = []
        for dp in deleted_paths:
            try:
                norm_deleted.append(os.path.normcase(str(Path(dp).resolve())))
            except OSError:
                norm_deleted.append(os.path.normcase(str(dp)))

        def _path_is_deleted(raw_p: str) -> bool:
            s = str(raw_p or "").strip()
            if not s:
                return False
            try:
                np = os.path.normcase(str(Path(s).resolve()))
            except OSError:
                np = os.path.normcase(s)
            return any(np == nd or np.startswith(nd + os.sep) for nd in norm_deleted)

        # 1. 清理 config.json 中繼資料鍵
        cfg_changed = False
        for fname in folder_set:
            if hasattr(self, "vod_group_map") and fname in self.vod_group_map:
                self.vod_group_map.pop(fname, None)
                cfg_changed = True
            if hasattr(self, "vod_library_overrides") and fname in self.vod_library_overrides:
                self.vod_library_overrides.pop(fname, None)
                cfg_changed = True
            if hasattr(self, "vod_tags_map") and fname in self.vod_tags_map:
                self.vod_tags_map.pop(fname, None)
                cfg_changed = True
            if remove_external and hasattr(self, "external_vod_records") and fname in self.external_vod_records:
                self.external_vod_records.pop(fname, None)
                cfg_changed = True
        if cfg_changed and hasattr(self, "_save_config"):
            self._save_config()

        # 2. 清理 cache/clips_drafts.json 中對應已刪除場次的草稿（不影響其他場次）
        drafts_removed = 0
        try:
            store = self._load_clips_drafts_store()
            drafts = store.get("drafts")
            if isinstance(drafts, dict) and drafts:
                drop_keys: List[str] = []
                for dk, dv in drafts.items():
                    base_dk = str(dk).split("::", 1)[0].strip()
                    vf = str(dv.get("vod_folder") or "").strip() if isinstance(dv, dict) else ""
                    vp = str(dv.get("video_path") or "").strip() if isinstance(dv, dict) else ""
                    cp = str(dv.get("chat_path") or "").strip() if isinstance(dv, dict) else ""
                    if (
                        (base_dk in folder_set)
                        or (vf in folder_set)
                        or _path_is_deleted(vp)
                        or _path_is_deleted(cp)
                    ):
                        drop_keys.append(dk)
                if drop_keys:
                    for dk in drop_keys:
                        drafts.pop(dk, None)
                        drafts_removed += 1
                    if store.get("last_vod_key") in drop_keys:
                        store["last_vod_key"] = ""
                    store["drafts"] = drafts
                    self._save_clips_drafts_store(store)
        except Exception:
            pass

        # 3. 清理 search_index.db 中已不存在檔案的失效索引列
        index_removed = 0
        try:
            from keyword_search import prune_missing_indexed_files
            index_removed = prune_missing_indexed_files(
                db_path=search_db_path,
                deleted_paths=list(deleted_paths),
            )
        except Exception:
            pass

        return {"drafts_removed": drafts_removed, "index_removed": index_removed}

    def _delete_selected_clip_files(self) -> None:
        """永久刪除所選候選項目對應的已切出 .mp4 實體檔案，並同步從清單移除"""
        indices = self._get_selected_clip_indices()
        if not indices:
            return
        idx_with_files = [
            (self.clips[idx], self.clips[idx].source_clip_path)
            for idx in indices
            if self.clips[idx].source_clip_path and self.clips[idx].source_clip_path.is_file()
        ]
        if not idx_with_files:
            messagebox.showinfo(tr_log("提示"), tr_log("所選項目為尚未切出的候選片段，硬碟上沒有對應實體檔案可刪除；若要清掉請選「從清單移除」。"))
            return
        targets = [p for _i, p in idx_with_files if p is not None]
        deleted_set = {str(p.resolve()).lower() for p in self._action_delete_paths(targets, self.log)}
        if not deleted_set:
            return
        removed_ids = {
            id(clip) for clip, fp in idx_with_files if fp is not None and str(fp.resolve()).lower() in deleted_set
        }
        # 確認視窗開啟期間清單可能已更新，依原物件辨識待移除項目。
        for idx in range(len(self.clips) - 1, -1, -1):
            if id(self.clips[idx]) not in removed_ids:
                continue
            removed_c = self.clips.pop(idx)
            self._learn_from_clip_rejected(removed_c)
        self._selected_clip_idx = None
        self._refresh_clip_tree()
        self._redraw_overview_timeline()

    def _open_selected_clip_folder(self) -> None:
        for idx in self._get_selected_clip_indices():
            fp = self.clips[idx].source_clip_path
            if fp and fp.exists():
                self._action_open_in_folder(fp)
                return
        self._open_current_clip_dir()

    def _get_song_split_flags(self, params_override: Optional[dict[str, Any]] = None) -> tuple[bool, bool]:
        """回傳 (是否拆歌, 是否僅拆歌曲)"""
        p = params_override or {}
        if "split_singing_songs" in p or "songs_only_mode" in p:
            sp = bool(p.get("split_singing_songs", False))
            so = sp and bool(p.get("songs_only_mode", False))
            return sp, so
        if "song_split_mode" in p:
            mode = str(p["song_split_mode"] or "").strip()
        else:
            mode = self.song_split_mode_var.get().strip() if hasattr(self, "song_split_mode_var") else ""
        code = normalize_song_split_code(mode)
        if code == "songs_only":
            return True, True
        if code == "songs_and_chat":
            return True, False
        return False, False

    def _set_selected_clips_type(self, target_type: str) -> None:
        """將選中的候選片段切換為歌回歌曲（song）或一般精華（talk）"""
        indices = self._get_selected_clip_indices()
        if not indices:
            return
        eff_type = "song" if target_type == "song" else "talk"
        for idx in indices:
            c = self.clips[idx]
            c.clip_type = eff_type
            if eff_type == "talk" and c.title.startswith("[歌曲]"):
                c.title = c.title[len("[歌曲]"):].strip() or c.title
        self._refresh_clip_tree()
        try:
            self.clip_tree.selection_set([str(i) for i in indices if 0 <= i < len(self.clips)])
        except Exception:
            pass
        lbl = "歌回歌曲（輸出加 [歌曲] 前綴）" if eff_type == "song" else "一般精華"
        self.log(tr_log(f"[片段類型] 已將 {len(indices)} 個候選片段切換為「{lbl}」。"))

    def _on_clip_tree_right_click(self, event: tk.Event) -> None:
        row = self.clip_tree.identify_row(event.y)
        if not row:
            return
        cur_sel = self.clip_tree.selection()
        if row not in cur_sel:
            self.clip_tree.selection_set(row)
            self._on_clip_select()
            cur_sel = (row,)

        indices = self._get_selected_clip_indices()
        cnt = len(indices)
        suffix = f"（已選 {cnt} 筆）" if cnt > 1 else ""
        file_cnt = sum(
            1 for idx in indices
            if self.clips[idx].source_clip_path and self.clips[idx].source_clip_path.is_file()
        )

        v_str = self.video_var.get().strip()
        has_local_video = bool(v_str and Path(v_str).is_file() and Path(v_str).suffix.lower() in {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".m4v", ".avi", ".mpg", ".mpeg", ".m2ts"})
        has_local_audio = bool(v_str and Path(v_str).is_file() and Path(v_str).suffix.lower() in {".mp3", ".m4a", ".wav", ".opus", ".m4b", ".aac", ".flac"})
        has_local_media = has_local_video or has_local_audio

        menu = tk.Menu(self, tearoff=0)
        menu.add_command(label=tr_text(f"🏷️ 管理標籤{suffix}"), command=self.open_vod_tags_dialog)
        menu.add_command(label=tr_text(f"★ 寫入主播記憶{suffix}"), command=self.save_picked_clips_to_memory)
        all_songs = bool(indices) and all(getattr(self.clips[i], "clip_type", "talk") == "song" for i in indices)
        toggle_lbl = f"💬 改回一般精華{suffix}" if all_songs else f"🎵 標記為歌回歌曲（輸出加 [歌曲] 前綴）{suffix}"
        menu.add_command(
            label=toggle_lbl,
            command=lambda target_type=("talk" if all_songs else "song"): self._set_selected_clips_type(target_type),
        )
        vod_url_avail = self._resolve_current_vod_url()
        if has_local_video:
            menu.add_command(label=tr_text("▶ 試聽與剪裁"), command=self.open_trim_dialog)
            if vod_url_avail:
                menu.add_command(label=tr_text("🌐 在瀏覽器預覽此時間點"), command=self._open_selected_clip_in_browser)
        elif vod_url_avail:
            menu.add_command(label=tr_text("🌐 在瀏覽器預覽並微調 IN / OUT"), command=self.open_trim_dialog)
        elif has_local_audio:
            menu.add_command(label=tr_text("▶ 試聽與剪裁"), command=self.open_trim_dialog)
        else:
            menu.add_command(label=tr_text("▶ 試聽與剪裁（需本機原片或直播網址）"), state="disabled")
        if file_cnt > 0:
            menu.add_command(label=tr_text("📂 開啟切片所在資料夾"), command=self._open_selected_clip_folder)
        menu.add_command(label=tr_text("📂 手動挑選既有 Clip (.mp4) 載入..."), command=self.load_existing_clips_dialog)
        menu.add_separator()
        menu.add_command(label=tr_text(f"從清單移除／取消載入（不刪檔）{suffix}"), command=self._remove_selected_clips_from_list)
        if file_cnt > 0:
            menu.add_command(
                label=tr_text(f"🗑 刪除對應切片檔案（共 {file_cnt} 個檔）"),
                command=self._delete_selected_clip_files,
            )
        else:
            menu.add_command(label=tr_text("🗑 刪除對應切片檔案（尚未切出）"), state="disabled")
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def load_existing_clips_dialog(self) -> None:
        """讓使用者選擇已產出的 Clip (.mp4) 載回候選清單，以時間軸微調並覆蓋舊檔"""
        base_clips = Path(self.out_dir_var.get().strip() or "clips")
        init_dir = self._get_target_clip_dir() if self.video_var.get().strip() else base_clips
        if not init_dir.is_dir():
            init_dir = base_clips if base_clips.is_dir() else Path(__file__).resolve().parent

        files = filedialog.askopenfilenames(
            title="選擇已生成的 Clip (.mp4) 以進行微調覆蓋",
            initialdir=str(init_dir),
            filetypes=[("精華片段 MP4", "*.mp4"), ("所有檔案", "*.*")],
        )
        if not files:
            return

        selected_paths = [Path(f) for f in files]
        # 若尚未載入對應的原片，自動從 downloads/<資料夾名> 尋找原片並配對
        downloads_dir = Path(__file__).resolve().parent / "downloads"
        first_clip = selected_paths[0]
        cur_vid = Path(self.video_var.get().strip()) if self.video_var.get().strip() else None
        matched_vod = find_source_vod_for_clip(first_clip, downloads_dir)
        if matched_vod is not None and (cur_vid is None or cur_vid.parent.name != first_clip.parent.name):
            self.video_var.set(str(matched_vod))
            self._auto_fill_companion_assets(matched_vod)
            self.log(tr_log(f"[載入既有 Clip] 已自動對應原始直播影片：{matched_vod}"))
        elif cur_vid is None or not cur_vid.is_file():
            messagebox.showwarning(
                tr_log("需要原始直播影片"),
                tr_log(f"在 downloads/{first_clip.parent.name}/ 找不到對應的原始直播影片，請先於上方「直播影片 (.mp4)」選擇原片後再試聽與輸出。"),
            )

        loaded = [clip for _, clip in load_clips_from_mp4_batch(selected_paths) if clip is not None]

        if not loaded:
            messagebox.showwarning(tr_log("載入失敗"), tr_log("所選檔案無法解析起訖時間碼（需為 01_(HHMMSS-HHMMSS)標題.mp4 格式）。"))
            return

        # 改為附加（增加）模式：保留原有候選清單，自動略過已在清單中的重複實體檔
        existing_keys: set[str] = set()
        for c in self.clips:
            if c.source_clip_path:
                try:
                    existing_keys.add(str(c.source_clip_path.resolve()).lower())
                except Exception:
                    existing_keys.add(str(c.source_clip_path).lower())

        added_indices: List[int] = []
        skipped_dup = 0
        for clip in loaded:
            key = ""
            if clip.source_clip_path:
                try:
                    key = str(clip.source_clip_path.resolve()).lower()
                except Exception:
                    key = str(clip.source_clip_path).lower()
            if key and key in existing_keys:
                skipped_dup += 1
                continue
            if key:
                existing_keys.add(key)
            self.clips.append(clip)
            added_indices.append(len(self.clips) - 1)

        self._refresh_clip_tree(sync_sheet=False)
        if added_indices:
            self.clip_tree.selection_set([str(i) for i in added_indices])
            self._on_clip_select()
            dup_note = f"（已略過 {skipped_dup} 支已在清單中的切片）" if skipped_dup else ""
            self.log(
                tr_log(f"[載入既有 Clip] 已附加 {len(added_indices)} 支既有精華至清單（目前共 {len(self.clips)} 支）{dup_note}！")
            )
        else:
            self.log(tr_log(f"[載入既有 Clip] 所選 {skipped_dup} 支切片皆已在候選清單中，未重複加入。"))

    def open_vod_library_window(self) -> None:
        """開啟本機舊直播庫與已切精華總覽視窗"""
        if self._library_window and self._library_window.winfo_exists():
            self._library_window.lift()
            self._library_window.focus_force()
            self._library_window.refresh_library()
            return
        self._library_window = VodLibraryWindow(self)

    def open_keyword_search_window(self) -> None:
        """開啟關鍵字秒搜視窗（跨影片內容／觀眾留言／既有切片）"""
        if self._search_window and self._search_window.winfo_exists():
            self._search_window.lift()
            self._search_window.focus_force()
            return
        self._search_window = KeywordSearchWindow(self)

    def load_vod_entry_from_library(self, entry: LocalVodEntry, *, silent: bool = False) -> None:
        from media_ops import has_unmerged_recording_files

        folder = Path(__file__).resolve().parent / "downloads" / entry.folder_name
        if entry.video_path:
            folder = entry.video_path.parent
        if has_unmerged_recording_files(folder):
            message = t("recording.unmerged_warning")
            self.log(message)
            if not silent:
                messagebox.showwarning(t("app.title"), message, parent=self)
        """從本機直播庫一鍵載入舊直播原片、配對彈幕／字幕，並自動載入該直播所有已切好的精華至清單"""
        self._current_vod_url = ""
        self._bridge_live_record_context = None
        if entry.video_path and entry.video_path.is_file():
            self.video_var.set(str(entry.video_path))
            self._auto_fill_companion_assets(entry.video_path)
            self._current_vod_folder = entry.folder_name
            selected_key = os.path.normcase(str(entry.video_path.resolve())).casefold()
            for segment in entry.segments:
                segment_path = str(segment.get("path") or "").strip()
                if segment_path and os.path.normcase(str(Path(segment_path).resolve())).casefold() == selected_key and segment.get("kind") == "live_record":
                    segment_dur = float(segment.get("duration_sec") or 0.0) or get_video_duration(entry.video_path)
                    self._bridge_live_record_context = (
                        float(segment.get("recorded_at") or 0.0),
                        float(segment_dur or 0.0),
                        selected_key,
                    )
                    break
        else:
            self.video_var.set("")
            self.chat_var.set(str(entry.chat_path) if entry.chat_path else "")
            self.sub_var.set("")
            self.vod_title_var.set(entry.title)
            self._current_vod_folder = entry.folder_name
            self._update_asset_status_label()
            self._load_overview_preview_curve_async(
                chat_path=entry.chat_path if (entry.chat_path and entry.chat_path.is_file()) else None,
                info_path=entry.info_path if (entry.info_path and entry.info_path.is_file()) else None,
            )
        self.vod_title_var.set(entry.title)
        self._current_vod_uploader = entry.uploader

        # 同步還原該場直播的原始網址（若為免載模式缺少本機 .mp4 原片，自動填入主頁網址欄方便一鍵補下載原片）
        restored_url = ""
        dl_dir = Path(__file__).resolve().parent / "downloads" / entry.folder_name
        info_candidates = [entry.info_path] if entry.info_path is not None else []
        if dl_dir.is_dir():
            info_candidates.extend(dl_dir.glob("*.info.json"))
        for info_f in info_candidates:
            if info_f and info_f.is_file():
                try:
                    info_d = json.loads(info_f.read_text(encoding="utf-8", errors="ignore"))
                    w_url = str(info_d.get("webpage_url") or info_d.get("original_url") or "").strip()
                    if w_url:
                        self._current_vod_url = w_url
                        restored_url = w_url
                        break
                except Exception:
                    pass
        if not restored_url and getattr(entry, "source_url", ""):
            restored_url = str(entry.source_url or "").strip()
            if restored_url:
                self._current_vod_url = restored_url
        has_local_video = bool(entry.video_path and entry.video_path.is_file() and entry.video_path.suffix.lower() in {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".m4v", ".avi", ".mpg", ".mpeg", ".m2ts"})
        if (not has_local_video) and restored_url:
            self.url_var.set(restored_url)
            self.log(
                tr_log(f"[本機直播庫] 偵測到「{entry.title}」尚缺本機原片（.mp4），已自動將原始網址填入主頁輸入框！"
                "（取消勾選「免載完整直播檔」即可直接補下載原片）")
            )
        if restored_url and not silent:
            self.after_idle(lambda url=restored_url: self._maybe_offer_bridge_markers(url))

        loaded_clips = [clip for _, clip in load_clips_from_mp4_batch(entry.clip_files) if clip is not None]
        from_draft = False
        if not loaded_clips:
            draft_clips = self._load_clips_draft_for_key(entry.folder_name)
            if draft_clips:
                loaded_clips = draft_clips
                from_draft = True

        self._restoring_draft = from_draft
        try:
            self.clips = loaded_clips
            self._selected_clip_idx = 0 if loaded_clips else None
            self._refresh_clip_tree(sync_sheet=False)
        finally:
            self._restoring_draft = False
        if loaded_clips:
            self.clip_tree.selection_set("0")
            self._on_clip_select()
            if from_draft:
                self.log(
                    tr_log(f"[草稿還原] 已載入「{entry.title}」並自動還原上次未切片的 {len(loaded_clips)} 支候選精華草稿（無需重跑 AI）！")
                )
            else:
                self.log(
                    tr_log(f"[本機直播庫] 已載入舊直播「{entry.title}」並同步載入 {len(loaded_clips)} 支既有精華！"
                    "（可直接雙擊總覽條／點選「▶ 試聽與剪裁」微調覆蓋，或點「匯出時間軸」）")
                )
        else:
            self.log(tr_log(f"[本機直播庫] 已載入舊直播「{entry.title}」（目前尚無已切精華，可直接執行 Step 1）。"))
        self._sync_ui_button_states()

    def _apply_qt_trim_result(
        self,
        clip_idx: int,
        video_path: Path,
        video_dur: float,
        payload: Dict[str, Any],
        pending_clip: Optional[HighlightClip] = None,
        on_apply: Optional[Callable[[HighlightClip], None]] = None,
    ) -> None:
        """將 PySide6 60fps 剪裁視窗回傳的結果套用至清單，必要時立即無損輸出單支 Clip"""
        cfg_changed = False
        new_preset = str(payload.get("shortcut_preset") or "").strip()
        if new_preset and new_preset in ALL_PRESET_NAMES and new_preset != self.trim_shortcut_preset:
            self.trim_shortcut_preset = new_preset
            cfg_changed = True
        raw_custom = payload.get("custom_shortcuts")
        if isinstance(raw_custom, dict):
            valid_actions = {act for act, _lbl, _boost in TRIM_ACTIONS}
            if raw_custom or new_preset == PRESET_CUSTOM:
                merged_custom = {
                    k: str(v or "").strip()
                    for k, v in raw_custom.items()
                    if k in valid_actions and str(v or "").strip()
                }
            else:
                merged_custom = dict(self.trim_custom_shortcuts)
            if merged_custom != self.trim_custom_shortcuts:
                self.trim_custom_shortcuts = merged_custom
                cfg_changed = True
        if cfg_changed:
            self._save_config()

        action = str(payload.get("action") or "cancel")
        if action not in ("apply", "apply_and_export"):
            return
        if pending_clip is None and not (0 <= clip_idx < len(self.clips)):
            return

        if pending_clip is None:
            self._push_clip_undo()
        clip = pending_clip if pending_clip is not None else self.clips[clip_idx]
        start_sec = max(0.0, float(payload.get("start_sec", clip.start_time)))
        end_sec = max(start_sec + 0.5, float(payload.get("end_sec", clip.end_time)))
        clip.start_time = round(start_sec, 2)
        clip.end_time = round(end_sec, 2)
        new_title = str(payload.get("title") or "").strip()
        if new_title:
            clip.title = new_title
        clip.selected = True
        clip.manual_trimmed = True

        if on_apply is not None:
            on_apply(clip)
            self._learn_from_clip_trim(clip)
            selected_idx = getattr(self, "_selected_clip_idx", None)
            effective_idx = int(selected_idx) if selected_idx is not None else max(0, clip_idx)
            self.log(tr_log(f"[60fps 剪裁] 已套用搜尋預覽：{clip.title} "
                            f"({format_seconds(int(clip.start_time))} ~ {format_seconds(int(clip.end_time))})"))
        else:
            self._learn_from_clip_trim(clip)
            effective_idx = clip_idx
            self._refresh_clip_tree()
            self.clip_tree.selection_set(str(clip_idx))
            self._on_clip_select()
            self.log(
                tr_log(f"[60fps 剪裁] 已更新第 {clip_idx + 1:02d} 支精華：{clip.title} "
                f"({format_seconds(int(clip.start_time))} ~ {format_seconds(int(clip.end_time))})")
            )

        if action == "apply_and_export":
            out_dir = clip.source_clip_path.parent if clip.source_clip_path else self._get_target_clip_dir()
            idx = clip.original_index if clip.original_index is not None else (effective_idx + 1)
            is_overwrite = clip.source_clip_path is not None
            is_audio_source = video_path.suffix.lower() in {".mp3", ".m4a", ".wav", ".opus", ".m4b", ".aac", ".flac"}
            est_bytes = estimate_clips_output_bytes(video_path, [clip], video_dur)
            if not self._ensure_disk_space(out_dir, est_bytes, "單支輸出／更新 Clip", parent=self):
                return

            use_acc = bool(self.accurate_cut_var.get()) if hasattr(self, "accurate_cut_var") else False

            def _export_worker() -> None:
                try:
                    if is_audio_source:
                        out_file = cut_audio_clip_lossless(
                            audio_path=video_path,
                            output_dir=out_dir,
                            clip=clip,
                            index=idx,
                            audio_duration=video_dur,
                        )
                    else:
                        out_file = cut_clip_lossless(
                            video_path=video_path,
                            output_dir=out_dir,
                            clip=clip,
                            global_offset_sec=0.0,
                            padding_sec=0.0,
                            index=idx,
                            video_duration=video_dur,
                            use_silence_snap=False,
                            accurate_reencode=use_acc,
                            log=self.log,
                        )
                    tag = "已覆蓋更新既有 Clip" if is_overwrite else "已依手動剪裁範圍無損輸出"
                    self._learn_from_clip_kept(clip)
                    self.log(tr_log(f"[單支輸出] {tag}：{out_file}"))
                    self.after(0, lambda m=tr_log(f"✓ {tag}：{out_file.name}"): self.status_var.set(m))
                except Exception as exc:
                    self.log(tr_log(f"[錯誤] 單支輸出失敗：{exc}"))
                    self.after(0, lambda err=str(exc): messagebox.showerror(tr_log("輸出失敗"), err, parent=self))

            threading.Thread(target=_export_worker, daemon=True).start()

    @staticmethod
    def _focus_process_window(pid: int) -> bool:
        """在 Windows 安全將指定 PID 的可見主視窗喚醒至前景。"""
        if os.name != "nt" or not pid:
            return False
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            found_hwnd: List[int] = []

            @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            def _enum_cb(hwnd: int, _lparam: int) -> bool:
                if not user32.IsWindowVisible(hwnd):
                    return True
                win_pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
                if int(win_pid.value) == int(pid):
                    found_hwnd.append(int(hwnd))
                    return False
                return True

            user32.EnumWindows(_enum_cb, 0)
            if not found_hwnd:
                return False
            hwnd = found_hwnd[0]
            try:
                allow_any_process_foreground_window()
            except Exception:
                pass
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            return True
        except Exception:
            return False

    @staticmethod
    def _make_local_trim_key(
        video_path: Path,
        clip_idx: int,
        clip: HighlightClip,
        pending_preview: bool,
    ) -> tuple[Any, ...]:
        try:
            norm_vp = os.path.normcase(str(video_path.resolve())).casefold()
        except OSError:
            norm_vp = os.path.normcase(str(video_path)).casefold()
        return (
            norm_vp,
            int(clip_idx),
            round(float(clip.start_time), 2),
            round(float(clip.end_time), 2),
            bool(pending_preview),
        )

    def _set_trim_launch_busy(
        self,
        busy: bool,
        *,
        status_text: Optional[str] = None,
        trigger_widgets: Sequence[Any] = (),
    ) -> None:
        """統一管理剪裁預覽啟動中的鎖定狀態、游標、按鈕防連點與狀態列回饋。"""
        self._trim_launch_in_progress = bool(busy)
        if not busy:
            for attr in ("_trim_launch_timeout_id", "_trim_ready_poll_id"):
                tid = getattr(self, attr, None)
                if tid is not None:
                    setattr(self, attr, None)
                    try:
                        self.after_cancel(tid)
                    except (tk.TclError, RuntimeError):
                        pass
        try:
            if hasattr(self, "winfo_exists") and self.winfo_exists():
                self.configure(cursor="watch" if busy else "")
        except (tk.TclError, RuntimeError):
            pass
        widgets: List[Any] = []
        if hasattr(self, "trim_btn") and self.trim_btn is not None:
            widgets.append(self.trim_btn)
        for w in trigger_widgets:
            if w is not None and w not in widgets:
                widgets.append(w)
        for w in widgets:
            try:
                if hasattr(w, "winfo_exists") and not w.winfo_exists():
                    continue
                if busy:
                    w.configure(state="disabled")
                else:
                    if w is getattr(self, "trim_btn", None):
                        can_trim = bool(
                            getattr(self, "_selected_clip_idx", None) is not None
                            and 0 <= int(self._selected_clip_idx) < len(getattr(self, "clips", []))
                        )
                        w.configure(state="normal" if can_trim else "disabled")
                    else:
                        w.configure(state="normal")
            except (tk.TclError, RuntimeError, AttributeError):
                pass
        if hasattr(self, "status_var") and self.status_var is not None:
            try:
                if status_text is not None:
                    self.status_var.set(status_text)
                elif not busy:
                    cur_s = str(self.status_var.get() or "")
                    if cur_s in (t("trim.opening_status"), t("trim.already_opening_status")):
                        self.status_var.set(tr_log("待命"))
            except (tk.TclError, RuntimeError):
                pass

    def _close_active_local_trim_instance(self) -> None:
        """切換不同候選片段前，安全關閉既有開啟中的本機剪裁預覽視窗或子程序（確保單實例）。"""
        proc = getattr(self, "_active_qt_trim_proc", None)
        if proc is not None:
            self._active_qt_trim_proc = None
            self._active_qt_trim_key = None
            try:
                if proc.poll() is None:
                    pid = getattr(proc, "pid", None)
                    if pid is not None:
                        self._replaced_qt_trim_pids.add(int(pid))
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.8)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            except Exception:
                pass
        tk_dlg = getattr(self, "_active_tk_trim_dialog", None)
        if tk_dlg is not None:
            self._active_tk_trim_dialog = None
            self._active_tk_trim_key = None
            try:
                if tk_dlg.winfo_exists():
                    if hasattr(tk_dlg, "_on_close"):
                        tk_dlg._on_close()
                    else:
                        tk_dlg.destroy()
            except Exception:
                pass

    def open_local_trim_preview(
        self,
        clip_idx: int,
        video_path: Path,
        *,
        initial_playhead_sec: Optional[float] = None,
        clip_override: Optional[HighlightClip] = None,
        on_apply: Optional[Callable[[HighlightClip], None]] = None,
        prefer_qt: bool = True,
        debounce_sec: float = 0.6,
        trigger_widgets: Sequence[Any] = (),
    ) -> bool:
        """
        三層防重開與即時回饋之本機剪裁預覽統一入口：
        1. 啟動防重入鎖（Launch Lock）＋ 短去抖動（預設 600ms）。
        2. 單實例視窗控制：同片段帶到前景聚焦；不同片段先安全關閉舊實例再開新視窗。
        3. 即時忙碌游標、狀態列提示、停用觸發按鈕與 try...finally／逾時保底解鎖。
        """
        clip = clip_override if clip_override is not None else self.clips[clip_idx]
        target_key = self._make_local_trim_key(video_path, clip_idx, clip, on_apply is not None)

        now_ts = time.monotonic()
        if getattr(self, "_trim_launch_in_progress", False) or (
            (now_ts - float(getattr(self, "_trim_last_launch_ts", 0.0))) < float(debounce_sec)
        ):
            if hasattr(self, "status_var") and self.status_var is not None:
                try:
                    self.status_var.set(t("trim.already_opening_status"))
                except (tk.TclError, RuntimeError):
                    pass
            return False

        # 檢查既有活躍中的 Qt 子程序
        proc = getattr(self, "_active_qt_trim_proc", None)
        if proc is not None:
            if proc.poll() is None:
                if getattr(self, "_active_qt_trim_key", None) == target_key:
                    self._focus_process_window(int(getattr(proc, "pid", 0) or 0))
                    if hasattr(self, "status_var") and self.status_var is not None:
                        try:
                            self.status_var.set(t("trim.focused_existing_status"))
                        except (tk.TclError, RuntimeError):
                            pass
                    return True
                self._close_active_local_trim_instance()
            else:
                self._active_qt_trim_proc = None
                self._active_qt_trim_key = None

        # 檢查既有活躍中的 Tkinter 備援剪裁視窗
        tk_dlg = getattr(self, "_active_tk_trim_dialog", None)
        if tk_dlg is not None:
            dlg_alive = False
            try:
                dlg_alive = bool(tk_dlg.winfo_exists())
            except Exception:
                dlg_alive = False
            if dlg_alive:
                if getattr(self, "_active_tk_trim_key", None) == target_key:
                    try:
                        tk_dlg.deiconify()
                        tk_dlg.lift()
                        tk_dlg.focus_force()
                    except Exception:
                        pass
                    if hasattr(self, "status_var") and self.status_var is not None:
                        try:
                            self.status_var.set(t("trim.focused_existing_status"))
                        except (tk.TclError, RuntimeError):
                            pass
                    return True
                self._close_active_local_trim_instance()
            else:
                self._active_tk_trim_dialog = None
                self._active_tk_trim_key = None

        self._trim_last_launch_ts = now_ts
        try:
            self._warn_if_short_segment_has_longer_vod(video_path, clip_start_sec=float(clip.start_time))
        except Exception:
            pass
        self._set_trim_launch_busy(True, status_text=t("trim.opening_status"), trigger_widgets=trigger_widgets)
        try:
            if hasattr(self, "update_idletasks"):
                self.update_idletasks()
        except (tk.TclError, RuntimeError):
            pass

        keep_busy_for_qt = False
        try:
            if prefer_qt:
                if self._launch_qt_trim_dialog(
                    clip_idx,
                    video_path,
                    initial_playhead_sec=initial_playhead_sec,
                    clip_override=clip_override,
                    on_apply=on_apply,
                    target_key=target_key,
                    trigger_widgets=trigger_widgets,
                ):
                    keep_busy_for_qt = True
                    return True
            dlg = ClipTrimDialog(
                self,
                clip_idx,
                initial_playhead_sec=initial_playhead_sec,
                clip_override=clip_override,
                on_apply=on_apply,
                video_path=video_path,
            )
            self._active_tk_trim_dialog = dlg
            self._active_tk_trim_key = target_key
            return True
        finally:
            if not keep_busy_for_qt:
                self._set_trim_launch_busy(False, trigger_widgets=trigger_widgets)

    def _launch_qt_trim_dialog(
        self,
        clip_idx: int,
        video_path: Path,
        initial_playhead_sec: Optional[float] = None,
        clip_override: Optional[HighlightClip] = None,
        on_apply: Optional[Callable[[HighlightClip], None]] = None,
        target_key: Optional[tuple[Any, ...]] = None,
        trigger_widgets: Sequence[Any] = (),
    ) -> bool:
        """嘗試以獨立子進程啟動 PySide6 60fps 硬體加速剪裁視窗；若環境無 PySide6 則回傳 False"""
        import importlib.util

        trim_qt_script = Path(__file__).resolve().parent / "trim_qt.py"
        if not trim_qt_script.is_file() or importlib.util.find_spec("PySide6") is None:
            return False

        pending_preview = on_apply is not None
        if not pending_preview:
            self._push_clip_undo()
        clip = clip_override if clip_override is not None else self.clips[clip_idx]
        if target_key is None:
            target_key = ClipperApp._make_local_trim_key(video_path, clip_idx, clip, pending_preview)
        probed_dur = get_video_duration(video_path)
        video_dur = (
            float(probed_dur)
            if (probed_dur is not None and math.isfinite(float(probed_dur)) and float(probed_dur) > 0.0)
            else max(float(clip.end_time) + 120.0, 300.0)
        )
        tmp_dir = Path(tempfile.mkdtemp(prefix="vtclip_qt_trim_"))
        job_path = tmp_dir / "job.json"
        res_path = tmp_dir / "result.json"
        ready_path = tmp_dir / "ready"
        err_log_path = tmp_dir / "qt_stderr.log"
        start_sec, end_sec, playhead_sec, was_clamped = clamp_trim_range(
            clip.start_time, clip.end_time, initial_playhead_sec, video_dur
        )
        job_data: Dict[str, Any] = {
            "clip_idx": max(0, len(self.clips)) if pending_preview else clip_idx,
            "pending_preview": pending_preview,
            "window_title": t("keyword_search.preview_title") if pending_preview else "",
            "video_path": str(video_path),
            "video_dur": float(video_dur),
            "start_sec": start_sec,
            "end_sec": end_sec,
            "requested_start_sec": float(clip.start_time),
            "requested_end_sec": float(clip.end_time),
            "requested_playhead_sec": float(initial_playhead_sec) if initial_playhead_sec is not None else None,
            "was_clamped": bool(was_clamped),
            "title": str(clip.title),
            "summary": build_clip_comment(clip) or "（無摘要）",
            "shortcut_preset": self.trim_shortcut_preset,
            "custom_shortcuts": dict(self.trim_custom_shortcuts),
            "ui_labels": {
                "custom_shortcuts_btn": t("trim.custom_shortcuts_btn"),
                "shortcut_dialog_title": t("trim.shortcut_dialog_title"),
                "shortcut_load_preset": t("trim.shortcut_load_preset"),
                "shortcut_guide": t("trim.shortcut_guide"),
                "shortcut_set_btn": t("trim.shortcut_set_btn"),
                "shortcut_press_key": t("trim.shortcut_press_key"),
                "shortcut_waiting": t("trim.shortcut_waiting"),
                "shortcut_cancelled": t("trim.shortcut_cancelled"),
                "shortcut_loaded_preset": t("trim.shortcut_loaded_preset"),
                "shortcut_assigned": t("trim.shortcut_assigned"),
                "shortcut_assigned_conflict": t("trim.shortcut_assigned_conflict"),
                "shortcut_reset_btn": t("trim.shortcut_reset_btn"),
                "shortcut_save_btn": t("trim.shortcut_save_btn"),
                "shortcut_cancel_btn": t("trim.shortcut_cancel_btn"),
                "shortcut_unsaved_title": t("dialog.unsaved_title"),
                "shortcut_unsaved_msg": t("dialog.unsaved_three_way_save_discard_msg"),
                "shortcut_unsaved_save_btn": t("dialog.btn_save"),
                "shortcut_unsaved_discard_btn": t("dialog.btn_discard"),
                "shortcut_unsaved_cancel_btn": t("dialog.btn_cancel"),
                "invalid_range_hint": t("trim.invalid_range_hint"),
            },
            "accurate_cut": bool(self.accurate_cut_var.get()) if hasattr(self, "accurate_cut_var") else False,
            "ready_file": str(ready_path),
        }
        job_data["playhead_sec"] = playhead_sec
        if was_clamped:
            job_data["trim_range_warning"] = t(
                "trim.out_of_segment_warn",
                start=format_hms_clock(clip.start_time),
                end=format_hms_clock(clip.end_time),
            )
        child_env = dict(os.environ)
        child_env["PYTHONUTF8"] = "1"
        child_env["PYTHONIOENCODING"] = "utf-8"
        child_env.setdefault("QT_LOGGING_RULES", "qt.multimedia.ffmpeg*=false;qt.multimedia.playbackengine*=false")
        err_fh = None
        try:
            job_path.write_text(json.dumps(job_data, ensure_ascii=False, indent=2), encoding="utf-8")
            _qt_py = Path(sys.executable)
            if os.name == "nt" and _qt_py.name.lower() == "python.exe":
                _qt_pyw = _qt_py.with_name("pythonw.exe")
                if _qt_pyw.is_file():
                    _qt_py = _qt_pyw
            _qt_cf = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
            err_fh = open(err_log_path, "w", encoding="utf-8", errors="replace")
            proc = subprocess.Popen(
                [str(_qt_py), str(trim_qt_script), str(job_path), str(res_path)],
                cwd=str(Path(__file__).resolve().parent),
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_fh,
                creationflags=_qt_cf,
            )
        except Exception as exc:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            self.log(tr_log(f"[60fps 剪裁] 啟動 PySide6 視窗失敗，自動退回內建預覽：{exc}"))
            return False
        finally:
            if err_fh is not None:
                try:
                    err_fh.close()
                except Exception:
                    pass

        self._active_qt_trim_proc = proc
        self._active_qt_trim_key = target_key

        def _unlock_busy_safe() -> None:
            if hasattr(self, "_set_trim_launch_busy"):
                self._set_trim_launch_busy(False, trigger_widgets=trigger_widgets)

        def _poll_qt_ready() -> None:
            self._trim_ready_poll_id = None
            if not getattr(self, "_trim_launch_in_progress", False):
                return
            if ready_path.is_file() or proc.poll() is not None:
                _unlock_busy_safe()
                return
            try:
                self._trim_ready_poll_id = self.after(100, _poll_qt_ready)
            except (tk.TclError, RuntimeError, AttributeError):
                _unlock_busy_safe()

        try:
            self._trim_ready_poll_id = self.after(100, _poll_qt_ready)
            self._trim_launch_timeout_id = self.after(
                5000,
                _unlock_busy_safe,
            )
        except (tk.TclError, RuntimeError, AttributeError):
            _unlock_busy_safe()

        self.log(tr_log("[60fps 剪裁] 已啟動 PySide6 硬體加速搜尋預覽。" if pending_preview else
                         f"[60fps 剪裁] 已啟動 PySide6 硬體加速剪裁視窗（第 {clip_idx + 1:02d} 支精華）。"))

        def _wait_worker() -> None:
            try:
                rc = proc.wait()
                qt_was_ready = ready_path.is_file()
                was_replaced = False
                pid_val = getattr(proc, "pid", None)
                if pid_val is not None and int(pid_val) in getattr(self, "_replaced_qt_trim_pids", set()):
                    self._replaced_qt_trim_pids.discard(int(pid_val))
                    was_replaced = True
                payload: Optional[Dict[str, Any]] = None
                if res_path.is_file():
                    try:
                        payload = json.loads(res_path.read_text(encoding="utf-8"))
                    except Exception:
                        payload = None
                err_tail = ""
                if rc != 0 and err_log_path.is_file():
                    try:
                        raw_err = err_log_path.read_text(encoding="utf-8", errors="replace").strip()
                        if raw_err:
                            err_tail = " | ".join(ln.strip() for ln in raw_err.splitlines()[-4:] if ln.strip())[:240]
                    except Exception:
                        err_tail = ""

                def _cleanup_on_ui() -> None:
                    if getattr(self, "_active_qt_trim_proc", None) is proc:
                        self._active_qt_trim_proc = None
                        self._active_qt_trim_key = None
                    if not was_replaced:
                        _unlock_busy_safe()

                if payload is not None:
                    def _apply_and_cleanup(p=payload, c=clip_override, cb=on_apply) -> None:
                        _cleanup_on_ui()
                        self._apply_qt_trim_result(
                            clip_idx, video_path, video_dur, p, pending_clip=c, on_apply=cb
                        )
                    self.after(0, _apply_and_cleanup)
                elif rc != 0 and not was_replaced:
                    def _handle_qt_abnormal(tail: str = err_tail, was_ready: bool = qt_was_ready) -> None:
                        _cleanup_on_ui()
                        detail = f" ({tail})" if tail else ""
                        if not was_ready:
                            self.log(tr_log(f"[60fps 剪裁] Qt 視窗異常結束（exit={rc}），自動退回內建剪裁視窗。") + detail)
                            dlg = ClipTrimDialog(
                                self, clip_idx, initial_playhead_sec=initial_playhead_sec,
                                clip_override=clip_override, on_apply=on_apply, video_path=video_path,
                            )
                            self._active_tk_trim_dialog = dlg
                            self._active_tk_trim_key = target_key
                        else:
                            self.log(tr_log(f"[60fps 剪裁] Qt 視窗異常結束（exit={rc}）") + detail)
                    self.after(0, _handle_qt_abnormal)
                else:
                    self.after(0, _cleanup_on_ui)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        threading.Thread(target=_wait_worker, daemon=True).start()
        return True

    def _resolve_current_vod_url(self) -> str:
        """盡力還原目前載入直播的原始網址（支援未下載原片或原片後來被刪除的情境）。"""
        for cand in (self._current_vod_url, extract_first_url(self.url_var.get())):
            u = (cand or "").strip()
            if u:
                return u
        # 備援 1：從目前影片路徑所在資料夾或 downloads/<folder>/ 的 .info.json 讀取
        info_dirs: List[Path] = []
        v_str = self.video_var.get().strip()
        if v_str:
            info_dirs.append(Path(v_str).parent)
        if self._current_vod_folder:
            info_dirs.append(Path(__file__).resolve().parent / "downloads" / self._current_vod_folder)
        for d in info_dirs:
            if not d.is_dir():
                continue
            for info_f in d.glob("*.info.json"):
                try:
                    info_d = json.loads(info_f.read_text(encoding="utf-8", errors="ignore"))
                    w_url = str(info_d.get("webpage_url") or info_d.get("original_url") or "").strip()
                    if w_url:
                        self._current_vod_url = w_url
                        return w_url
                except Exception:
                    pass
        # 備援 2：從 external_vod_records 還原 source_url
        if self._current_vod_folder and isinstance(self.external_vod_records, dict):
            rec = self.external_vod_records.get(self._current_vod_folder)
            if isinstance(rec, dict):
                s_url = str(rec.get("source_url") or "").strip()
                if s_url:
                    self._current_vod_url = s_url
                    return s_url
        return ""

    def open_trim_dialog(self) -> None:
        """開啟互動式音訊波形時間軸視窗；若本機未下載原片或原片已被刪除，改以瀏覽器空降該時間點並開啟 IN / OUT 微調視窗。"""
        if self._selected_clip_idx is None or not (0 <= self._selected_clip_idx < len(self.clips)):
            messagebox.showwarning(tr_log("提示"), tr_log("請先在上方候選清單點選一支精華片段！"))
            return
        video_str = self.video_var.get().strip()
        video_path = Path(video_str) if video_str else Path()
        _video_exts = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".ts", ".flv", ".avi", ".mpg", ".mpeg", ".m2ts"}
        _audio_exts = {".mp3", ".m4a", ".wav", ".opus", ".m4b", ".aac", ".flac"}
        has_local_video = bool(video_path.is_file() and video_path.suffix.lower() in _video_exts)
        has_local_audio = bool(video_path.is_file() and video_path.suffix.lower() in _audio_exts)

        if has_local_video:
            self.open_local_trim_preview(self._selected_clip_idx, video_path, prefer_qt=True)
            return

        # 未下載原直播（包含免載模式僅存純音訊檔）或原直播後來被刪掉 → 優先於瀏覽器空降該直播時間點並置頂開啟 IN / OUT 微調
        vod_url = self._resolve_current_vod_url()
        if vod_url:
            self._open_cloud_clip_trim_dialog(self._selected_clip_idx, vod_url, open_browser_now=True)
            return

        if has_local_audio:
            self.open_local_trim_preview(self._selected_clip_idx, video_path, prefer_qt=True)
            return

        messagebox.showerror(tr_log("錯誤"), tr_log("找不到對應的本機直播影片，也無法還原來源網址，無法開啟試聽預覽！"))

    def _open_selected_clip_in_browser(self) -> None:
        """在預設瀏覽器開啟目前選中精華的精準起點時間（空降預覽）。"""
        if self._selected_clip_idx is None or not (0 <= self._selected_clip_idx < len(self.clips)):
            return
        vod_url = self._resolve_current_vod_url()
        if not vod_url:
            messagebox.showwarning(tr_log("提示"), tr_log("找不到此場直播的來源網址，無法在瀏覽器空降預覽。"))
            return
        clip = self.clips[self._selected_clip_idx]
        self._seek_or_open_browser(vod_url, clip.start_time, clip.title)

    def _seek_or_open_browser(
        self,
        vod_url: str,
        seek_sec: float,
        title: str = "",
        on_complete: Optional[Callable[[], None]] = None,
    ) -> None:
        """先請插件在既有相符分頁定位；短逾時或未找到分頁才開啟網址。"""
        jump_url = build_timestamp_jump_url(vod_url, seek_sec)
        payload = {
            "url": vod_url,
            "stream_key": compute_stream_key(vod_url),
            "seek_sec": max(0.0, float(seek_sec)),
            "title": str(title or ""),
            "autoplay": True,
        }

        def worker() -> None:
            try:
                server = getattr(self, "_bridge_server", None)
                allow_any_process_foreground_window()
                ack = server.request_seek(payload, timeout=0.78) if server and server.running else {"tab_found": False}
                if ack.get("shutdown"):
                    return
                if not ack.get("tab_found"):
                    webbrowser.open(jump_url)
                    status = "已開啟瀏覽器分頁"
                else:
                    focus_browser_window(str(ack.get("tab_title") or ""))
                    status = "已在既有瀏覽器分頁跳轉"
                def finish_on_ui() -> None:
                    self.log(tr_log(f"[空降預覽] {status}至 {format_seconds(int(seek_sec))}：{title}"))
                    if on_complete is not None:
                        on_complete()
                self.after(0, finish_on_ui)
            except Exception as exc:
                def fail_on_ui(error_text: str = str(exc)) -> None:
                    self.log(tr_log(f"[空降預覽] 瀏覽器跳轉失敗：{error_text}"))
                    if on_complete is not None:
                        on_complete()
                self.after(0, fail_on_ui)

        threading.Thread(target=worker, name="VTPulseCloudSeek", daemon=True).start()

    def _open_cloud_clip_trim_dialog(
        self, clip_idx: int, vod_url: str, open_browser_now: bool = True,
        pending_clip: Optional[HighlightClip] = None,
        on_apply: Optional[Callable[[HighlightClip], None]] = None,
    ) -> None:
        """無本機原片（免載原片模式）時：自動在瀏覽器空降該精華時間點，並提供 IN / OUT 精準微調視窗。"""
        if pending_clip is None and not (0 <= clip_idx < len(self.clips)):
            return
        clip = pending_clip if pending_clip is not None else self.clips[clip_idx]
        prev_dlg = getattr(self, "_cloud_trim_dlg", None)
        switch_existing = getattr(self, "_cloud_trim_switch_clip", None)
        if prev_dlg is not None and switch_existing is not None:
            try:
                if prev_dlg.winfo_exists():
                    pending_loader = getattr(self, "_cloud_trim_load_pending", None)
                    if pending_clip is not None and pending_loader is not None and pending_loader(pending_clip, vod_url, on_apply):
                        if open_browser_now:
                            self._seek_or_open_browser(vod_url, pending_clip.start_time, pending_clip.title)
                        return
                    if switch_existing(clip_idx, vod_url):
                        try:
                            was_visible = prev_dlg.winfo_viewable() and prev_dlg.state() != "iconic"
                        except Exception:
                            was_visible = False
                        if open_browser_now:
                            def _ensure_visible(dlg: Any = prev_dlg, vis: bool = was_visible) -> None:
                                if not dlg.winfo_exists():
                                    return
                                if not vis:
                                    dlg.deiconify()
                                try:
                                    dlg.lift()
                                except Exception:
                                    pass
                            self._seek_or_open_browser(vod_url, clip.start_time, clip.title, on_complete=_ensure_visible)
                        else:
                            if not was_visible:
                                prev_dlg.deiconify()
                            try:
                                prev_dlg.lift()
                            except Exception:
                                pass
                        return
            except Exception:
                pass

        if prev_dlg is not None:
            try:
                if prev_dlg.winfo_exists():
                    prev_dlg.destroy()
            except Exception:
                pass
            self._cloud_trim_dlg = None

        dlg = tk.Toplevel(self)
        # The shared Toplevel hook withdraws during construction; this dialog owns its final map.
        dlg._vtp_manual_show = True
        self._cloud_trim_dlg = dlg
        dlg.title(tr_text("🌐 瀏覽器空降預覽與 IN / OUT 微調"))
        # 明確解除與主視窗的 transient 綁定，避免拖曳或點擊空降預覽視窗時連帶抬升 VTP 主視窗蓋住瀏覽器網頁
        try:
            dlg.transient("")
        except Exception:
            pass
        pin_top_var = tk.BooleanVar(value=True)
        try:
            dlg.attributes("-topmost", True)
        except Exception:
            pass

        wrap = ttk.Frame(dlg, padding=14)
        wrap.pack(fill="both", expand=True)

        clip_title_label = ttk.Label(
            wrap,
            text=f"{t('cloud_trim.candidate_prefix', index=max(1, clip_idx + 1))}{clip.title or t('cloud_trim.unnamed')}",
            style="SectionTitle.TLabel",
            wraplength=500,
        )
        clip_title_label.pack(anchor="w", pady=(0, 4))
        ttk.Label(
            wrap,
            text=t("cloud_trim.shortcut_hint"),
            style="Muted.TLabel",
            wraplength=500,
        ).pack(anchor="w", pady=(0, 10))

        in_var = tk.StringVar(value=format_seconds(int(max(0.0, clip.start_time))))
        out_var = tk.StringVar(value=format_seconds(int(max(clip.start_time + 1.0, clip.end_time))))
        current_clip = [clip]
        current_idx = [clip_idx]
        current_url = [vod_url]
        pending_mode = [pending_clip is not None]
        pending_callback = [on_apply]
        self._cloud_trim_in_var = in_var
        self._cloud_trim_out_var = out_var
        self._cloud_trim_url = vod_url
        dur_var = tk.StringVar(value="")

        def _parse_sec(raw: str) -> Optional[float]:
            return parse_cloud_trim_time(raw)

        def _refresh_dur(*_a: Any) -> None:
            s_v = _parse_sec(in_var.get())
            e_v = _parse_sec(out_var.get())
            if s_v is None or e_v is None:
                dur_var.set(tr_log("❌ 時間格式錯誤（請用 HH:MM:SS、MM:SS 或秒數）"))
            elif e_v <= s_v:
                dur_var.set(tr_log("❌ OUT 必須大於 IN"))
            else:
                d = int(round(e_v - s_v))
                dur_var.set(tr_log(f"片段長度：{format_seconds(d)}（{d} 秒）"))

        def _nudge(var: tk.StringVar, delta: int) -> None:
            cur = _parse_sec(var.get())
            if cur is None:
                cur = 0.0
            var.set(format_seconds(max(0, int(round(cur + delta)))))
            _refresh_dur()

        def _jump_to(var: tk.StringVar, label_txt: str) -> None:
            sec = _parse_sec(var.get())
            if sec is None or sec < 0:
                messagebox.showwarning(tr_log("格式錯誤"), tr_log(f"{label_txt} 時間格式不正確。"), parent=dlg)
                return
            self._seek_or_open_browser(current_url[0], sec, current_clip[0].title)

        grid = ttk.Frame(wrap)
        grid.pack(fill="x", pady=(0, 8))
        grid.columnconfigure(1, weight=1)

        ttk.Label(grid, text="IN（起點）：").grid(row=0, column=0, sticky="w", padx=(0, 6), pady=4)
        in_entry = ttk.Entry(grid, textvariable=in_var, width=14)
        in_entry.grid(row=0, column=1, sticky="ew", padx=(0, 6), pady=4)
        ttk.Button(grid, text="-5s", width=5, command=lambda: _nudge(in_var, -5)).grid(row=0, column=2, padx=2, pady=4)
        ttk.Button(grid, text="+5s", width=5, command=lambda: _nudge(in_var, 5)).grid(row=0, column=3, padx=2, pady=4)
        ttk.Button(grid, text="🌐 跳至 IN", command=lambda: _jump_to(in_var, "IN")).grid(row=0, column=4, padx=(6, 0), pady=4)

        ttk.Label(grid, text="OUT（終點）：").grid(row=1, column=0, sticky="w", padx=(0, 6), pady=4)
        out_entry = ttk.Entry(grid, textvariable=out_var, width=14)
        out_entry.grid(row=1, column=1, sticky="ew", padx=(0, 6), pady=4)
        ttk.Button(grid, text="-5s", width=5, command=lambda: _nudge(out_var, -5)).grid(row=1, column=2, padx=2, pady=4)
        ttk.Button(grid, text="+5s", width=5, command=lambda: _nudge(out_var, 5)).grid(row=1, column=3, padx=2, pady=4)
        ttk.Button(grid, text="🌐 跳至 OUT", command=lambda: _jump_to(out_var, "OUT")).grid(row=1, column=4, padx=(6, 0), pady=4)

        in_var.trace_add("write", _refresh_dur)
        out_var.trace_add("write", _refresh_dur)
        def _normalize_entry(var: tk.StringVar) -> None:
            value = _parse_sec(var.get())
            if value is not None and value >= 0:
                var.set(format_seconds(int(value)))
        in_entry.bind("<FocusOut>", lambda _e: _normalize_entry(in_var))
        out_entry.bind("<FocusOut>", lambda _e: _normalize_entry(out_var))
        _refresh_dur()

        ttk.Label(wrap, textvariable=dur_var, style="Muted.TLabel").pack(anchor="w", pady=(0, 10))

        def _store_current() -> bool:
            s_v = _parse_sec(in_var.get())
            e_v = _parse_sec(out_var.get())
            if s_v is None or e_v is None or s_v < 0:
                messagebox.showwarning(tr_log("格式錯誤"), tr_log("請輸入有效的 IN 與 OUT 時間碼。"), parent=dlg)
                return False
            if e_v <= s_v:
                messagebox.showwarning(tr_log("區間無效"), tr_log("OUT（終點）必須大於 IN（起點）。"), parent=dlg)
                return False
            current_clip[0].start_time = float(s_v)
            current_clip[0].end_time = float(e_v)
            if pending_mode[0]:
                return True
            self._refresh_clip_tree()
            self._save_clips_draft()
            if getattr(self, "_sheet_window", None) is not None and self._sheet_window.winfo_exists():
                try:
                    self._sheet_window.auto_sync_from_main(silent=True)
                except Exception as exc:
                    self.log(tr_log(f"[警告] 空降預覽微調後同步試算表視窗失敗：{exc}"))
            self.log(tr_log(f"[IN / OUT 微調] 已更新精華 #{current_idx[0] + 1}：{format_seconds(int(s_v))} - {format_seconds(int(e_v))}"))

            return True

        def _apply() -> None:
            if not _store_current():
                return
            if pending_mode[0] and pending_callback[0] is not None:
                current_clip[0].manual_trimmed = True
                pending_callback[0](current_clip[0])
            _close_dlg()

        btn_row = ttk.Frame(wrap)
        btn_row.pack(fill="x", pady=(4, 0))
        ttk.Button(btn_row, text="✓ 套用 IN / OUT", command=_apply, style="Primary.TButton").pack(side="left", padx=(0, 8))

        def _switch_clip(new_idx: int, new_url: str) -> bool:
            if pending_mode[0]:
                return False
            if new_idx < 0 or new_idx >= len(self.clips) or not _store_current():
                return False
            next_clip = self.clips[new_idx]
            current_clip[0] = next_clip
            current_idx[0] = new_idx
            current_url[0] = new_url
            self._cloud_trim_url = new_url
            in_var.set(format_seconds(int(max(0.0, next_clip.start_time))))
            out_var.set(format_seconds(int(max(next_clip.start_time + 1.0, next_clip.end_time))))
            clip_title_label.configure(text=f"{t('cloud_trim.candidate_prefix', index=new_idx + 1)}{next_clip.title or t('cloud_trim.unnamed')}")
            _refresh_dur()
            return True

        self._cloud_trim_switch_clip = _switch_clip

        def _load_pending_clip(next_clip: HighlightClip, next_url: str, callback: Optional[Callable[[HighlightClip], None]]) -> bool:
            if not _store_current():
                return False
            pending_mode[0] = True
            pending_callback[0] = callback
            current_clip[0] = next_clip
            current_idx[0] = -1
            current_url[0] = next_url
            self._cloud_trim_url = next_url
            in_var.set(format_seconds(int(max(0.0, next_clip.start_time))))
            out_var.set(format_seconds(int(max(next_clip.start_time + 1.0, next_clip.end_time))))
            clip_title_label.configure(text=f"{t('cloud_trim.candidate_prefix', index=1)}{next_clip.title or t('cloud_trim.unnamed')}")
            _refresh_dur()
            return True

        self._cloud_trim_load_pending = _load_pending_clip

        def _adjacent_clip(delta: int) -> None:
            next_idx = current_idx[0] + delta
            if 0 <= next_idx < len(self.clips) and _switch_clip(next_idx, current_url[0]):
                self._seek_or_open_browser(current_url[0], current_clip[0].start_time, current_clip[0].title)

        ttk.Button(btn_row, text=t("cloud_trim.previous"), command=lambda: _adjacent_clip(-1)).pack(side="left", padx=3)
        ttk.Button(btn_row, text=t("cloud_trim.next"), command=lambda: _adjacent_clip(1)).pack(side="left", padx=3)

        from ui_theme import THEME_PALETTES, resolve_theme_name as _res_tname

        _pal = THEME_PALETTES.get(_res_tname(self.ui_theme_var.get()), {})
        pin_toggle_btn = tk.Label(
            btn_row,
            text="",
            font=("Microsoft JhengHei UI", 9, "bold"),
            padx=10,
            pady=4,
            relief="solid",
            bd=1,
            cursor="hand2",
        )
        setattr(pin_toggle_btn, "_vtp_keep_colors", True)

        def _sync_pin_btn_style() -> None:
            is_on = bool(pin_top_var.get())
            if is_on:
                pin_toggle_btn.configure(
                    text=tr_text("● 📌 保持置頂：開"),
                    bg=_pal.get("accent", "#2563EB"),
                    fg=_pal.get("accent_fg", "#FFFFFF"),
                )
            else:
                pin_toggle_btn.configure(
                    text=tr_text("○ 📌 保持置頂：關"),
                    bg=_pal.get("card_alt", "#F1F5F9"),
                    fg=_pal.get("muted", "#64748B"),
                )

        def _toggle_pin(_event: object = None) -> None:
            is_on = not bool(pin_top_var.get())
            pin_top_var.set(is_on)
            try:
                dlg.transient("")
                dlg.attributes("-topmost", is_on)
            except Exception:
                pass
            _sync_pin_btn_style()

        def _close_dlg() -> None:
            try:
                if getattr(self, "_cloud_trim_dlg", None) is dlg:
                    self._cloud_trim_dlg = None
                self._cloud_trim_switch_clip = None
                self._cloud_trim_load_pending = None
            except Exception:
                pass
            try:
                if dlg.winfo_exists():
                    dlg.destroy()
            except Exception:
                pass
            try:
                self.after(80, self._return_to_main_after_cloud_trim)
            except Exception:
                pass

        _sync_pin_btn_style()
        pin_toggle_btn.bind("<Button-1>", _toggle_pin)
        pin_toggle_btn.pack(side="left", padx=(0, 6))
        ttk.Button(btn_row, text="取消", command=_close_dlg).pack(side="right")

        dlg.protocol("WM_DELETE_WINDOW", _close_dlg)
        dlg.bind("<Return>", lambda _e: _apply())
        dlg.bind("<Escape>", lambda _e: _close_dlg())
        self._fit_dialog_to_content(
            dlg, min_w=480, max_w=600, min_h=220, max_h=340,
            show=False, position="top_right",
        )

        shown = [False]

        def _show_once_after_browser_handoff() -> None:
            if shown[0] or not dlg.winfo_exists():
                return
            shown[0] = True
            dlg.deiconify()

        if open_browser_now:
            self._seek_or_open_browser(
                vod_url, clip.start_time, clip.title,
                on_complete=_show_once_after_browser_handoff,
            )
        else:
            _show_once_after_browser_handoff()

    def _return_to_main_after_cloud_trim(self) -> None:
        """只在空降微調已關閉時恢復主視窗前景；預覽操作期間不改變層級。"""
        try:
            if not self.winfo_exists():
                return
            if self.state() == "withdrawn":
                self.deiconify()
            elif self.state() == "iconic":
                self.state("normal")
            self.attributes("-topmost", True)
            self.lift()
            self.focus_force()

            def release_topmost() -> None:
                try:
                    self.attributes("-topmost", False)
                    self.lift()
                    self.focus_force()
                except Exception:
                    pass

            self.after(180, release_topmost)
        except Exception:
            pass

    def _bridge_cloud_trim_point(self, payload: dict[str, Any]) -> dict[str, Any]:
        """橋接執行緒只交付純 Python 資料；Tk 讀寫一律排入主執行緒。"""
        target_url = str(payload.get("url") or "")
        target_id = extract_video_id(target_url)
        current_url = str(getattr(self, "_cloud_trim_url", "") or "")
        current_id = extract_video_id(current_url)
        same_stream = bool(target_id and target_id == current_id)
        if not same_stream:
            try:
                same_stream = bool(compute_stream_key(target_url) and compute_stream_key(target_url) == compute_stream_key(current_url))
            except Exception:
                same_stream = False
        dlg = getattr(self, "_cloud_trim_dlg", None)
        if not same_stream or dlg is None:
            return {"ok": True, "synced": False}
        result: dict[str, Any] = {"ok": True, "synced": False}
        done = threading.Event()
        action = str(payload.get("action") or "")
        sec = float(payload.get("time_sec") or 0)

        def apply_point() -> None:
            try:
                if not dlg.winfo_exists():
                    return
                in_var = self._cloud_trim_in_var
                out_var = self._cloud_trim_out_var
                if action == "out":
                    raw_in = in_var.get().strip()
                    in_sec = float(parse_time_to_sec(raw_in))
                    if sec <= in_sec:
                        result.update({"ok": False, "synced": True, "error": tr_log("OUT 必須大於目前 IN，時間點未套用。")})
                        return
                    out_var.set(format_seconds(int(sec)))
                else:
                    in_var.set(format_seconds(int(sec)))
                result.update({"ok": True, "synced": True, "target": "cloud_trim", "action": action, "time_sec": sec})
            except Exception:
                result.update({"ok": True, "synced": False})
            finally:
                done.set()

        try:
            self.after(0, apply_point)
            if not done.wait(0.8):
                return {"ok": True, "synced": False}
        except Exception:
            return {"ok": True, "synced": False}
        return result

    def export_timeline_dialog(self) -> None:
        """將目前勾選的精華片段無損匯出為 FCPXML（Resolve/FCP/PR）或 EDL 專業剪輯時間軸"""
        selected_clips = [c for c in self.clips if c.selected]
        if not selected_clips:
            messagebox.showwarning(tr_log("提示"), tr_log("目前沒有已勾選的精華片段可匯出時間軸！"))
            return
        video_path = Path(self.video_var.get().strip())
        if not video_path.is_file():
            messagebox.showerror(tr_log("錯誤"), tr_log("請先選擇有效的原始直播影片 (.mp4)，才能產生對應的時間軸！"))
            return

        default_dir = self._get_target_clip_dir()
        default_dir.mkdir(parents=True, exist_ok=True)
        default_name = sanitize_filename(self.vod_title_var.get().strip() or video_path.stem)
        save_path = filedialog.asksaveasfilename(
            title="匯出剪輯時間軸（支援 DaVinci Resolve / Premiere / Final Cut Pro）",
            initialdir=str(default_dir),
            initialfile=f"{default_name}.fcpxml",
            defaultextension=".fcpxml",
            filetypes=[
                ("FCPXML 時間軸（DaVinci Resolve / FCP，含爆點 Marker）", "*.fcpxml"),
                ("CMX 3600 EDL 時間軸（Premiere / 通用）", "*.edl"),
            ],
        )
        if not save_path:
            return

        out_path = Path(save_path)
        offset = self.offset_var.get()
        padding = self.padding_var.get()
        proj_title = self.vod_title_var.get().strip() or video_path.stem
        try:
            if out_path.suffix.lower() == ".edl":
                export_clips_to_edl(
                    video_path=video_path,
                    clips=selected_clips,
                    output_path=out_path,
                    global_offset_sec=offset,
                    padding_sec=padding,
                    title=proj_title,
                )
            else:
                export_clips_to_fcpxml(
                    video_path=video_path,
                    clips=selected_clips,
                    output_path=out_path,
                    global_offset_sec=offset,
                    padding_sec=padding,
                    project_name=proj_title,
                )
            self.log(tr_log(f"[匯出時間軸] 已匯出 {len(selected_clips)} 支精華至：{out_path}"))
            self.status_var.set(tr_log(f"✓ 已匯出 {len(selected_clips)} 支精華時間軸：{out_path.name}"))
        except Exception as exc:
            self.log(tr_log(f"[錯誤] 匯出時間軸失敗：{exc}"))
            messagebox.showerror(tr_log("匯出失敗"), str(exc))

    def _refresh_bridge_snapshot(self, schedule_next: bool = True) -> None:
        """只在 Tk 主執行緒讀取 UI 狀態，供橋接伺服器的背景請求安全查詢。"""
        ClipperApp._sync_sheet_window_running_state(self)
        current_url = self._current_vod_url.strip()
        has_live = bool(self._active_live_records_snapshot())
        busy = bool(
            has_live
            or self._step1_running
            or self._batch_running
            or self._generic_dl_running
            or self._media_dl_running
            or self._bridge_stream_running
            or self._bridge_media_active > 0
            or self._vod_cancel_token is not None
        )
        from version import APP_VERSION

        self._bridge_snapshot = {
            "connected": bool(self._bridge_server and self._bridge_server.running),
            "version": APP_VERSION,
            "title": self.vod_title_var.get().strip(),
            "url": current_url,
            "busy": busy,
            "tasks": {
                "analysis": bool(self._step1_running),
                "batch": bool(self._batch_running),
                "video_download": bool(self._generic_dl_running or self._vod_cancel_token is not None or has_live),
                "media_download": bool(self._media_dl_running or self._bridge_media_active > 0),
            },
            "port": int(self.bridge_port_var.get() or DEFAULT_BRIDGE_PORT),
            "browser": self._get_selected_browser() or "",
            "local_only": bool(self.local_only_privacy_var.get()),
            "default_live_quality": _map_generic_quality_to_live_preset(
                self.generic_quality_var.get() if hasattr(self, "generic_quality_var") else ""
            ),
            "clips_dir": self.out_dir_var.get().strip() if hasattr(self, "out_dir_var") else "",
            "whisper_device": str(self.whisper_device_var.get() or "auto").strip() if hasattr(self, "whisper_device_var") else "auto",
            "llm_provider": str(self.llm_provider_var.get() or "gemini").strip() if hasattr(self, "llm_provider_var") else "gemini",
            "llm_base_url": str(self.llm_base_url_var.get() or "").strip() if hasattr(self, "llm_base_url_var") else "",
            "sheet_has_webhook": bool(str(self.sheet_webhook_url_var.get() or "").strip()) if hasattr(self, "sheet_webhook_url_var") else False,
        }
        if schedule_next and self.winfo_exists():
            self._bridge_status_after_id = self.after(1000, self._refresh_bridge_snapshot)

    def _get_bridge_detailed_status(self) -> dict[str, Any]:
        """執行緒安全快照：供 GET /api/status 回傳進行中直播側錄、VOD 狀態與佇列數量。"""
        now_ts = time.time()
        live_snap = self._active_live_records_snapshot()
        active_lives: List[dict[str, Any]] = []
        for item in live_snap:
            started_at = float(item.get("started_at") or now_ts)
            active_lives.append(
                {
                    "stream_key": str(item.get("stream_key") or ""),
                    "url": str(item.get("url") or ""),
                    "title": str(item.get("title") or item.get("url") or "進行中直播"),
                    "elapsed_sec": max(0, int(now_ts - started_at)),
                }
            )

        with self._generic_queue_lock:
            tasks_snap = list(self._generic_tasks)

        queued_count = sum(1 for t in tasks_snap if t.status in ("探測中", "排隊中", "已暫停"))
        queued_count += len(self._bridge_stream_queue)

        with self._bridge_stream_lock:
            stream_q_snap = list(self._bridge_stream_queue)
            stream_cur_url = str(self._bridge_stream_current_url or "")
            stream_cur_title = str(getattr(self, "_bridge_stream_current_title", "") or "")

        active_live_urls = {str(it.get("url") or "").strip().casefold() for it in active_lives if it.get("url")}
        active_live_vids = {
            vid for it in active_lives
            for vid in (extract_video_id(str(it.get("url") or "")),)
            if vid
        }

        def _matches_active_live(candidate_url: str) -> bool:
            u_norm = str(candidate_url or "").strip().casefold()
            if not u_norm:
                return False
            if u_norm in active_live_urls:
                return True
            vid = extract_video_id(candidate_url)
            return bool(vid and vid in active_live_vids)

        active_vod: Optional[dict[str, Any]] = None
        running_task = next((t for t in tasks_snap if t.status == "下載中"), None)
        paused_task = next((t for t in tasks_snap if t.status == "已暫停"), None)
        analysis_target_title = str(getattr(self, "_active_analysis_title", "") or "").strip()
        analysis_target_url = str(getattr(self, "_active_analysis_url", "") or "").strip()
        vod_target_title = str(getattr(self, "_active_vod_task_title", "") or "").strip()
        vod_target_url = str(getattr(self, "_active_vod_task_url", "") or "").strip()
        if running_task is not None:
            active_vod = {
                "title": str(running_task.display_name or running_task.custom_name or running_task.url or "影片下載任務"),
                "status": "下載中",
                "url": str(running_task.url or ""),
            }
        elif self._vod_cancel_token is not None or self._bridge_stream_running or self._step1_running or self._batch_running:
            # 單一真實來源：一律取當前執行中任務的真實標題／網址，嚴禁回退抓取分頁 1 殘留舊檔名
            if analysis_target_title or (self._step1_running and not self._bridge_stream_running and self._vod_cancel_token is None):
                cur_url = analysis_target_url or stream_cur_url or vod_target_url or str(self._current_vod_url or "")
                cur_title = analysis_target_title or stream_cur_title or vod_target_title or cur_url or "直播分析／下載任務"
            elif self._bridge_stream_running:
                cur_url = stream_cur_url or vod_target_url
                cur_title = stream_cur_title or vod_target_title or cur_url or "直播分析／下載任務"
            elif self._vod_cancel_token is not None:
                cur_url = vod_target_url or stream_cur_url
                cur_title = vod_target_title or stream_cur_title or cur_url or "直播分析／下載任務"
            else:
                cur_url = str(self._current_vod_url or "")
                cur_title = str(self._bridge_snapshot.get("title") or cur_url or "批次處理任務")

            # 若該任務已進入平行直播側錄池（已在 active_lives 顯示）且尚未進入本機分析／切片階段，不重複顯示假的一條龍列
            is_dup_live = bool(active_lives) and not analysis_target_title and (
                _matches_active_live(cur_url)
                or (not cur_url and self._bridge_stream_running)
            )
            if not is_dup_live:
                if self._vod_cancel_token is not None:
                    vod_status = "下載中"
                elif analysis_target_title or self._bridge_stream_running or self._step1_running:
                    vod_status = "一條龍／分析處理中"
                else:
                    vod_status = "批次處理中"
                active_vod = {
                    "title": cur_title,
                    "status": vod_status,
                    "url": cur_url,
                }
        elif paused_task is not None:
            active_vod = {
                "title": str(paused_task.display_name or paused_task.custom_name or paused_task.url or "影片下載任務"),
                "status": "已暫停禮讓直播",
                "url": str(paused_task.url or ""),
            }

        queued_urls: List[dict[str, str]] = []
        for item in stream_q_snap:
            queued_urls.append(
                {
                    "url": str(item.get("url") or ""),
                    "action": "analyze_no_download" if item.get("mode") == "assets_analyze" else "load_stream",
                    "status": "排隊中",
                }
            )
        for t_item in tasks_snap:
            if t_item.status in ("探測中", "排隊中", "已暫停"):
                queued_urls.append(
                    {
                        "url": str(t_item.url or ""),
                        "action": "download_video",
                        "status": str(t_item.status or "排隊中"),
                    }
                )

        clips_cnt = len(self.clips) if isinstance(getattr(self, "clips", None), list) else 0
        analysis_running = bool(
            analysis_target_title
            or (self._step1_running and not (bool(active_lives) and _matches_active_live(stream_cur_url or vod_target_url)))
            or (self._bridge_stream_running and not (bool(active_lives) and _matches_active_live(stream_cur_url)))
        )
        analysis_url = analysis_target_url or stream_cur_url or str(self._current_vod_url or "")
        active_analysis: dict[str, Any] = {
            "running": analysis_running,
            "url": analysis_url,
            "status": "分析中" if analysis_running else ("已有候選精華" if clips_cnt > 0 else "閒置"),
            "clips_count": clips_cnt,
        }

        busy = bool(active_lives or active_vod or self._bridge_snapshot.get("busy"))
        lang_locked = bool(self._has_any_active_background_task())
        return {
            "connected": bool(self._bridge_server and self._bridge_server.running),
            "busy": busy,
            "language_locked": lang_locked,
            "active_lives": active_lives,
            "active_vod": active_vod,
            "queued_count": queued_count,
            "queued_urls": queued_urls[:10],
            "active_analysis": active_analysis,
            "ui_language": get_language(),
        }

    def _get_bridge_highlights_snapshot(self) -> dict[str, Any]:
        """純唯讀執行緒安全快照：供 GET /api/highlights 與 MCP vtpulse_get_highlights 讀取目前候選精華時間軸。"""
        clips_snap = list(self.clips) if isinstance(getattr(self, "clips", None), list) else []
        highlights: List[dict[str, Any]] = []
        for idx, clip in enumerate(clips_snap, start=1):
            start_sec = float(getattr(clip, "start_time", getattr(clip, "start_sec", 0.0)) or 0.0)
            end_sec = float(getattr(clip, "end_time", getattr(clip, "end_sec", 0.0)) or 0.0)
            summary_txt = str(format_clip_summary(clip) or "").strip() or str(
                getattr(clip, "reason", "") or getattr(clip, "summary", "") or ""
            )
            highlights.append(
                {
                    "index": idx,
                    "start_sec": round(start_sec, 2),
                    "end_sec": round(end_sec, 2),
                    "start_time": format_seconds(int(max(0.0, start_sec))),
                    "end_time": format_seconds(int(max(0.0, end_sec))),
                    "title": str(getattr(clip, "title", "") or ""),
                    "reason": summary_txt,
                    "selected": bool(getattr(clip, "selected", True)),
                }
            )
        return {
            "url": str(self._current_vod_url or ""),
            "title": str(self._bridge_snapshot.get("title") or ""),
            "highlights": highlights,
        }

    def _bridge_list_library(self, params: dict[str, Any]) -> dict[str, Any]:
        """唯讀查詢本機已下載／已側錄直播庫（彙整直播庫索引與 download_history.json，嚴禁碰 Tkinter 元件與洩漏本機路徑）。"""
        from media_ops import collect_library_summary

        root = Path(__file__).resolve().parent
        downloads_dir = root / "downloads"
        clips_raw = str(self._bridge_snapshot.get("clips_dir") or "").strip()
        clips_base = Path(clips_raw) if clips_raw else (root / "clips")
        query = str((params or {}).get("query") or "").strip()
        try:
            limit = int((params or {}).get("limit", 50))
        except (TypeError, ValueError):
            limit = 50
        ext_records = dict(getattr(self, "external_vod_records", {}) or {})
        overrides = dict(getattr(self, "vod_library_overrides", {}) or {})
        return collect_library_summary(
            downloads_dir,
            clips_base,
            external_records=ext_records,
            entry_overrides=overrides,
            download_history_path=DOWNLOAD_HISTORY_PATH,
            query=query,
            limit=limit,
        )

    def _bridge_is_tab1_busy(self) -> bool:
        """執行緒安全檢查分頁 1 是否正在進行下載、Step 1 分析、Step 2 切片或批次佇列。"""
        return bool(
            getattr(self, "_step1_running", False)
            or getattr(self, "_step2_running", False)
            or getattr(self, "_batch_running", False)
            or getattr(self, "_vod_cancel_token", None) is not None
            or getattr(self, "_bridge_stream_running", False)
        )

    def _bridge_get_downloads_dir(self) -> Path:
        return Path(__file__).resolve().parent / "downloads"

    def _bridge_scan_library_entries(self) -> List[LocalVodEntry]:
        """於背景執行緒安全掃描本機直播庫（不碰任何 Tkinter 變數）。"""
        root = Path(__file__).resolve().parent
        downloads_dir = self._bridge_get_downloads_dir()
        clips_raw = str(self._bridge_snapshot.get("clips_dir") or "").strip()
        clips_base = Path(clips_raw) if clips_raw else (root / "clips")
        ext_records = dict(getattr(self, "external_vod_records", {}) or {})
        overrides = dict(getattr(self, "vod_library_overrides", {}) or {})
        return scan_local_vod_library(
            downloads_dir,
            clips_base,
            external_records=ext_records,
            entry_overrides=overrides,
        )

    def _bridge_search_transcripts(self, params: dict[str, Any]) -> dict[str, Any]:
        """唯讀跨場搜尋本機字幕與聊天室彈幕（複用 keyword_search.py，絕不洩漏實體路徑）。"""
        from keyword_search import search_library_transcripts

        entries = self._bridge_scan_library_entries()
        tr_cache = dict(getattr(self, "transcript_cache", {}) or {})
        return search_library_transcripts(
            query=str((params or {}).get("query") or ""),
            entries=entries,
            stream_key=str((params or {}).get("stream_key") or ""),
            source=str((params or {}).get("source") or "all"),
            limit=int((params or {}).get("limit", 20) or 20),
            transcript_cache=tr_cache,
        )

    def _bridge_get_transcript(self, params: dict[str, Any]) -> dict[str, Any]:
        """唯讀依 stream_key 讀取該場次字幕／逐字稿片段（支援區間與分頁，絕不洩漏實體路徑）。"""
        from keyword_search import find_library_entry_by_stream_key, get_entry_transcript_segments

        sk = str((params or {}).get("stream_key") or "").strip()
        entries = self._bridge_scan_library_entries()
        entry = find_library_entry_by_stream_key(entries, sk)
        if entry is None:
            return {
                "ok": False,
                "not_found": True,
                "http_status": 404,
                "error": t("mcp_pipeline.err_stream_not_found"),
            }
        tr_cache = dict(getattr(self, "transcript_cache", {}) or {})
        return get_entry_transcript_segments(
            entry,
            stream_key=sk,
            start_sec=(params or {}).get("start_sec"),
            end_sec=(params or {}).get("end_sec"),
            offset=int((params or {}).get("offset", 0) or 0),
            limit=int((params or {}).get("limit", 80) or 80),
            transcript_cache=tr_cache,
        )

    def _bridge_load_vod(self, payload: dict[str, Any]) -> dict[str, Any]:
        """依 stream_key 從本機直播庫載入場次至分頁 1（透過 after(0, ...) 於主執行緒安全執行）。"""
        from keyword_search import (
            _clean_transcript_text,
            collect_entry_sub_files,
            find_library_entry_by_stream_key,
            resolve_entry_stream_key,
        )

        sk = str((payload or {}).get("stream_key") or "").strip()
        if self._bridge_is_tab1_busy():
            return {
                "ok": False,
                "busy": True,
                "http_status": 409,
                "error": t("mcp_pipeline.err_tab1_busy"),
            }
        entries = self._bridge_scan_library_entries()
        entry = find_library_entry_by_stream_key(entries, sk)
        if entry is None:
            return {
                "ok": False,
                "not_found": True,
                "http_status": 404,
                "error": t("mcp_pipeline.err_stream_not_found"),
            }

        done = threading.Event()
        result_box: dict[str, Any] = {}

        def _do_load() -> None:
            try:
                if getattr(self, "_shutdown_started", False):
                    result_box["res"] = {"ok": False, "error": t("mcp_pipeline.err_app_closing")}
                    return
                if self._bridge_is_tab1_busy():
                    result_box["res"] = {
                        "ok": False,
                        "busy": True,
                        "http_status": 409,
                        "error": t("mcp_pipeline.err_tab1_busy"),
                    }
                    return
                self.load_vod_entry_from_library(entry, silent=True)
                self._refresh_bridge_snapshot(schedule_next=False)
                resolved_sk = resolve_entry_stream_key(entry) or sk
                result_box["res"] = {
                    "ok": True,
                    "stream_key": _clean_transcript_text(resolved_sk, 200),
                    "title": _clean_transcript_text(entry.title or entry.folder_name, 200),
                    "streamer": _clean_transcript_text(entry.uploader, 100),
                    "has_video": bool(entry.video_path and entry.video_path.is_file()),
                    "has_chat": bool(entry.chat_path and entry.chat_path.is_file()),
                    "has_subtitle": bool(collect_entry_sub_files(entry)),
                    "clips_count": len(self.clips) if isinstance(getattr(self, "clips", None), list) else 0,
                }
            except Exception as exc:
                result_box["res"] = {
                    "ok": False,
                    "http_status": 500,
                    "error": _clean_transcript_text(str(exc), 240) or t("mcp_pipeline.err_load_failed"),
                }
            finally:
                done.set()

        try:
            self.after(0, _do_load)
        except (tk.TclError, RuntimeError):
            return {"ok": False, "http_status": 500, "error": t("mcp_pipeline.err_app_closing")}
        if not done.wait(timeout=5.0):
            return {"ok": False, "http_status": 504, "error": t("mcp_pipeline.err_ui_timeout")}
        return result_box.get("res") or {"ok": False, "error": t("mcp_pipeline.err_load_failed")}

    def _bridge_edit_highlights(self, payload: dict[str, Any]) -> dict[str, Any]:
        """統一新增／更新／移除分頁 1 候選精華列（絕不刪除任何磁碟檔案，透過 after(0, ...) 刷新 Treeview）。"""
        from keyword_search import _clean_transcript_text

        action = str((payload or {}).get("action") or "").strip().lower()
        if action not in ("add", "update", "remove"):
            return {"ok": False, "http_status": 400, "error": t("mcp_pipeline.err_invalid_action")}

        done = threading.Event()
        result_box: dict[str, Any] = {}

        def _do_edit() -> None:
            try:
                if getattr(self, "_shutdown_started", False):
                    result_box["res"] = {"ok": False, "error": t("mcp_pipeline.err_app_closing")}
                    return
                if not isinstance(getattr(self, "clips", None), list):
                    self.clips = []

                if action == "add":
                    s_sec = float(payload["start_sec"])
                    e_sec = float(payload["end_sec"])
                    if not (math.isfinite(s_sec) and math.isfinite(e_sec)) or s_sec < 0.0 or e_sec <= s_sec:
                        result_box["res"] = {"ok": False, "http_status": 400, "error": t("mcp_pipeline.err_invalid_range")}
                        return
                    title_clean = _clean_transcript_text(payload.get("title"), 200)
                    if not title_clean:
                        result_box["res"] = {"ok": False, "http_status": 400, "error": t("mcp_pipeline.err_title_required")}
                        return
                    reason_clean = _clean_transcript_text(payload.get("reason"), 500)
                    sel_flag = True if payload.get("selected") is None else bool(payload.get("selected"))
                    if hasattr(self, "_push_clip_undo"):
                        self._push_clip_undo()
                    new_clip = HighlightClip(
                        is_highlight=True,
                        start_time=round(s_sec, 2),
                        end_time=round(e_sec, 2),
                        title=title_clean,
                        reason=reason_clean,
                        peak_sec=int((s_sec + e_sec) // 2),
                        selected=sel_flag,
                        manual_trimmed=True,
                    )
                    self.clips.append(new_clip)
                elif action == "update":
                    idx = int(payload.get("index") or 0)
                    if idx < 1 or idx > len(self.clips):
                        result_box["res"] = {
                            "ok": False,
                            "not_found": True,
                            "http_status": 404,
                            "error": t("mcp_pipeline.err_index_out_of_range", index=idx, count=len(self.clips)),
                        }
                        return
                    clip = self.clips[idx - 1]
                    cur_s = float(getattr(clip, "start_time", 0.0) or 0.0)
                    cur_e = float(getattr(clip, "end_time", 0.0) or 0.0)
                    new_s = float(payload["start_sec"]) if "start_sec" in payload else cur_s
                    new_e = float(payload["end_sec"]) if "end_sec" in payload else cur_e
                    if not (math.isfinite(new_s) and math.isfinite(new_e)) or new_s < 0.0 or new_e <= new_s:
                        result_box["res"] = {"ok": False, "http_status": 400, "error": t("mcp_pipeline.err_invalid_range")}
                        return
                    if hasattr(self, "_push_clip_undo"):
                        self._push_clip_undo()
                    if "start_sec" in payload or "end_sec" in payload:
                        clip.start_time = round(new_s, 2)
                        clip.end_time = round(new_e, 2)
                        clip.peak_sec = int((new_s + new_e) // 2)
                        clip.manual_trimmed = True
                    if "title" in payload:
                        t_clean = _clean_transcript_text(payload.get("title"), 200)
                        if not t_clean:
                            result_box["res"] = {"ok": False, "http_status": 400, "error": t("mcp_pipeline.err_title_required")}
                            return
                        clip.title = t_clean
                    if "reason" in payload:
                        clip.reason = _clean_transcript_text(payload.get("reason"), 500)
                        clip.setup = ""
                        clip.punchline = ""
                    if "selected" in payload:
                        clip.selected = bool(payload.get("selected"))
                else:
                    # remove：僅從候選清單移除列，絕不刪除任何硬碟實體檔案
                    idx = int(payload.get("index") or 0)
                    if idx < 1 or idx > len(self.clips):
                        result_box["res"] = {
                            "ok": False,
                            "not_found": True,
                            "http_status": 404,
                            "error": t("mcp_pipeline.err_index_out_of_range", index=idx, count=len(self.clips)),
                        }
                        return
                    if hasattr(self, "_push_clip_undo"):
                        self._push_clip_undo()
                    self.clips.pop(idx - 1)
                    if getattr(self, "_selected_clip_idx", None) is not None and self._selected_clip_idx >= len(self.clips):
                        self._selected_clip_idx = (len(self.clips) - 1) if self.clips else None

                if hasattr(self, "_refresh_clip_tree"):
                    self._refresh_clip_tree(sync_sheet=False)
                if hasattr(self, "_sync_ui_button_states"):
                    self._sync_ui_button_states()
                snap = self._get_bridge_highlights_snapshot()
                result_box["res"] = {
                    "ok": True,
                    "action": action,
                    "count": len(snap.get("highlights") or []),
                    "highlights": snap.get("highlights") or [],
                }
            except Exception as exc:
                result_box["res"] = {
                    "ok": False,
                    "http_status": 500,
                    "error": _clean_transcript_text(str(exc), 240) or t("mcp_pipeline.err_edit_failed"),
                }
            finally:
                done.set()

        try:
            self.after(0, _do_edit)
        except (tk.TclError, RuntimeError):
            return {"ok": False, "http_status": 500, "error": t("mcp_pipeline.err_app_closing")}
        if not done.wait(timeout=5.0):
            return {"ok": False, "http_status": 504, "error": t("mcp_pipeline.err_ui_timeout")}
        return result_box.get("res") or {"ok": False, "error": t("mcp_pipeline.err_edit_failed")}

    def _bridge_run_analysis(self, payload: dict[str, Any]) -> dict[str, Any]:
        """非同步啟動分頁 1 Step 1 分析（嚴守僅本機模式護欄與忙碌攔截，不阻塞橋接伺服器）。"""
        from keyword_search import _clean_transcript_text

        mode = str((payload or {}).get("mode") or "default").strip().lower() or "default"
        if mode not in ("default", "hotspot_only", "songs_only", "songs_and_highlights"):
            return {"ok": False, "http_status": 400, "error": t("mcp_pipeline.err_invalid_mode")}

        done = threading.Event()
        result_box: dict[str, Any] = {}

        def _prepare_and_start() -> None:
            try:
                if getattr(self, "_shutdown_started", False):
                    result_box["res"] = {"ok": False, "error": t("mcp_pipeline.err_app_closing")}
                    return
                if self._bridge_is_tab1_busy():
                    result_box["res"] = {
                        "ok": False,
                        "busy": True,
                        "http_status": 409,
                        "error": t("mcp_pipeline.err_tab1_busy"),
                    }
                    return
                video_str = self.video_var.get().strip() if hasattr(self, "video_var") else ""
                chat_str = self.chat_var.get().strip() if hasattr(self, "chat_var") else ""
                has_video = bool(video_str and Path(video_str).is_file())
                has_chat = bool(chat_str and Path(chat_str).is_file())
                has_heatmap = bool(getattr(self, "_current_heatmap", None))
                if not has_video and not has_chat and not has_heatmap:
                    result_box["res"] = {
                        "ok": False,
                        "http_status": 400,
                        "error": t("mcp_pipeline.err_no_media_loaded"),
                    }
                    return

                run_params = self._snapshot_pipeline_params()
                is_local_only = bool(run_params.get("local_only")) or (
                    os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
                )
                run_params["local_only"] = is_local_only
                if is_local_only:
                    run_params["song_lyrics_fallback"] = False

                effective_mode = mode
                fallback_reason = ""
                if mode == "hotspot_only":
                    run_params["split_singing_songs"] = False
                    run_params["songs_only_mode"] = False
                    run_params["hotspot_only_mode"] = True
                    run_params["hotspot_only_reason"] = "mcp_requested"
                elif mode == "songs_only":
                    run_params["split_singing_songs"] = True
                    run_params["songs_only_mode"] = True
                else:
                    if mode == "songs_and_highlights":
                        run_params["split_singing_songs"] = True
                        run_params["songs_only_mode"] = False
                    else:
                        run_params["split_singing_songs"] = False
                        run_params["songs_only_mode"] = False
                    llm_ready, llm_reason = self._check_llm_availability(params_override=run_params)
                    if not llm_ready:
                        run_params["hotspot_only_mode"] = True
                        run_params["hotspot_only_reason"] = llm_reason
                        fallback_reason = llm_reason
                        effective_mode = "hotspot_only" if mode == "default" else "songs_and_hotspot_only"

                if hasattr(self, "_step1_cancel_event"):
                    self._step1_cancel_event.clear()
                self._set_step1_running(True)

                def _work() -> None:
                    try:
                        if not self._prepare_duplicate_clip_policy(background=True, params_override=run_params):
                            return
                        if hasattr(self, "_step1_cancel_event") and self._step1_cancel_event.is_set():
                            return
                        if not self._do_rust_scan(params_override=run_params):
                            return
                        if hasattr(self, "_step1_cancel_event") and self._step1_cancel_event.is_set():
                            return
                        self._do_gemini_analysis(params_override=run_params, allow_hotspot_fallback=True)
                    finally:
                        self._set_step1_running(False)

                self._run_in_thread(_work)
                msg = (
                    t("mcp_pipeline.analysis_queued_local_fallback")
                    if fallback_reason == "local_only_blocked"
                    else t("mcp_pipeline.analysis_queued", mode=effective_mode)
                )
                result_box["res"] = {
                    "ok": True,
                    "queued": True,
                    "mode": mode,
                    "effective_mode": effective_mode,
                    "local_only": is_local_only,
                    "fallback_reason": fallback_reason,
                    "message": msg,
                }
            except Exception as exc:
                self._set_step1_running(False)
                result_box["res"] = {
                    "ok": False,
                    "http_status": 500,
                    "error": _clean_transcript_text(str(exc), 240) or t("mcp_pipeline.err_analysis_failed"),
                }
            finally:
                done.set()

        try:
            self.after(0, _prepare_and_start)
        except (tk.TclError, RuntimeError):
            return {"ok": False, "http_status": 500, "error": t("mcp_pipeline.err_app_closing")}
        if not done.wait(timeout=5.0):
            return {"ok": False, "http_status": 504, "error": t("mcp_pipeline.err_ui_timeout")}
        return result_box.get("res") or {"ok": False, "error": t("mcp_pipeline.err_analysis_failed")}

    def _bridge_export_clips(self, payload: dict[str, Any]) -> dict[str, Any]:
        """觸發分頁 1 Step 2 切片或匯出 NLE 時間軸（嚴禁自訂輸出路徑，僅回傳邏輯檔名）。"""
        from keyword_search import _clean_transcript_text

        fmt = str((payload or {}).get("format") or "clips").strip().lower() or "clips"
        if fmt not in ("clips", "fcpxml", "edl"):
            return {"ok": False, "http_status": 400, "error": t("mcp_pipeline.err_invalid_format")}

        done = threading.Event()
        prep_box: dict[str, Any] = {}

        def _prepare() -> None:
            try:
                if getattr(self, "_shutdown_started", False):
                    prep_box["res"] = {"ok": False, "error": t("mcp_pipeline.err_app_closing")}
                    return
                if self._bridge_is_tab1_busy():
                    prep_box["res"] = {
                        "ok": False,
                        "busy": True,
                        "http_status": 409,
                        "error": t("mcp_pipeline.err_tab1_busy"),
                    }
                    return
                clips_list = list(self.clips) if isinstance(getattr(self, "clips", None), list) else []
                selected_clips = [c for c in clips_list if getattr(c, "selected", False)]
                if not selected_clips:
                    prep_box["res"] = {
                        "ok": False,
                        "http_status": 400,
                        "error": t("mcp_pipeline.err_no_selected_clips"),
                    }
                    return

                cut_params = self._snapshot_pipeline_params()
                video_str = str(cut_params.get("video_path") or "").strip()
                video_path = Path(video_str) if video_str else Path()
                has_local_video = bool(
                    video_path.is_file()
                    and video_path.suffix.lower()
                    in {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".m4v", ".avi", ".mpg", ".mpeg", ".m2ts"}
                )
                has_local_audio = bool(
                    video_path.is_file()
                    and video_path.suffix.lower() in {".mp3", ".m4a", ".wav", ".opus", ".m4b", ".aac", ".flac"}
                )

                if fmt in ("fcpxml", "edl"):
                    if not video_path.is_file():
                        prep_box["res"] = {
                            "ok": False,
                            "http_status": 400,
                            "error": t("mcp_pipeline.err_timeline_needs_video"),
                        }
                        return
                    out_dir = self._get_target_clip_dir(params_override=cut_params)
                    proj_title = str(cut_params.get("vod_title") or "").strip() or video_path.stem
                    safe_name = sanitize_filename(proj_title) or "timeline"
                    prep_box["nle_job"] = {
                        "fmt": fmt,
                        "video_path": video_path,
                        "selected_clips": selected_clips,
                        "out_path": out_dir / f"{safe_name}.{fmt}",
                        "offset": float(cut_params.get("offset", 0.0) or 0.0),
                        "padding": float(cut_params.get("padding", 3.0) or 0.0),
                        "proj_title": proj_title,
                    }
                    return

                # fmt == "clips"
                if not has_local_video and not has_local_audio and not str(cut_params.get("vod_url") or "").strip():
                    prep_box["res"] = {
                        "ok": False,
                        "http_status": 400,
                        "error": t("mcp_pipeline.err_no_media_loaded"),
                    }
                    return
                self._step2_running = True

                def _cut_worker() -> None:
                    try:
                        self._do_ffmpeg_cut(params_override=cut_params, background=True)
                    finally:
                        try:
                            self.after(0, lambda: setattr(self, "_step2_running", False))
                        except (tk.TclError, RuntimeError):
                            self._step2_running = False

                self._run_in_thread(_cut_worker)
                prep_box["res"] = {
                    "ok": True,
                    "queued": True,
                    "format": "clips",
                    "status": "running",
                    "selected_count": len(selected_clips),
                    "filename": "",
                    "message": t("mcp_pipeline.clips_export_queued", count=len(selected_clips)),
                }
            except Exception as exc:
                prep_box["res"] = {
                    "ok": False,
                    "http_status": 500,
                    "error": _clean_transcript_text(str(exc), 240) or t("mcp_pipeline.err_export_failed"),
                }
            finally:
                done.set()

        try:
            self.after(0, _prepare)
        except (tk.TclError, RuntimeError):
            return {"ok": False, "http_status": 500, "error": t("mcp_pipeline.err_app_closing")}
        if not done.wait(timeout=5.0):
            return {"ok": False, "http_status": 504, "error": t("mcp_pipeline.err_ui_timeout")}
        if "res" in prep_box:
            return prep_box["res"]

        job = prep_box.get("nle_job")
        if not isinstance(job, dict):
            return {"ok": False, "error": t("mcp_pipeline.err_export_failed")}

        out_path: Path = job["out_path"]
        try:
            if job["fmt"] == "edl":
                export_clips_to_edl(
                    video_path=job["video_path"],
                    clips=job["selected_clips"],
                    output_path=out_path,
                    global_offset_sec=job["offset"],
                    padding_sec=job["padding"],
                    title=job["proj_title"],
                )
            else:
                export_clips_to_fcpxml(
                    video_path=job["video_path"],
                    clips=job["selected_clips"],
                    output_path=out_path,
                    global_offset_sec=job["offset"],
                    padding_sec=job["padding"],
                    project_name=job["proj_title"],
                )
            log_line = tr_log(f"[MCP 匯出時間軸] 已匯出 {len(job['selected_clips'])} 支精華：{out_path.name}")
            try:
                self.after(0, lambda m=log_line: self.log(m))
            except (tk.TclError, RuntimeError):
                pass
            return {
                "ok": True,
                "queued": False,
                "format": job["fmt"],
                "status": "exported",
                "exported_count": len(job["selected_clips"]),
                "filename": _clean_transcript_text(out_path.name, 200),
                "message": t("mcp_pipeline.timeline_exported", count=len(job["selected_clips"]), filename=out_path.name),
            }
        except Exception as exc:
            return {
                "ok": False,
                "http_status": 500,
                "error": _clean_transcript_text(str(exc), 240) or t("mcp_pipeline.err_export_failed"),
            }

    def _bridge_separate_vocals(self, payload: dict[str, Any]) -> dict[str, Any]:
        """依 stream_key（或分頁 2 邏輯佇列索引 queue:<N>）安全排入人聲／背景分離佇列。"""
        from keyword_search import (
            _clean_transcript_text,
            find_library_entry_by_stream_key,
            resolve_entry_stream_key,
        )
        import vocal_separator as _vsep_mod

        sk = str((payload or {}).get("stream_key") or "").strip()
        vtab = getattr(self, "vocal_sep_tab", None)
        if vtab is None:
            return {"ok": False, "http_status": 501, "error": t("mcp_p2.err_vsep_unavailable")}

        snap_local = bool(self._bridge_snapshot.get("local_only")) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        if not _vsep_mod.is_separator_installed():
            err_key = "mcp_p2.err_vsep_not_installed_local_only" if snap_local else "mcp_p2.err_vsep_not_installed"
            return {
                "ok": False,
                "local_only_blocked": snap_local,
                "http_status": 403 if snap_local else 400,
                "error": t(err_key),
            }

        is_queue_ref = sk.lower().startswith("queue:")
        lib_entry: Optional[LocalVodEntry] = None
        if not is_queue_ref:
            entries = self._bridge_scan_library_entries()
            lib_entry = find_library_entry_by_stream_key(entries, sk)
            if lib_entry is None or lib_entry.video_path is None or not lib_entry.video_path.is_file():
                return {
                    "ok": False,
                    "not_found": True,
                    "http_status": 404,
                    "error": t("mcp_pipeline.err_stream_not_found"),
                }

        done = threading.Event()
        result_box: dict[str, Any] = {}

        def _do_vsep() -> None:
            try:
                if getattr(self, "_shutdown_started", False):
                    result_box["res"] = {"ok": False, "error": t("mcp_pipeline.err_app_closing")}
                    return
                if bool(getattr(vtab, "_running", False)) or bool(getattr(vtab, "_installing", False)):
                    result_box["res"] = {
                        "ok": False,
                        "busy": True,
                        "http_status": 409,
                        "error": t("mcp_p2.err_vsep_busy"),
                    }
                    return

                is_local_only = bool(
                    getattr(self, "local_only_privacy_var", None) and self.local_only_privacy_var.get()
                ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")

                target_path: Optional[Path] = None
                resolved_sk = sk
                if is_queue_ref:
                    raw_idx = sk.split(":", 1)[1].strip()
                    q_items = list(getattr(vtab, "_items", []) or [])
                    if not raw_idx.isdigit():
                        result_box["res"] = {
                            "ok": False,
                            "not_found": True,
                            "http_status": 404,
                            "error": t("mcp_pipeline.err_stream_not_found"),
                        }
                        return
                    q_idx = int(raw_idx)
                    if q_idx < 1 or q_idx > len(q_items):
                        result_box["res"] = {
                            "ok": False,
                            "not_found": True,
                            "http_status": 404,
                            "error": t("mcp_pipeline.err_stream_not_found"),
                        }
                        return
                    target_path = Path(q_items[q_idx - 1].path)
                    if not target_path.is_file():
                        result_box["res"] = {
                            "ok": False,
                            "not_found": True,
                            "http_status": 404,
                            "error": t("mcp_pipeline.err_stream_not_found"),
                        }
                        return
                else:
                    assert lib_entry is not None and lib_entry.video_path is not None
                    target_path = Path(lib_entry.video_path)
                    resolved_sk = resolve_entry_stream_key(lib_entry) or sk

                if "stem_mode" in payload and hasattr(vtab, "stem_mode_var"):
                    vtab.stem_mode_var.set(str(payload["stem_mode"]).lower())
                if "output_format" in payload and hasattr(vtab, "output_format_var"):
                    vtab.output_format_var.set(str(payload["output_format"]).upper())
                if "dereverb" in payload and hasattr(vtab, "chain_deverb_var"):
                    vtab.chain_deverb_var.set(bool(payload["dereverb"]))

                if not is_queue_ref:
                    vtab.add_paths([target_path], source_label="MCP")
                vtab._start_run()

                eff_stem = str(vtab.stem_mode_var.get() if hasattr(vtab, "stem_mode_var") else "both").lower()
                eff_fmt = str(vtab.output_format_var.get() if hasattr(vtab, "output_format_var") else "WAV").lower()
                eff_deverb = bool(vtab.chain_deverb_var.get()) if hasattr(vtab, "chain_deverb_var") else False
                fname = _clean_transcript_text(target_path.name, 200)
                result_box["res"] = {
                    "ok": True,
                    "queued": True,
                    "stream_key": _clean_transcript_text(resolved_sk, 200),
                    "filename": fname,
                    "stem_mode": eff_stem,
                    "output_format": eff_fmt,
                    "dereverb": eff_deverb,
                    "local_only": is_local_only,
                    "message": t("mcp_p2.vsep_queued", filename=fname),
                }
            except Exception as exc:
                result_box["res"] = {
                    "ok": False,
                    "http_status": 500,
                    "error": _clean_transcript_text(str(exc), 240) or t("mcp_p2.err_vsep_failed"),
                }
            finally:
                done.set()

        try:
            self.after(0, _do_vsep)
        except (tk.TclError, RuntimeError):
            return {"ok": False, "http_status": 500, "error": t("mcp_pipeline.err_app_closing")}
        if not done.wait(timeout=5.0):
            return {"ok": False, "http_status": 504, "error": t("mcp_pipeline.err_ui_timeout")}
        return result_box.get("res") or {"ok": False, "error": t("mcp_p2.err_vsep_failed")}

    def _bridge_transcribe(self, payload: dict[str, Any]) -> dict[str, Any]:
        """依 stream_key 安全排入分頁 3 轉 SRT 字幕／語者分離佇列（嚴守僅本機模式與離線語者引擎檢查）。"""
        from keyword_search import (
            _clean_transcript_text,
            find_library_entry_by_stream_key,
            resolve_entry_stream_key,
        )

        sk = str((payload or {}).get("stream_key") or "").strip()
        entries = self._bridge_scan_library_entries()
        entry = find_library_entry_by_stream_key(entries, sk)
        if entry is None or entry.video_path is None or not entry.video_path.is_file():
            return {
                "ok": False,
                "not_found": True,
                "http_status": 404,
                "error": t("mcp_pipeline.err_stream_not_found"),
            }
        media_path = Path(entry.video_path)
        resolved_sk = resolve_entry_stream_key(entry) or sk

        done = threading.Event()
        result_box: dict[str, Any] = {}

        def _do_transcribe() -> None:
            try:
                if getattr(self, "_shutdown_started", False):
                    result_box["res"] = {"ok": False, "error": t("mcp_pipeline.err_app_closing")}
                    return
                if bool(getattr(self, "_srt_running", False)):
                    result_box["res"] = {
                        "ok": False,
                        "busy": True,
                        "http_status": 409,
                        "error": t("mcp_p2.err_srt_busy"),
                    }
                    return

                is_local_only = bool(
                    getattr(self, "local_only_privacy_var", None) and self.local_only_privacy_var.get()
                ) or (os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1")

                translate_target = str(payload.get("translate_target") or "").strip()
                glossary_category = str(payload.get("glossary_category") or "").strip()
                req_diarize = payload.get("diarize_enabled")
                req_speakers = payload.get("speakers")
                req_diar_mode = str(payload.get("diarize_output_mode") or "").strip().lower()

                # 驗證詞庫分類存在性（若有指定）
                matched_glossary_key = ""
                if glossary_category:
                    target_cf = glossary_category.casefold()
                    for g in list(getattr(self, "whisper_glossary_groups", []) or []):
                        if not isinstance(g, dict):
                            continue
                        gkey = format_vod_group_key(g)
                        gname = str(g.get("name") or "").strip()
                        if gkey.casefold() == target_cf or gname.casefold() == target_cf:
                            matched_glossary_key = gkey
                            break
                    if not matched_glossary_key:
                        result_box["res"] = {
                            "ok": False,
                            "not_found": True,
                            "http_status": 404,
                            "error": t("mcp_p2.err_glossary_not_found", category=glossary_category),
                        }
                        return

                # 檢查翻譯／AI 校對與僅本機模式護欄（絕不彈出阻斷式視窗或偷連雲端）
                llm_params = {
                    "local_only": is_local_only,
                    "provider": self.llm_provider_var.get().strip() if hasattr(self, "llm_provider_var") else LLM_PROVIDER_GEMINI,
                    "base_url": self.llm_base_url_var.get().strip() if hasattr(self, "llm_base_url_var") else DEFAULT_OPENAI_BASE_URL,
                    "model_name": self.model_var.get().strip() if hasattr(self, "model_var") else "gemini-3.5-flash-lite",
                }
                if translate_target:
                    llm_ready, llm_reason = self._check_llm_availability(params_override=llm_params)
                    if not llm_ready:
                        if llm_reason == "local_only_blocked":
                            result_box["res"] = {
                                "ok": False,
                                "local_only_blocked": True,
                                "http_status": 403,
                                "error": t("mcp_p2.err_transcribe_local_only_translate"),
                            }
                            return
                        result_box["res"] = {
                            "ok": False,
                            "http_status": 400,
                            "error": t("mcp_p2.err_transcribe_llm_not_ready"),
                        }
                        return
                else:
                    # 未指定翻譯且開啟僅本機模式時，避免既有的遠端 AI 校對／其他遠端翻譯勾選阻斷或外洩
                    if is_local_only:
                        llm_ready, _r = self._check_llm_availability(params_override=llm_params)
                        if not llm_ready:
                            if hasattr(self, "srt_ai_proofread_var"):
                                self.srt_ai_proofread_var.set(False)
                            if hasattr(self, "srt_out_lang_vars"):
                                for code, var in self.srt_out_lang_vars.items():
                                    var.set(code == TARGET_LANG_NONE)

                # 套用輸出語言設定
                if hasattr(self, "srt_out_lang_vars"):
                    if translate_target:
                        for code, var in self.srt_out_lang_vars.items():
                            var.set(code in (TARGET_LANG_NONE, translate_target))
                    else:
                        if not any(bool(v.get()) for v in self.srt_out_lang_vars.values()):
                            if TARGET_LANG_NONE in self.srt_out_lang_vars:
                                self.srt_out_lang_vars[TARGET_LANG_NONE].set(True)

                # 套用詞庫分類覆寫
                if matched_glossary_key:
                    if hasattr(self, "srt_use_glossary_var"):
                        self.srt_use_glossary_var.set(True)
                    self.srt_glossary_group_override = matched_glossary_key
                    if hasattr(self, "_refresh_srt_glossary_choices"):
                        self._refresh_srt_glossary_choices()

                # 語者分離檢查與安全降級
                notice = ""
                diarize_fallback = False
                eff_diarize = (
                    bool(self.srt_diarize_enabled_var.get())
                    if hasattr(self, "srt_diarize_enabled_var")
                    else False
                )
                if req_diarize is not None:
                    if bool(req_diarize):
                        import speaker_diarization as _diar_mod

                        if _diar_mod.is_diarization_installed():
                            eff_diarize = True
                        else:
                            eff_diarize = False
                            diarize_fallback = True
                            notice = t("mcp_p2.diarize_fallback_not_installed")
                    else:
                        eff_diarize = False
                    if hasattr(self, "srt_diarize_enabled_var"):
                        self.srt_diarize_enabled_var.set(eff_diarize)

                if req_speakers is not None:
                    self.srt_diarize_speakers_key = str(int(req_speakers))
                if req_diar_mode:
                    internal_mode = "split" if req_diar_mode == "per_speaker" else req_diar_mode
                    if internal_mode in ("merged", "split", "both"):
                        self.srt_diarize_output_mode_key = internal_mode
                if hasattr(self, "_refresh_srt_diarize_choices"):
                    self._refresh_srt_diarize_choices()
                if hasattr(self, "_sync_srt_diarize_ui_state"):
                    self._sync_srt_diarize_ui_state()

                self._srt_add_paths([media_path])
                self._srt_start(resume_only=True)

                eff_spk = int(str(getattr(self, "srt_diarize_speakers_key", "2") or "2"))
                raw_out_mode = str(getattr(self, "srt_diarize_output_mode_key", "merged") or "merged")
                pub_out_mode = "per_speaker" if raw_out_mode == "split" else raw_out_mode
                fname = _clean_transcript_text(media_path.name, 200)
                result_box["res"] = {
                    "ok": True,
                    "queued": True,
                    "stream_key": _clean_transcript_text(resolved_sk, 200),
                    "filename": fname,
                    "glossary_category": _clean_transcript_text(
                        matched_glossary_key or getattr(self, "srt_glossary_group_override", ""),
                        120,
                    ),
                    "diarize_enabled": eff_diarize,
                    "diarize_fallback": diarize_fallback,
                    "speakers": eff_spk,
                    "diarize_output_mode": pub_out_mode,
                    "translate_target": translate_target,
                    "local_only": is_local_only,
                    "notice": notice,
                    "message": t("mcp_p2.transcribe_queued", filename=fname),
                }
            except Exception as exc:
                result_box["res"] = {
                    "ok": False,
                    "http_status": 500,
                    "error": _clean_transcript_text(str(exc), 240) or t("mcp_p2.err_transcribe_failed"),
                }
            finally:
                done.set()

        try:
            self.after(0, _do_transcribe)
        except (tk.TclError, RuntimeError):
            return {"ok": False, "http_status": 500, "error": t("mcp_pipeline.err_app_closing")}
        if not done.wait(timeout=5.0):
            return {"ok": False, "http_status": 504, "error": t("mcp_pipeline.err_ui_timeout")}
        return result_box.get("res") or {"ok": False, "error": t("mcp_p2.err_transcribe_failed")}

    @staticmethod
    def _split_glossary_terms_clean(raw_terms: str) -> List[str]:
        from keyword_search import _clean_transcript_text

        s = str(raw_terms or "").replace("\r", "\n").replace("，", ",").replace("、", ",").replace("\n", ",")
        out: List[str] = []
        seen: set[str] = set()
        for part in s.split(","):
            tok = _clean_transcript_text(part, 120)
            if tok and tok.casefold() not in seen:
                seen.add(tok.casefold())
                out.append(tok)
        return out

    def _bridge_list_glossary(self, params: dict[str, Any]) -> dict[str, Any]:
        """唯讀查詢專名詞庫分組與詞條（絕不暴露本機實體路徑）。"""
        from keyword_search import _clean_transcript_text

        cat_filter = _clean_transcript_text((params or {}).get("category"), 120).casefold()
        groups_snap = list(getattr(self, "whisper_glossary_groups", []) or [])
        items: List[dict[str, Any]] = []
        for g in groups_snap:
            if not isinstance(g, dict):
                continue
            gkey = _clean_transcript_text(format_vod_group_key(g), 120)
            gname = _clean_transcript_text(g.get("name"), 100)
            gparent = _clean_transcript_text(g.get("parent"), 100)
            if not gkey and not gname:
                continue
            if cat_filter and (cat_filter not in gkey.casefold()) and (cat_filter not in gname.casefold()):
                continue
            entries = self._split_glossary_terms_clean(str(g.get("terms") or ""))
            items.append(
                {
                    "category": gkey or gname,
                    "name": gname,
                    "parent": gparent,
                    "scope": _clean_transcript_text(g.get("scope") or GLOSSARY_SCOPE_DAILY, 32),
                    "enabled": bool(g.get("enabled", True)),
                    "entry_count": len(entries),
                    "entries": entries[:200],
                }
            )
        return {
            "ok": True,
            "count": len(items),
            "groups": items,
        }

    def _bridge_edit_glossary(self, payload: dict[str, Any]) -> dict[str, Any]:
        """新增詞庫分組或補充詞條，並透過 after(0, ...) 同步刷新分頁 3 詞庫下拉選單。"""
        from keyword_search import _clean_transcript_text

        action = str((payload or {}).get("action") or "").strip().lower()
        cat_clean = _clean_transcript_text((payload or {}).get("category"), 120)
        raw_entries = list((payload or {}).get("entries") or [])
        clean_entries: List[str] = []
        seen_new: set[str] = set()
        for e in raw_entries[:200]:
            ce = _clean_transcript_text(e, 120)
            if ce and ce.casefold() not in seen_new:
                seen_new.add(ce.casefold())
                clean_entries.append(ce)

        done = threading.Event()
        result_box: dict[str, Any] = {}

        def _do_edit() -> None:
            try:
                if getattr(self, "_shutdown_started", False):
                    result_box["res"] = {"ok": False, "error": t("mcp_pipeline.err_app_closing")}
                    return
                if not isinstance(getattr(self, "whisper_glossary_groups", None), list):
                    self.whisper_glossary_groups = []
                groups = self.whisper_glossary_groups
                cat_cf = cat_clean.casefold()

                if action == "add_group":
                    for g in groups:
                        if isinstance(g, dict) and format_vod_group_key(g).casefold() == cat_cf:
                            result_box["res"] = {
                                "ok": False,
                                "conflict": True,
                                "http_status": 409,
                                "error": t("mcp_p2.err_glossary_exists", category=cat_clean),
                            }
                            return
                    if VOD_GROUP_SEP in cat_clean:
                        parent_part, name_part = cat_clean.rsplit(VOD_GROUP_SEP, 1)
                        parent_clean = parent_part.strip()
                        name_clean = name_part.strip()
                    else:
                        parent_clean = ""
                        name_clean = cat_clean
                    if not name_clean:
                        result_box["res"] = {
                            "ok": False,
                            "http_status": 400,
                            "error": t("mcp_p2.err_glossary_invalid_category"),
                        }
                        return
                    new_grp: dict[str, Any] = {
                        "name": name_clean,
                        "color": "",
                        "scope": GLOSSARY_SCOPE_DAILY,
                        "match_hint": "",
                        "enabled": True,
                        "terms": ", ".join(clean_entries),
                    }
                    if parent_clean:
                        new_grp["parent"] = parent_clean
                    groups.append(new_grp)
                    final_key = format_vod_group_key(new_grp)
                    added_cnt = len(clean_entries)
                    final_entries = list(clean_entries)
                elif action == "add_entries":
                    target_g: Optional[dict[str, Any]] = None
                    for g in groups:
                        if not isinstance(g, dict):
                            continue
                        gkey = format_vod_group_key(g)
                        gname = str(g.get("name") or "").strip()
                        if gkey.casefold() == cat_cf or gname.casefold() == cat_cf:
                            target_g = g
                            break
                    if target_g is None:
                        result_box["res"] = {
                            "ok": False,
                            "not_found": True,
                            "http_status": 404,
                            "error": t("mcp_p2.err_glossary_not_found", category=cat_clean),
                        }
                        return
                    existing = self._split_glossary_terms_clean(str(target_g.get("terms") or ""))
                    existing_cf = {x.casefold() for x in existing}
                    added_cnt = 0
                    for ce in clean_entries:
                        if ce.casefold() not in existing_cf:
                            existing.append(ce)
                            existing_cf.add(ce.casefold())
                            added_cnt += 1
                    target_g["terms"] = ", ".join(existing)
                    final_key = format_vod_group_key(target_g)
                    final_entries = existing
                else:
                    result_box["res"] = {"ok": False, "http_status": 400, "error": t("mcp_pipeline.err_invalid_action")}
                    return

                if hasattr(self, "_refresh_srt_glossary_choices"):
                    self._refresh_srt_glossary_choices()
                if hasattr(self, "_save_config"):
                    self._save_config()
                result_box["res"] = {
                    "ok": True,
                    "action": action,
                    "category": _clean_transcript_text(final_key, 120),
                    "added_count": added_cnt,
                    "total_entries": len(final_entries),
                    "entries": final_entries[:200],
                }
            except Exception as exc:
                result_box["res"] = {
                    "ok": False,
                    "http_status": 500,
                    "error": _clean_transcript_text(str(exc), 240) or t("mcp_p2.err_glossary_edit_failed"),
                }
            finally:
                done.set()

        try:
            self.after(0, _do_edit)
        except (tk.TclError, RuntimeError):
            return {"ok": False, "http_status": 500, "error": t("mcp_pipeline.err_app_closing")}
        if not done.wait(timeout=5.0):
            return {"ok": False, "http_status": 504, "error": t("mcp_pipeline.err_ui_timeout")}
        return result_box.get("res") or {"ok": False, "error": t("mcp_p2.err_glossary_edit_failed")}

    def _format_bridge_streamer_profile(self, prof: Any) -> dict[str, Any]:
        from keyword_search import _clean_transcript_text

        name_clean = _clean_transcript_text(getattr(prof, "name", ""), 100)
        cal = self.streamer_memory.get_trim_calibration(name_clean) if hasattr(self, "streamer_memory") else None
        cal_obj = (
            {"start_delta": float(cal[0]), "end_delta": float(cal[1]), "sample_count": int(cal[2])}
            if cal is not None
            else None
        )
        raw_memes = dict(getattr(prof, "meme_counts", {}) or {})
        ranked_memes = sorted(raw_memes.items(), key=lambda kv: (-int(kv[1]), str(kv[0])))[:40]
        top_terms = [_clean_transcript_text(k, 60) for k, v in ranked_memes if int(v) >= 2 and _clean_transcript_text(k, 60)]
        term_counts = {_clean_transcript_text(k, 60): int(v) for k, v in ranked_memes if _clean_transcript_text(k, 60)}
        pos_clips = [
            {
                "title": _clean_transcript_text(x.get("title"), 100),
                "summary": _clean_transcript_text(x.get("summary"), 160),
                "duration": max(0, int(x.get("duration", 0) or 0)),
            }
            for x in list(getattr(prof, "positive_clips", []) or [])[-14:]
            if isinstance(x, dict)
        ]
        neg_clips = [
            {
                "title": _clean_transcript_text(x.get("title"), 100),
                "summary": _clean_transcript_text(x.get("summary"), 160),
            }
            for x in list(getattr(prof, "negative_clips", []) or [])[-12:]
            if isinstance(x, dict)
        ]
        return {
            "ok": True,
            "streamer": name_clean,
            "custom_notes": _clean_transcript_text(getattr(prof, "custom_notes", ""), 2000),
            "top_terms": top_terms[:20],
            "term_counts": term_counts,
            "positive_clips": pos_clips,
            "negative_clips": neg_clips,
            "trim_sample_count": len(list(getattr(prof, "trim_samples", []) or [])),
            "trim_calibration": cal_obj,
        }

    def _bridge_get_streamer_memory(self, params: dict[str, Any]) -> dict[str, Any]:
        """唯讀查詢主播記憶（省略 streamer 回傳已知主播列表；指定時回傳該主播記憶摘要，絕不洩漏路徑）。"""
        from keyword_search import _clean_transcript_text

        store = getattr(self, "streamer_memory", None)
        if store is None:
            return {"ok": False, "http_status": 501, "error": t("mcp_p2.err_memory_unavailable")}
        streamer_q = _clean_transcript_text((params or {}).get("streamer"), 100)
        if not streamer_q:
            names = [_clean_transcript_text(n, 100) for n in store.list_streamers() if _clean_transcript_text(n, 100)]
            return {"ok": True, "count": len(names), "streamers": names}
        prof = store.get_profile(streamer_q)
        if prof is None:
            q_cf = streamer_q.casefold()
            for k, p in list(getattr(store, "profiles", {}).items()):
                if str(k).casefold() == q_cf:
                    prof = p
                    break
        if prof is None:
            return {
                "ok": False,
                "not_found": True,
                "http_status": 404,
                "error": t("mcp_p2.err_streamer_not_found", streamer=streamer_q),
            }
        return self._format_bridge_streamer_profile(prof)

    def _bridge_update_streamer_memory(self, payload: dict[str, Any]) -> dict[str, Any]:
        """補充主播備註（append_notes）或常見梗詞（add_terms），經 after(0, ...) 安全寫入並同步記憶視窗。"""
        from keyword_search import _clean_transcript_text

        store = getattr(self, "streamer_memory", None)
        if store is None:
            return {"ok": False, "http_status": 501, "error": t("mcp_p2.err_memory_unavailable")}

        action = str((payload or {}).get("action") or "").strip().lower()
        streamer_clean = _clean_transcript_text((payload or {}).get("streamer"), 100)

        done = threading.Event()
        result_box: dict[str, Any] = {}

        def _do_update() -> None:
            try:
                if getattr(self, "_shutdown_started", False):
                    result_box["res"] = {"ok": False, "error": t("mcp_pipeline.err_app_closing")}
                    return
                # 若已有大小寫不同的主播鍵，優先沿用既有名稱
                target_name = streamer_clean
                if store.get_profile(target_name) is None:
                    s_cf = target_name.casefold()
                    for k in list(getattr(store, "profiles", {}).keys()):
                        if str(k).casefold() == s_cf:
                            target_name = str(k)
                            break
                prof = store._get_or_create(target_name)
                if prof is None:
                    result_box["res"] = {"ok": False, "http_status": 400, "error": t("mcp_p2.err_memory_update_failed")}
                    return

                if action == "append_notes":
                    note_clean = _clean_transcript_text(payload.get("notes"), 1000)
                    if not note_clean:
                        result_box["res"] = {"ok": False, "http_status": 400, "error": t("mcp_p2.err_memory_notes_empty")}
                        return
                    cur = str(prof.custom_notes or "").strip()
                    combined = f"{cur}\n{note_clean}" if cur else note_clean
                    prof.custom_notes = combined[:2000].strip()
                    store.save()
                elif action == "add_terms":
                    raw_terms = list(payload.get("terms") or [])
                    added_terms = 0
                    for tm in raw_terms[:100]:
                        ct = _clean_transcript_text(tm, 60)
                        if not ct:
                            continue
                        cur_cnt = int(prof.meme_counts.get(ct, 0) or 0)
                        prof.meme_counts[ct] = max(2, cur_cnt + 1)
                        added_terms += 1
                    if added_terms == 0:
                        result_box["res"] = {"ok": False, "http_status": 400, "error": t("mcp_p2.err_memory_terms_empty")}
                        return
                    if len(prof.meme_counts) > 60:
                        top_kv = sorted(prof.meme_counts.items(), key=lambda kv: kv[1], reverse=True)[:60]
                        prof.meme_counts = dict(top_kv)
                    store.save()
                else:
                    result_box["res"] = {"ok": False, "http_status": 400, "error": t("mcp_pipeline.err_invalid_action")}
                    return

                mem_win = getattr(self, "_memory_window", None)
                if mem_win is not None and hasattr(mem_win, "winfo_exists"):
                    try:
                        if mem_win.winfo_exists() and hasattr(mem_win, "_refresh_streamer_list"):
                            mem_win._refresh_streamer_list(select_name=prof.name)
                    except Exception:
                        pass

                out = self._format_bridge_streamer_profile(prof)
                out["action"] = action
                result_box["res"] = out
            except Exception as exc:
                result_box["res"] = {
                    "ok": False,
                    "http_status": 500,
                    "error": _clean_transcript_text(str(exc), 240) or t("mcp_p2.err_memory_update_failed"),
                }
            finally:
                done.set()

        try:
            self.after(0, _do_update)
        except (tk.TclError, RuntimeError):
            return {"ok": False, "http_status": 500, "error": t("mcp_pipeline.err_app_closing")}
        if not done.wait(timeout=5.0):
            return {"ok": False, "http_status": 504, "error": t("mcp_pipeline.err_ui_timeout")}
        return result_box.get("res") or {"ok": False, "error": t("mcp_p2.err_memory_update_failed")}

    def _bridge_create_relay_or_collab(self, payload: dict[str, Any]) -> dict[str, Any]:
        """批次建立接力企劃排程或連動多視角企劃（複用 live_scheduler.py 與 collab_manifest.json，絕不洩漏磁碟路徑）。"""
        from keyword_search import _clean_transcript_text
        from live_scheduler import (
            PROJECT_TYPE_COLLAB,
            PROJECT_TYPE_RELAY,
            ensure_collab_dir,
            write_collab_manifest,
        )

        mgr = getattr(self, "live_scheduler", None)
        if mgr is None:
            return {"ok": False, "http_status": 501, "error": t("mcp_p2.err_scheduler_unavailable")}

        mode = str((payload or {}).get("mode") or "").strip().lower()
        if mode not in ("relay", "collab"):
            return {"ok": False, "http_status": 400, "error": t("mcp_p2.err_invalid_project_mode")}
        title = _clean_transcript_text((payload or {}).get("title"), 120)
        if not title:
            return {"ok": False, "http_status": 400, "error": t("mcp_p2.err_project_title_required")}
        raw_members = list((payload or {}).get("members") or [])
        if not raw_members:
            return {"ok": False, "http_status": 400, "error": t("mcp_p2.err_project_members_required")}

        parsed_rows: List[dict[str, Any]] = []
        has_explicit_order = False
        for idx, mem in enumerate(raw_members[:50], start=1):
            m_name = _clean_transcript_text(mem.get("name"), 100)
            m_url = str(mem.get("url") or "").strip()
            start_ts = 0.0
            if mem.get("start_utc") is not None and str(mem.get("start_utc")).strip() != "":
                start_ts = parse_schedule_time_input(mem.get("start_utc"))
            m_role = _clean_transcript_text(mem.get("role"), 40)
            m_order = int(mem["order"]) if mem.get("order") is not None else 0
            if m_order > 0:
                has_explicit_order = True
            parsed_rows.append(
                {
                    "name": m_name,
                    "url": m_url,
                    "title": m_name,
                    "streamer": m_name,
                    "scheduled_start_ts": start_ts,
                    "actual_start_utc": start_ts if mode == "collab" else 0.0,
                    "role": m_role,
                    "order": m_order if m_order > 0 else idx,
                }
            )

        if mode == "relay" and has_explicit_order:
            parsed_rows.sort(key=lambda r: int(r["order"]))

        snap_dict = self._bridge_snapshot if isinstance(getattr(self, "_bridge_snapshot", None), dict) else {}
        is_local_only = bool(snap_dict.get("local_only")) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        default_q = normalize_live_quality_preset(str(snap_dict.get("default_live_quality") or "best"))

        proj_type = PROJECT_TYPE_RELAY if mode == "relay" else PROJECT_TYPE_COLLAB
        proj = mgr.create_project(title, project_type=proj_type, default_quality=default_q)

        if mode == "relay":
            created = mgr.add_relay_legs(
                proj.id,
                parsed_rows,
                sort_by_schedule=(not has_explicit_order),
            )
            final_items = mgr.list_project_items(proj.id)
        else:
            created = mgr.add_collab_members(proj.id, parsed_rows)
            # 若成員顯式指定 role="anchor"，同步更新主視角與各成員 role
            anchor_idx = next(
                (i for i, r in enumerate(parsed_rows) if str(r.get("role") or "").strip().lower() == "anchor"),
                None,
            )
            if anchor_idx is not None and anchor_idx < len(created):
                anchor_id = created[anchor_idx].id
                mgr.update_collab_project(proj.id, anchor_item_id=anchor_id)
                for m_item in mgr.list_project_items(proj.id):
                    mgr.update_collab_item(
                        m_item.id,
                        role="anchor" if m_item.id == anchor_id else "companion",
                    )
                proj = mgr.get_project(proj.id) or proj
            final_items = mgr.list_project_items(proj.id)
            collab_dir = ensure_collab_dir(proj, self._bridge_get_downloads_dir())
            write_collab_manifest(collab_dir, proj, final_items)

        try:
            self.after(0, self._start_live_scheduler_if_allowed)
        except (tk.TclError, RuntimeError):
            pass

        def _refresh_planner() -> None:
            win = getattr(self, "_event_planner_window", None)
            if win is not None and hasattr(win, "winfo_exists"):
                try:
                    if win.winfo_exists():
                        if hasattr(win, "_refresh_all"):
                            win._refresh_all()
                        elif hasattr(win, "_collab_refresh"):
                            win._collab_refresh()
                except Exception:
                    pass

        try:
            self.after(0, _refresh_planner)
        except (tk.TclError, RuntimeError):
            pass

        member_summaries = [
            {
                "id": _clean_transcript_text(it.id, 64),
                "name": _clean_transcript_text(it.streamer or it.title, 100),
                "url": _clean_transcript_text(it.url, 300),
                "order": int(it.order_index or 0),
                "role": _clean_transcript_text(it.role, 40),
                "start_time": _sched_format_iso(it.scheduled_start_ts) if it.scheduled_start_ts > 0.0 else "",
                "status": _clean_transcript_text(it.status, 40),
            }
            for it in final_items
        ]
        proj_summary: dict[str, Any] = {
            "id": _clean_transcript_text(proj.id, 64),
            "title": _clean_transcript_text(proj.name, 120),
            "project_type": proj.project_type,
            "member_count": len(member_summaries),
            "members": member_summaries,
        }
        if mode == "collab":
            proj_summary["anchor_item_id"] = _clean_transcript_text(proj.anchor_item_id, 64)
            proj_summary["folder_name"] = _clean_transcript_text(proj.collab_folder_name, 100)

        resp: dict[str, Any] = {
            "ok": True,
            "mode": mode,
            "project": proj_summary,
            "message": t("mcp_p2.project_created", title=proj_summary["title"], count=len(member_summaries)),
        }
        if is_local_only:
            resp["local_only"] = True
            resp["local_only_warning"] = t("planner.local_only_banner")
        return resp

    def _bridge_is_local_only(self) -> bool:
        """執行緒安全查詢是否啟用僅本機隱私模式（不跨執行緒讀取 Tk 變數）。"""
        snap = dict(self._bridge_snapshot) if isinstance(getattr(self, "_bridge_snapshot", None), dict) else {}
        return bool(snap.get("local_only")) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )

    def _bridge_get_video_downloads_dir(self) -> Path:
        snap = dict(self._bridge_snapshot) if isinstance(getattr(self, "_bridge_snapshot", None), dict) else {}
        raw = str(snap.get("video_downloads_dir") or "").strip()
        if raw:
            return Path(raw)
        return Path(__file__).resolve().parent / "video_downloads"

    def _relay_safe_log(self, msg: str) -> None:
        text = str(msg or "").strip()
        if not text:
            return
        try:
            self.after(0, lambda m=text: self.log(m))
        except (tk.TclError, RuntimeError):
            pass

    def _bridge_get_active_download_keys(self) -> set[str]:
        """執行緒安全收集目前正在側錄、下載或排隊中的 stream_key 與影片 ID（供磁碟證據判斷）。"""
        keys: set[str] = set()

        def _add_url_and_key(raw_url: str, raw_key: str = "") -> None:
            rk = str(raw_key or "").strip()
            if rk:
                keys.add(rk.casefold())
            u = str(raw_url or "").strip()
            if u:
                sk = compute_stream_key(u)
                if sk:
                    keys.add(sk.casefold())
                vid = extract_video_id(u)
                if vid:
                    keys.add(vid.casefold())

        try:
            for item in self._active_live_records_snapshot():
                _add_url_and_key(str(item.get("url") or ""), str(item.get("stream_key") or ""))
        except Exception:
            pass
        try:
            with self._generic_queue_lock:
                tasks_snap = list(self._generic_tasks)
            for task in tasks_snap:
                if getattr(task, "status", "") in ("探測中", "排隊中", "下載中"):
                    _add_url_and_key(
                        str(getattr(task, "target_url", "") or getattr(task, "url", "") or "")
                    )
        except Exception:
            pass
        try:
            with self._bridge_stream_lock:
                q_snap = list(self._bridge_stream_queue)
                cur_u = str(getattr(self, "_bridge_stream_current_url", "") or "")
            for qi in q_snap:
                _add_url_and_key(str(qi.get("url") or ""))
            if getattr(self, "_bridge_stream_running", False) and cur_u:
                _add_url_and_key(cur_u)
        except Exception:
            pass
        try:
            if getattr(self, "_vod_cancel_token", None) is not None:
                _add_url_and_key(str(getattr(self, "_active_vod_task_url", "") or ""))
        except Exception:
            pass
        return keys

    def _relay_transcribe_media_sync(
        self,
        media_path: Path,
        stream_key: str,
        glossary_category: str,
        diarize_enabled: bool,
        local_only: bool,
    ) -> Optional[Path]:
        """背景單槽同步執行分頁 3 離線轉錄（所有 Tk 讀取經 after(0, ...) 快照，嚴守 local_only 護欄）。"""
        cfg_box: dict[str, Any] = {
            "engine_key": "faster_whisper",
            "model_size": "large-v3-turbo",
            "whisper_device": "auto",
            "lang_code": "",
            "disable_vad": False,
            "ggml_cli": "",
            "ggml_model": "",
            "use_glossary": True,
            "glossary_ai_select": False,
            "diarize_num_speakers": 2,
            "diarize_output_mode": "merged",
            "llm_provider": LLM_PROVIDER_GEMINI,
            "llm_model": "gemini-3.5-flash-lite",
            "llm_base_url": DEFAULT_OPENAI_BASE_URL,
            "srt_glossary_group_override": "",
        }
        snap_evt = threading.Event()

        def _capture_on_main() -> None:
            try:
                if getattr(self, "_shutdown_started", False):
                    return
                if hasattr(self, "srt_engine_lbl_var"):
                    cfg_box["engine_key"] = _resolve_asr_engine_key(self.srt_engine_lbl_var.get())
                if hasattr(self, "srt_model_var"):
                    cfg_box["model_size"] = self.srt_model_var.get().strip() or "large-v3-turbo"
                if hasattr(self, "whisper_device_var"):
                    cfg_box["whisper_device"] = self.whisper_device_var.get() or "auto"
                if hasattr(self, "srt_lang_lbl_var"):
                    cfg_box["lang_code"] = _resolve_asr_lang_code(self.srt_lang_lbl_var.get())
                if getattr(self, "srt_disable_vad_var", None) is not None:
                    cfg_box["disable_vad"] = bool(self.srt_disable_vad_var.get())
                if hasattr(self, "srt_ggml_cli_var"):
                    cfg_box["ggml_cli"] = self.srt_ggml_cli_var.get().strip()
                if hasattr(self, "srt_ggml_model_var"):
                    cfg_box["ggml_model"] = self.srt_ggml_model_var.get().strip()
                if hasattr(self, "srt_use_glossary_var"):
                    cfg_box["use_glossary"] = bool(self.srt_use_glossary_var.get())
                if hasattr(self, "glossary_ai_select_var"):
                    cfg_box["glossary_ai_select"] = bool(self.glossary_ai_select_var.get())
                sp_key = str(getattr(self, "srt_diarize_speakers_key", "2") or "2").strip().lower()
                cfg_box["diarize_num_speakers"] = int(sp_key) if sp_key in ("2", "3", "4", "5", "6") else 2
                om_key = str(getattr(self, "srt_diarize_output_mode_key", "merged") or "merged").strip().lower()
                cfg_box["diarize_output_mode"] = om_key if om_key in ("merged", "split", "both") else "merged"
                if hasattr(self, "llm_provider_var"):
                    cfg_box["llm_provider"] = self.llm_provider_var.get().strip() or LLM_PROVIDER_GEMINI
                if hasattr(self, "model_var"):
                    cfg_box["llm_model"] = self.model_var.get().strip() or "gemini-3.5-flash-lite"
                if hasattr(self, "llm_base_url_var"):
                    cfg_box["llm_base_url"] = self.llm_base_url_var.get().strip() or DEFAULT_OPENAI_BASE_URL
                cfg_box["srt_glossary_group_override"] = str(getattr(self, "srt_glossary_group_override", "") or "")
            finally:
                snap_evt.set()

        try:
            self.after(0, _capture_on_main)
            snap_evt.wait(timeout=2.0)
        except (tk.TclError, RuntimeError):
            pass

        if getattr(self, "_shutdown_started", False):
            raise RuntimeError("app_shutting_down")

        self._srt_running = True
        self._relay_stop_evt.clear()
        try:
            self._relay_safe_log(
                t("mcp_relay.log_transcribe_start", stream_key=stream_key, filename=media_path.name)
            )
            eff_override = str(glossary_category or "").strip() or str(cfg_box["srt_glossary_group_override"] or "")
            eff_use_glossary = bool(cfg_box["use_glossary"]) or bool(glossary_category)
            item_init_prompt = ""
            item_glossary_groups: Optional[List[dict[str, Any]]] = None
            if eff_use_glossary:
                params_override = {
                    "provider": cfg_box["llm_provider"],
                    "model_name": cfg_box["llm_model"],
                    "base_url": cfg_box["llm_base_url"],
                    "glossary_ai_select": False if local_only else bool(cfg_box["glossary_ai_select"]),
                    "srt_glossary_group_override": eff_override,
                    "local_only": bool(local_only),
                }
                parent_hint = media_path.parent.name if media_path.parent else ""
                item_glossary_groups = self._select_glossary_for_context(
                    title=media_path.stem,
                    uploader=parent_hint,
                    filename=media_path.name,
                    sample_text="",
                    log=self._relay_safe_log,
                    params_override=params_override,
                )
                item_init_prompt = self._build_whisper_initial_prompt(
                    lang_code=str(cfg_box["lang_code"] or ""),
                    selected_groups=item_glossary_groups,
                    title_override=media_path.stem,
                    uploader_override="",
                )

            device_state = {"device": str(cfg_box["whisper_device"] or "auto")}
            base_segs = transcribe_media_to_segments(
                media_path,
                engine=str(cfg_box["engine_key"] or "faster_whisper"),
                model_size=str(cfg_box["model_size"] or "large-v3-turbo"),
                ggml_cli_path=str(cfg_box["ggml_cli"] or ""),
                ggml_model_path=str(cfg_box["ggml_model"] or ""),
                language=str(cfg_box["lang_code"] or ""),
                initial_prompt=item_init_prompt,
                vad_filter=not bool(cfg_box["disable_vad"]),
                cancel_event=self._relay_stop_evt,
                log=self._relay_safe_log,
                progress_cb=None,
                device=str(cfg_box["whisper_device"] or "auto"),
                device_state=device_state,
            )
            if not base_segs:
                raise RuntimeError("empty_transcript_segments")

            lang_code = str(cfg_box["lang_code"] or "")
            is_zh_orig = lang_code.strip().lower() in ("zh", "zh-tw")
            if eff_use_glossary and item_glossary_groups:
                orig_lang_key = (
                    lang_code
                    if lang_code in ("ja", "en", "ko", "yue", "id", "de", "fr", "zh-CN")
                    else ("zh-TW" if is_zh_orig else "")
                )
                base_segs = apply_text_replacements(
                    base_segs,
                    self._get_glossary_translation_pairs(
                        orig_lang_key, strict_lang_only=True, selected_groups=item_glossary_groups
                    ),
                )

            out_base = media_path.with_suffix(".srt")
            saved_srt: Optional[Path] = None
            if diarize_enabled:
                import speaker_diarization

                if speaker_diarization.is_diarization_installed():
                    try:
                        diar_res = speaker_diarization.run_speaker_diarization(
                            media_path,
                            num_speakers=int(cfg_box["diarize_num_speakers"] or 2),
                            asr_segments=base_segs,
                            cancel_event=self._relay_stop_evt,
                            log=self._relay_safe_log,
                            progress_cb=None,
                        )
                        raw_diar_segs = diar_res.get("segments") if isinstance(diar_res, dict) else None
                        if isinstance(raw_diar_segs, list) and raw_diar_segs:
                            aligned = speaker_diarization.assign_speakers_to_segments(base_segs, raw_diar_segs)
                            out_paths = speaker_diarization.write_diarized_srt_outputs(
                                aligned,
                                out_base,
                                output_mode=str(cfg_box["diarize_output_mode"] or "merged"),
                                to_traditional=is_zh_orig,
                                target_script="zh-TW" if is_zh_orig else "",
                            )
                            if out_paths:
                                saved_srt = out_paths[0]
                    except Exception as diar_exc:
                        self._relay_safe_log(t("diar.fallback_warn", reason=str(diar_exc)[:160]))
                else:
                    self._relay_safe_log(t("diar.fallback_warn", reason="bin/diarization not installed"))

            if saved_srt is None:
                out_srt = make_unique_srt_path(out_base)
                write_segments_to_srt(
                    base_segs,
                    out_srt,
                    to_traditional=is_zh_orig,
                    target_script="zh-TW" if is_zh_orig else "",
                )
                saved_srt = out_srt

            self._relay_safe_log(
                t("mcp_relay.log_transcribe_done", stream_key=stream_key, filename=saved_srt.name, count=len(base_segs))
            )
            return saved_srt
        finally:
            self._srt_running = False

    def _bridge_start_relay(self, payload: dict[str, Any]) -> dict[str, Any]:
        """建立「下載完成 → 自動接力轉錄／建索引（可選關鍵字檢索）」背景接力任務，不阻塞橋接。"""
        rp = getattr(self, "relay_pipeline", None)
        if rp is None:
            return {"ok": False, "http_status": 501, "error": t("mcp_relay.err_not_ready")}
        stream_keys = payload.get("stream_keys")
        if not isinstance(stream_keys, list) or not stream_keys:
            raise ValueError(t("mcp_relay.err_stream_keys_empty"))
        job = rp.start_job(
            stream_keys=stream_keys,
            glossary_category=str(payload.get("glossary_category") or ""),
            diarize_enabled=bool(payload.get("diarize_enabled", False)),
            search_query=str(payload.get("search_query") or ""),
            on_error=str(payload.get("on_error") or "continue"),
            auto_start_worker=True,
        )
        self._relay_safe_log(
            t("mcp_relay.log_job_started", job_id=job.get("job_id", ""), count=len(job.get("items") or []))
        )
        resp: dict[str, Any] = {
            "ok": True,
            "job_id": job.get("job_id", ""),
            "status": job.get("status", "running"),
            "job": job,
            "message": t("mcp_relay.msg_job_started", job_id=job.get("job_id", ""), count=len(job.get("items") or [])),
        }
        if self._bridge_is_local_only():
            resp["local_only"] = True
        return resp

    def _bridge_get_relay_status(self, params: dict[str, Any]) -> dict[str, Any]:
        """唯讀查詢接力作業進度與磁碟實測下載證據（零實體路徑）。"""
        rp = getattr(self, "relay_pipeline", None)
        if rp is None:
            return {"ok": False, "http_status": 501, "error": t("mcp_relay.err_not_ready")}
        jid = str((params or {}).get("job_id") or "").strip()
        return rp.get_status(job_id=jid, refresh_evidence=True)

    def _bridge_cancel_relay(self, payload: dict[str, Any]) -> dict[str, Any]:
        """取消尚未開始的接力步驟（絕不刪除已下載影片或已產出 SRT）。"""
        rp = getattr(self, "relay_pipeline", None)
        if rp is None:
            return {"ok": False, "http_status": 501, "error": t("mcp_relay.err_not_ready")}
        jid = str((payload or {}).get("job_id") or "").strip()
        res = rp.cancel_job(jid)
        if res.get("ok"):
            self._relay_safe_log(
                t("mcp_relay.log_job_cancelled", job_id=jid, count=int(res.get("cancelled_items") or 0))
            )
            res["message"] = t("mcp_relay.msg_job_cancelled", job_id=jid)
        return res

    def _bridge_check_env(self) -> dict[str, Any]:
        """唯讀環境健檢摘要（供 GET /api/env_status 與 MCP vtpulse_check_env 使用，不碰 Tkinter 元件）。"""
        from env_check import build_env_status_summary

        root = Path(__file__).resolve().parent
        snap = dict(self._bridge_snapshot) if isinstance(getattr(self, "_bridge_snapshot", None), dict) else {}
        is_local = bool(snap.get("local_only")) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        sheet_profiles_cnt = 0
        sheet_has_wh = bool(snap.get("sheet_has_webhook"))
        try:
            sp_file = root / "sheet_profiles.json"
            if sp_file.is_file():
                raw = json.loads(sp_file.read_text(encoding="utf-8"))
                profs = raw.get("profiles") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
                if isinstance(profs, list):
                    sheet_profiles_cnt = len(profs)
                    if any(isinstance(p, dict) and str(p.get("webhook_url") or "").strip() for p in profs):
                        sheet_has_wh = True
        except Exception:
            pass
        return build_env_status_summary(
            project_root=root,
            whisper_device=str(snap.get("whisper_device") or "auto"),
            llm_provider=str(snap.get("llm_provider") or "gemini"),
            llm_base_url=str(snap.get("llm_base_url") or ""),
            sheet_profiles_count=sheet_profiles_cnt,
            sheet_has_webhook=sheet_has_wh,
            local_only=is_local,
        )

    def _bridge_install_env_component(self, payload: dict[str, Any]) -> dict[str, Any]:
        """白名單單鍵安裝缺失環境元件（嚴格遵守僅本機模式與互斥鎖，UI 日誌回寫一律經 after(0, ...)）。"""
        from env_check import install_env_component

        root = Path(__file__).resolve().parent
        snap = dict(self._bridge_snapshot) if isinstance(getattr(self, "_bridge_snapshot", None), dict) else {}
        is_local = bool(snap.get("local_only")) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        comp = payload.get("component")

        def _on_done(res: dict[str, Any]) -> None:
            comp_name = str(res.get("component") or "")
            msg_txt = str(res.get("message") or "")
            tag = "OK" if res.get("ok") else "ERR"
            line = f"[env_install] ({tag}) {comp_name}: {msg_txt}"
            try:
                self.after(0, lambda m=line: self.log(m))
            except (tk.TclError, RuntimeError):
                pass

        return install_env_component(
            comp,
            project_root=root,
            local_only=is_local,
            wait_timeout_sec=45.0,
            on_complete=_on_done,
        )

    def _bridge_list_channels(self, params: dict[str, Any]) -> dict[str, Any]:
        """唯讀查詢常剪主播清單（彙整別名簿、預約排程與本機直播庫，不碰 Tkinter 元件、不洩漏本機路徑）。"""
        query = str((params or {}).get("query") or "").strip()
        sched_items = self.live_scheduler.list_items() if hasattr(self, "live_scheduler") else []
        channels = collect_known_channels(
            schedule_items=sched_items,
            query=query,
        )
        return {
            "ok": True,
            "count": len(channels),
            "channels": channels,
        }

    def _bridge_save_channel(self, payload: dict[str, Any]) -> dict[str, Any]:
        """儲存／更新主播綽號與公開頻道網址至本機 cache/channel_aliases.json。"""
        name = str(payload.get("name") or "")
        channel_url = str(payload.get("channel_url") or "")
        aliases = payload.get("aliases") if "aliases" in payload else None
        saved = save_channel_alias(name=name, channel_url=channel_url, aliases=aliases)
        return {
            "ok": True,
            "channel": saved,
        }

    def _bridge_probe_channel(self, payload: dict[str, Any]) -> dict[str, Any]:
        """探測指定頻道（支援主播名稱／綽號自動解析）目前直播與即將開播待機室。"""
        target = str(payload.get("target") or "").strip()
        sched_items = self.live_scheduler.list_items() if hasattr(self, "live_scheduler") else []
        is_local = bool(self._bridge_snapshot.get("local_only")) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        return probe_channel_streams(
            target,
            local_only=is_local,
            schedule_items=sched_items,
        )

    def _bridge_schedule_live(self, payload: dict[str, Any]) -> dict[str, Any]:
        """透過執行緒安全方式寫入預約側錄或頻道時間窗排程（UI 更新經 after(0, ...)）。"""
        from bot import LIVE_QUALITY_PRESETS

        raw_url = str(payload.get("url") or "").strip()
        raw_target = str(payload.get("target") or "").strip()
        sched_items = self.live_scheduler.list_items() if hasattr(self, "live_scheduler") else []

        resolved_streamer = ""
        if raw_url:
            final_url, matched_name, _src = resolve_channel_target(
                raw_url,
                schedule_items=sched_items,
            )
            resolved_streamer = matched_name
            if raw_target and not resolved_streamer and "://" not in raw_target:
                resolved_streamer = _sched_clean_text(raw_target, 100)
        elif raw_target:
            final_url, matched_name, _src = resolve_channel_target(
                raw_target,
                schedule_items=sched_items,
            )
            resolved_streamer = matched_name
        else:
            raise ValueError(tr_log("請至少提供 url 或 target。"))

        start_ts = parse_schedule_time_input(payload.get("start_time"))
        end_ts = parse_schedule_time_input(payload.get("end_time"))
        if start_ts > 0.0 and end_ts > 0.0 and end_ts <= start_ts:
            raise ValueError(tr_log("end_time 必須晚於 start_time。"))

        snap_dict = self._bridge_snapshot if isinstance(getattr(self, "_bridge_snapshot", None), dict) else {}
        raw_quality = payload.get("quality")
        if raw_quality is None or not str(raw_quality).strip():
            snap_q = str(snap_dict.get("default_live_quality") or "").strip().lower()
            if not snap_q and hasattr(self, "generic_quality_var"):
                try:
                    snap_q = _map_generic_quality_to_live_preset(self.generic_quality_var.get())
                except Exception:
                    snap_q = "best"
            quality = normalize_live_quality_preset(snap_q or "best")
        else:
            q_cand = str(raw_quality).strip().lower()
            if q_cand not in LIVE_QUALITY_PRESETS:
                raise ValueError(
                    tr_log(f"不支援的畫質預設：{q_cand}（僅允許 {', '.join(LIVE_QUALITY_PRESETS)}）。")
                )
            quality = q_cand

        title = _sched_clean_text(payload.get("title"), 200)
        category = _sched_clean_text(payload.get("category"), 100)

        if end_ts > 0.0 or _sched_is_channel_url(final_url):
            mode = MODE_CHANNEL_WINDOW
            if end_ts <= 0.0:
                base_ts = start_ts if start_ts > 0.0 else time.time()
                end_ts = base_ts + 4.0 * 3600.0
        else:
            mode = MODE_WAITING_ROOM

        item = self.live_scheduler.add_item(
            url=final_url,
            mode=mode,
            title=title or resolved_streamer,
            streamer=resolved_streamer,
            scheduled_start_ts=start_ts,
            window_end_ts=end_ts if mode == MODE_CHANNEL_WINDOW else 0.0,
            quality=quality,
            target_group=category,
        )
        # 確保背景排程輪詢已啟動（透過主執行緒 after(0, ...) 執行，避免跨執行緒觸碰 Tk）
        try:
            self.after(0, self._start_live_scheduler_if_allowed)
        except (tk.TclError, RuntimeError):
            pass

        is_local = bool(snap_dict.get("local_only")) or (
            os.environ.get("VTCLIP_LOCAL_ONLY_PRIVACY", "").strip() == "1"
        )
        resp: dict[str, Any] = {
            "ok": True,
            "schedule": {
                "id": item.id,
                "url": item.url,
                "mode": item.mode,
                "status": item.status,
                "title": item.title,
                "streamer": item.streamer,
                "quality": item.quality,
                "category": item.target_group,
                "scheduled_start_ts": item.scheduled_start_ts,
                "scheduled_start_time": _sched_format_iso(item.scheduled_start_ts),
                "window_end_ts": item.window_end_ts,
                "window_end_time": _sched_format_iso(item.window_end_ts),
            },
        }
        if is_local:
            resp["local_only"] = True
            resp["local_only_warning"] = t("planner.local_only_banner")
        return resp

    def _queue_bridge_set_language(self, payload: dict[str, Any]) -> dict[str, Any]:
        """接收瀏覽器插件 POST /api/set_language：於主執行緒二次檢查鎖定狀態後安全切換語系（防 TOCTOU）。"""
        req_lang = normalize_language_code(payload.get("ui_language") or payload.get("lang"))
        if self._has_any_active_background_task():
            return {
                "ok": False,
                "locked": True,
                "ui_language": get_language(),
                "language_locked": True,
                "error": t("msg.lang_locked_tip"),
            }

        done = threading.Event()
        result_box: dict[str, Any] = {}

        def _apply_from_bridge() -> None:
            try:
                if getattr(self, "_shutdown_started", False):
                    result_box["res"] = {
                        "ok": False,
                        "locked": False,
                        "ui_language": get_language(),
                        "language_locked": False,
                        "error": tr_log("主程式正在關閉，無法切換語言。"),
                    }
                    return
                if self._has_any_active_background_task():
                    try:
                        self._sync_ui_language_lock()
                    except Exception:
                        pass
                    result_box["res"] = {
                        "ok": False,
                        "locked": True,
                        "ui_language": get_language(),
                        "language_locked": True,
                        "error": t("msg.lang_locked_tip"),
                    }
                    return
                if hasattr(self, "ui_language_var"):
                    self.ui_language_var.set(UI_LANGUAGE_LABELS.get(req_lang, UI_LANGUAGE_LABELS[DEFAULT_LANGUAGE]))
                self._apply_ui_language(save=True, force=False)
                result_box["res"] = {
                    "ok": True,
                    "locked": False,
                    "ui_language": get_language(),
                    "language_locked": False,
                }
            except Exception as exc:
                result_box["res"] = {
                    "ok": False,
                    "locked": False,
                    "ui_language": get_language(),
                    "language_locked": bool(self._has_any_active_background_task()),
                    "error": str(exc) or tr_log("切換語言失敗。"),
                }
            finally:
                done.set()

        try:
            self.after(0, _apply_from_bridge)
        except (tk.TclError, RuntimeError):
            return {
                "ok": False,
                "locked": False,
                "ui_language": get_language(),
                "language_locked": False,
                "error": tr_log("主程式視窗已關閉，無法切換語言。"),
            }
        if not done.wait(timeout=3.0):
            return {
                "ok": False,
                "locked": False,
                "ui_language": get_language(),
                "language_locked": bool(self._has_any_active_background_task()),
                "error": tr_log("主程式忙碌，切換語言逾時，請稍後重試。"),
            }
        return result_box.get("res") or {
            "ok": False,
            "locked": False,
            "ui_language": get_language(),
            "language_locked": bool(self._has_any_active_background_task()),
            "error": tr_log("切換語言失敗。"),
        }

    def _bridge_check_live_url(self, url: str) -> bool:
        """後端二次防呆：檢查目標網址是否為進行中直播（供本機橋接攔截區間下載請求；具短期 TTL 快取與縮短逾時）。"""
        u = str(url or "").strip()
        if not u:
            return False
        skey = compute_stream_key(u)
        cache_key = skey or u
        blocked_msg = (
            "🔒 已攔截：進行中直播的時間軸尚未固定，不支援分段區間下載；"
            "請先用「Alt+M」暫存時間點（關台後再批次下載），或改按「直接下載影片」進行整場側錄。"
        )
        for it in self._active_live_records_snapshot():
            if (skey and str(it.get("stream_key") or "") == skey) or str(it.get("url") or "") == u:
                self.log(blocked_msg)
                return True
        now_mono = time.monotonic()
        probe_lock = getattr(self, "_bridge_live_probe_lock", None)
        probe_cache = getattr(self, "_bridge_live_probe_cache", None)
        if probe_lock is not None and isinstance(probe_cache, dict):
            with probe_lock:
                cached = probe_cache.get(cache_key)
                if cached is not None:
                    expires_at, cached_live = cached
                    if now_mono < expires_at:
                        if cached_live:
                            self.log(blocked_msg)
                        return bool(cached_live)
                    probe_cache.pop(cache_key, None)
        browser_sel = str(self._bridge_snapshot.get("browser") or "").strip() or None
        is_live_now, _meta = probe_is_live_stream(u, cookies_from_browser=browser_sel, timeout_sec=6.0)
        is_live_bool = bool(is_live_now)
        if probe_lock is not None and isinstance(probe_cache, dict):
            ttl_sec = 15.0
            exp = time.monotonic() + ttl_sec
            with probe_lock:
                if len(probe_cache) >= 128:
                    cur_t = time.monotonic()
                    stale_keys = [k for k, (t_exp, _v) in probe_cache.items() if t_exp <= cur_t]
                    for k in stale_keys:
                        probe_cache.pop(k, None)
                    if len(probe_cache) >= 128:
                        oldest_key = min(probe_cache, key=lambda k: probe_cache[k][0])
                        probe_cache.pop(oldest_key, None)
                probe_cache[cache_key] = (exp, is_live_bool)
        if is_live_bool:
            self.log(blocked_msg)
            return True
        return False

    def _start_local_bridge(self, silent: bool = False) -> bool:
        try:
            port = int(self.bridge_port_var.get().strip())
        except (TypeError, ValueError):
            port = DEFAULT_BRIDGE_PORT
        if not 1024 <= port <= 65535:
            self.log(tr_log("[瀏覽器插件] 橋接埠號需介於 1024 至 65535。"))
            return False
        if self._bridge_server is not None:
            self._bridge_server.stop()
            self._bridge_server = None
        token = self.bridge_token_var.get().strip()
        if not token:
            token = generate_bridge_token()
            self.bridge_token_var.set(token)
        server = LocalBridgeServer(
            port=port,
            token=token,
            get_status=lambda: dict(self._bridge_snapshot),
            get_detailed_status=self._get_bridge_detailed_status,
            on_send_url=self._queue_bridge_url,
            on_add_marker=self._queue_bridge_marker,
            on_focus=self._queue_bridge_focus,
            on_open_settings=self._queue_bridge_open_settings,
            on_stop_task=self._queue_bridge_stop,
            on_set_language=self._queue_bridge_set_language,
            check_live_url=self._bridge_check_live_url,
            on_cloud_trim_point=self._bridge_cloud_trim_point,
            get_highlights=self._get_bridge_highlights_snapshot,
            on_list_channels=self._bridge_list_channels,
            on_save_channel=self._bridge_save_channel,
            on_probe_channel=self._bridge_probe_channel,
            on_schedule_live=self._bridge_schedule_live,
            on_list_library=self._bridge_list_library,
            on_check_env=self._bridge_check_env,
            on_install_env_component=self._bridge_install_env_component,
            on_search_transcripts=self._bridge_search_transcripts,
            on_get_transcript=self._bridge_get_transcript,
            on_load_vod=self._bridge_load_vod,
            on_edit_highlights=self._bridge_edit_highlights,
            on_run_analysis=self._bridge_run_analysis,
            on_export_clips=self._bridge_export_clips,
            on_separate_vocals=self._bridge_separate_vocals,
            on_transcribe=self._bridge_transcribe,
            on_list_glossary=self._bridge_list_glossary,
            on_edit_glossary=self._bridge_edit_glossary,
            on_get_streamer_memory=self._bridge_get_streamer_memory,
            on_update_streamer_memory=self._bridge_update_streamer_memory,
            on_create_relay_or_collab=self._bridge_create_relay_or_collab,
            on_start_relay=self._bridge_start_relay,
            on_get_relay_status=self._bridge_get_relay_status,
            on_cancel_relay=self._bridge_cancel_relay,
        )
        project_root = Path(__file__).resolve().parent
        def _bg_launcher_setup() -> None:
            try:
                register_vtpulse_url_protocol(project_root, log=self.log)
            except Exception:
                pass
            if os.environ.get("VTPULSE_TEST_MODE") != "1":
                try:
                    ensure_desktop_shortcut_once(project_root, log=self.log)
                except Exception:
                    pass
        threading.Thread(target=_bg_launcher_setup, daemon=True, name="vtp-launcher-setup").start()
        if not server.start():
            self._bridge_server = None
            self._bridge_snapshot["connected"] = False
            msg = f"[瀏覽器插件] 無法監聽 127.0.0.1:{port}：{server.last_error}。請檢查埠號是否已被使用。"
            if not silent:
                self.log(msg)
            else:
                self.after(400, lambda m=msg: self.log(m))
            return False
        self._bridge_server = server
        self._refresh_bridge_snapshot(schedule_next=False)
        self._write_bridge_pairing_config()
        if not silent:
            self.log(tr_log(f"[瀏覽器插件] 本機橋接已啟動：127.0.0.1:{port}。"))
        return True

    def _write_bridge_pairing_config(self) -> bool:
        config_path = Path(__file__).resolve().parent / "browser_extension" / "bridge_config.json"
        try:
            write_bridge_pairing_config(
                config_path,
                int(self.bridge_port_var.get().strip() or DEFAULT_BRIDGE_PORT),
                self.bridge_token_var.get().strip(),
            )
        except (OSError, TypeError, ValueError) as exc:
            self.log(tr_log(f"[瀏覽器插件] 無法更新自動配對檔：{exc}"))
            return False
        return True

    def _stop_local_bridge(self, silent: bool = False) -> None:
        if self._bridge_server is not None:
            self._bridge_server.stop()
            self._bridge_server = None
        self._refresh_bridge_snapshot(schedule_next=False)
        if not silent:
            self.log(tr_log("[瀏覽器插件] 本機橋接已停止。"))

    def _apply_bridge_settings(self, enabled: bool, port_text: str) -> bool:
        try:
            port = int(str(port_text).strip())
        except (TypeError, ValueError):
            return False
        if not 1024 <= port <= 65535:
            return False
        self.bridge_port_var.set(str(port))
        self.bridge_enabled_var.set(bool(enabled))
        if enabled:
            ok = self._start_local_bridge()
            if not ok:
                self.bridge_enabled_var.set(False)
        else:
            self._stop_local_bridge()
            ok = True
            self._write_bridge_pairing_config()
        if not ok:
            self._write_bridge_pairing_config()
        self._save_config()
        self._refresh_bridge_snapshot(schedule_next=False)
        return ok

    def open_browser_bridge_dialog(self) -> None:
        if self._bridge_settings_window is not None and self._bridge_settings_window.winfo_exists():
            self._bridge_settings_window.lift()
            self._bridge_settings_window.focus_force()
            return
        win = tk.Toplevel(self)
        self._bridge_settings_window = win
        win.title(tr_text("瀏覽器插件橋接設定"))
        win.transient(self)

        bg_run_var = tk.BooleanVar(value=bool(self.background_run_var.get()))
        stream_mode_var = tk.StringVar(
            value=BRIDGE_STREAM_MODE_LABELS.get(
                self.bridge_stream_mode_var.get(),
                BRIDGE_STREAM_MODE_LABELS["full_analyze"],
            )
        )
        video_quality_var = tk.StringVar(
            value=self.bridge_video_quality_var.get().strip() or "最高畫質 MP4（預設）"
        )
        enabled_var = tk.BooleanVar(value=bool(self.bridge_enabled_var.get()))
        port_var = tk.StringVar(value=str(self.bridge_port_var.get() or DEFAULT_BRIDGE_PORT))
        status_var = tk.StringVar()

        def _capture_snapshot() -> tuple[Any, ...]:
            return (
                bool(bg_run_var.get()),
                to_canonical_zh(stream_mode_var.get().strip()),
                to_canonical_zh(video_quality_var.get().strip()),
                bool(enabled_var.get()),
                port_var.get().strip(),
            )

        initial_snapshot = [_capture_snapshot()]

        def _is_dirty() -> bool:
            return _capture_snapshot() != initial_snapshot[0]

        def _close() -> None:
            self._bridge_settings_window = None
            if win.winfo_exists():
                win.destroy()

        def _save_and_close() -> bool:
            port_txt = port_var.get().strip()
            try:
                port_num = int(port_txt)
            except (TypeError, ValueError):
                port_num = -1
            if not 1024 <= port_num <= 65535:
                status_var.set(tr_log("設定失敗：請確認埠號為 1024 至 65535，且沒有被其他程式占用。"))
                return False

            reverse_mode = {to_canonical_zh(lbl): key for key, lbl in BRIDGE_STREAM_MODE_LABELS.items()}
            new_mode_key = reverse_mode.get(to_canonical_zh(stream_mode_var.get().strip()))
            if new_mode_key:
                self.bridge_stream_mode_var.set(new_mode_key)
            self.bridge_video_quality_var.set(to_canonical_zh(video_quality_var.get().strip()) or "最高畫質 MP4（預設）")
            self.background_run_var.set(bool(bg_run_var.get()))

            need_bridge_apply = (
                bool(enabled_var.get()) != bool(self.bridge_enabled_var.get())
                or str(port_num) != str(self.bridge_port_var.get()).strip()
            )
            if need_bridge_apply:
                if not self._apply_bridge_settings(bool(enabled_var.get()), str(port_num)):
                    status_var.set(tr_log("設定失敗：請確認埠號為 1024 至 65535，且沒有被其他程式占用。"))
                    return False
            else:
                self._save_config()
            initial_snapshot[0] = _capture_snapshot()
            _update_dirty_state()
            status_var.set(self._bridge_status_text())
            _close()
            return True

        def _request_close(_event: object = None) -> None:
            if not _is_dirty():
                _close()
                return
            from ui_theme import ask_unsaved_changes_three_way

            ans = ask_unsaved_changes_three_way(win)
            if ans is True:
                _save_and_close()
            elif ans is False:
                _close()

        footer = ttk.Frame(win)
        footer.pack(side="bottom", fill="x", padx=14, pady=(4, 10))
        cancel_btn = ttk.Button(footer, text=tr_text("取消"), command=_request_close)
        cancel_btn.pack(side="right")
        save_btn = ttk.Button(
            footer,
            text=t("ai.settings_save_apply_btn"),
            command=_save_and_close,
            style="Primary.TButton",
            state="disabled",
        )
        save_btn.pack(side="right", padx=(0, 6))

        def _update_dirty_state(*_args: object) -> None:
            if save_btn.winfo_exists():
                save_btn.configure(state="normal" if _is_dirty() else "disabled")

        scroll_outer, scroll_inner, bridge_canvas, _bridge_sb = create_scrollable_frame(win)
        scroll_outer.pack(side="top", fill="both", expand=True)
        box = ttk.Frame(scroll_inner, padding=14)
        box.pack(fill="both", expand=True)
        ttk.Label(box, text="瀏覽器插件本機橋接", font=("Microsoft JhengHei UI", 12, "bold")).pack(anchor="w")
        ttk.Label(box, textvariable=status_var, foreground="#1769aa", wraplength=520, justify="left").pack(anchor="w", pady=(7, 10))
        ttk.Label(box, text="安裝只需兩步：", justify="left").pack(anchor="w", pady=(0, 2))
        step_one = ttk.Frame(box)
        step_one.pack(anchor="w", fill="x", pady=(0, 4))
        ttk.Label(step_one, text="１．在 Chrome／Edge 開啟").pack(side="left")
        self._make_bridge_link(step_one, "chrome://extensions", "chrome", status_var)
        ttk.Label(step_one, text="或").pack(side="left", padx=3)
        self._make_bridge_link(step_one, "edge://extensions", "edge", status_var)
        ttk.Label(step_one, text="，再開啟「開發人員模式」。").pack(side="left")
        ttk.Label(
            box,
            text="２．按下方按鈕開啟資料夾，再按「載入未封裝項目」選取 browser_extension 資料夾；配對會自動完成。",
            justify="left", wraplength=540,
        ).pack(anchor="w", pady=(0, 8))
        ttk.Button(box, text="開啟資料夾（複製上方路徑列 browser_extension）", command=self._open_browser_extension_folder).pack(anchor="w", pady=(0, 8))
        ttk.Checkbutton(
            box,
            text="關閉主視窗時改為背景運行（不中斷下載與插件連線）",
            variable=bg_run_var,
        ).pack(anchor="w", pady=(0, 8))
        download_defaults = ttk.LabelFrame(box, text="插件背景下載預設", padding=8)
        download_defaults.pack(fill="x", pady=(0, 8))
        mode_row = ttk.Frame(download_defaults)
        mode_row.pack(fill="x", pady=2)
        ttk.Label(mode_row, text="直播一條龍：").pack(side="left")
        mode_choice = ttk.Combobox(
            mode_row,
            textvariable=stream_mode_var,
            values=list(BRIDGE_STREAM_MODE_LABELS.values()),
            state="readonly",
        )
        mode_choice.pack(side="left", fill="x", expand=True)
        quality_row = ttk.Frame(download_defaults)
        quality_row.pack(fill="x", pady=2)
        ttk.Label(quality_row, text="影片下載畫質：").pack(side="left")
        ttk.Combobox(
            quality_row,
            textvariable=video_quality_var,
            values=list(GENERIC_QUALITY_MAP.keys()),
            state="readonly",
        ).pack(side="left", fill="x", expand=True)

        advanced_toggle = ttk.Button(box, text="進階設定 ▸")
        advanced_toggle.pack(anchor="w", pady=(0, 4))
        advanced = ttk.LabelFrame(box, text="進階手動設定", padding=8)
        ttk.Checkbutton(advanced, text="啟用本機橋接（僅監聽 127.0.0.1）", variable=enabled_var).pack(anchor="w", pady=(0, 4))
        port_row = ttk.Frame(advanced)
        port_row.pack(fill="x", pady=3)
        ttk.Label(port_row, text="監聽埠號：").pack(side="left")
        ttk.Entry(port_row, textvariable=port_var, width=9).pack(side="left")
        token_row = ttk.Frame(advanced)
        token_row.pack(fill="x", pady=3)
        ttk.Label(token_row, text="本機 Token：").pack(side="left")
        ttk.Entry(token_row, textvariable=self.bridge_token_var, width=44).pack(side="left", fill="x", expand=True, padx=(3, 4))
        ttk.Button(token_row, text="複製 Token", command=lambda: self._copy_bridge_token(status_var)).pack(side="left")
        ttk.Button(advanced, text="重新產生 Token…", command=lambda: self._confirm_regenerate_bridge_token(status_var)).pack(anchor="w", pady=(5, 6))

        for _v in (bg_run_var, stream_mode_var, video_quality_var, enabled_var, port_var):
            _v.trace_add("write", _update_dirty_state)

        def _sync_bridge_canvas() -> None:
            win.update_idletasks()
            bridge_canvas.configure(
                width=580,
                height=min(480, max(240, scroll_inner.winfo_reqheight() + 8)),
            )

        def _toggle_advanced() -> None:
            if advanced.winfo_manager():
                advanced.pack_forget()
                advanced_toggle.configure(text=tr_text("進階設定 ▸"))
            else:
                advanced.pack(fill="x", pady=(2, 8))
                advanced_toggle.configure(text=tr_text("進階設定 ▾"))
            _sync_bridge_canvas()
            self._fit_dialog_to_content(win, min_w=500, max_w=700, min_h=200, max_h=600)

        advanced_toggle.configure(command=_toggle_advanced)
        win.protocol("WM_DELETE_WINDOW", _request_close)
        win.bind("<Escape>", _request_close)
        win._bridge_dialog_refs = {
            "bg_run_var": bg_run_var,
            "stream_mode_var": stream_mode_var,
            "video_quality_var": video_quality_var,
            "enabled_var": enabled_var,
            "port_var": port_var,
            "save_btn": save_btn,
            "cancel_btn": cancel_btn,
            "is_dirty": _is_dirty,
            "save_and_close": _save_and_close,
            "request_close": _request_close,
        }
        _sync_bridge_canvas()
        self._fit_dialog_to_content(win, min_w=500, max_w=700, min_h=200, max_h=600)
        try:
            win.grab_set()
        except tk.TclError:
            pass
        initial_snapshot[0] = _capture_snapshot()
        _update_dirty_state()
        status_var.set(self._bridge_status_text())

        def _update_status() -> None:
            if not win.winfo_exists():
                self._bridge_settings_window = None
                return
            status_var.set(self._bridge_status_text())
            win.after(1000, _update_status)

        win.after(1000, _update_status)

    def _make_bridge_link(self, parent: tk.Misc, text: str, browser: str, status_var: tk.StringVar) -> None:
        label = tk.Label(parent, text=text, fg="#0563C1", cursor="hand2", font=("Microsoft JhengHei UI", 9, "underline"))
        label.pack(side="left")
        label.bind("<Button-1>", lambda _event, url=text, pref=browser: self._open_browser_internal_url(url, pref, status_var))

    def _open_browser_internal_url(self, url: str, prefer: str, status_var: tk.StringVar) -> None:
        # Chromium 安全限制會阻擋外部命令列直接導向 chrome:// 或 edge:// 內部特權頁，
        # 因此一律先複製網址到剪貼簿，再喚起瀏覽器請使用者貼上網址列（Ctrl+V -> Enter）。
        copied = False
        try:
            self.clipboard_clear()
            self.clipboard_append(url)
            copied = True
        except tk.TclError:
            pass
        found = find_chromium_executable(prefer)
        if found:
            try:
                popen_kw: dict[str, Any] = {"close_fds": True}
                if os.name == "nt":
                    popen_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.Popen([found[1]], **popen_kw)
                if copied:
                    status_var.set(
                        tr_log(f"已複製「{url}」並喚起 {found[0]}（瀏覽器安全限制無法直接導向內部頁，請於網址列按 Ctrl+V 並 Enter）。")
                    )
                else:
                    status_var.set(tr_log(f"已喚起 {found[0]}，請於網址列手動輸入 {url}。"))
                return
            except OSError as exc:
                self.log(tr_log(f"[瀏覽器插件] 無法啟動{found[0]}：{exc}"))
        if copied:
            status_var.set(tr_log(f"找不到指定瀏覽器，已複製「{url}」，請貼到瀏覽器網址列並按 Enter。"))

    def _bridge_stream_mode_display_var(self) -> tk.StringVar:
        var = tk.StringVar(value=BRIDGE_STREAM_MODE_LABELS.get(self.bridge_stream_mode_var.get(), BRIDGE_STREAM_MODE_LABELS["full_analyze"]))
        self._bridge_stream_mode_label_var = var
        return var

    def _save_bridge_plugin_defaults(self) -> None:
        selected = getattr(self, "_bridge_stream_mode_label_var", None)
        if selected is not None:
            reverse = {label: key for key, label in BRIDGE_STREAM_MODE_LABELS.items()}
            key = reverse.get(selected.get())
            if key:
                self.bridge_stream_mode_var.set(key)
        self._save_config()

    def _bridge_status_text(self) -> str:
        server = self._bridge_server
        if server is not None and server.running:
            return f"狀態：運作中，監聽 127.0.0.1:{server.port}。"
        if server is not None and server.last_error:
            return f"狀態：啟動失敗。{server.last_error}"
        return "狀態：已停止。"

    def _copy_bridge_token(self, status_var: Optional[tk.StringVar] = None) -> None:
        try:
            self.clipboard_clear()
            self.clipboard_append(self.bridge_token_var.get())
            if status_var is not None:
                status_var.set(tr_log("Token 已複製到剪貼簿。"))
        except tk.TclError:
            if status_var is not None:
                status_var.set(tr_log("無法存取剪貼簿，請手動複製 Token。"))

    def _confirm_regenerate_bridge_token(self, status_var: Optional[tk.StringVar] = None) -> None:
        def _regenerate() -> None:
            self.bridge_token_var.set(generate_bridge_token())
            if self._bridge_server is not None:
                enabled = self.bridge_enabled_var.get()
                port = self.bridge_port_var.get()
                self._apply_bridge_settings(enabled, port)
            else:
                self._write_bridge_pairing_config()
                self._save_config()
            if status_var is not None:
                status_var.set(tr_log("已更新 Token，並同步寫入插件配對檔。"))

        self._show_bridge_confirmation(
            "重新產生本機 Token",
            "重新產生後，舊 Token 會立即失效；最新配對資訊會自動寫入插件資料夾。",
            _regenerate,
            yes_text="重新產生",
        )

    def _open_browser_extension_folder(self) -> None:
        folder = Path(__file__).resolve().parent / "browser_extension"
        if folder.is_dir():
            try:
                self.clipboard_clear()
                self.clipboard_append(str(folder))
            except tk.TclError:
                pass
            self._open_local_file(folder)
        else:
            self.log(tr_log(f"[瀏覽器插件] 找不到插件資料夾：{folder}"))

    def _show_bridge_confirmation(
        self,
        title: str,
        message: str,
        on_yes: Callable[[], None],
        yes_text: str = "確定",
        no_text: str = "取消",
        on_no: Optional[Callable[[], None]] = None,
    ) -> None:
        win = tk.Toplevel(self)
        win.title(title)
        win.transient(self)
        win.grab_set()
        buttons = ttk.Frame(win)
        buttons.pack(side="bottom", fill="x", padx=16, pady=(6, 14))
        raw_msg = str(message or "").strip()
        if raw_msg.count("\n") >= 5 or len(raw_msg) >= 260:
            scroll_outer, _txt, _sb = create_scrollable_readonly_text(win, raw_msg, min_lines=5, max_lines=14, width=64)
            scroll_outer.pack(side="top", fill="both", expand=True, padx=16, pady=(16, 6))
        else:
            ttk.Label(win, text=raw_msg, justify="left", wraplength=540).pack(side="top", anchor="w", padx=16, pady=(16, 10))

        def _yes() -> None:
            win.destroy()
            on_yes()

        def _no() -> None:
            win.destroy()
            if on_no is not None:
                on_no()

        ttk.Button(buttons, text=yes_text, command=_yes).pack(side="right", padx=(6, 0))
        ttk.Button(buttons, text=no_text, command=_no).pack(side="right")
        win.protocol("WM_DELETE_WINDOW", _no)
        win.bind("<Escape>", lambda _event: _no())
        self._fit_dialog_to_content(win, min_w=450, max_w=680, min_h=150, max_h=300)

    def _queue_bridge_url(self, payload: dict[str, Any]) -> str:
        """由橋接執行緒排入 Tk 主執行緒，等待快速預檢／入列結果後回覆插件。"""
        result: dict[str, Any] = {}
        done = threading.Event()

        def _dispatch(data: dict[str, Any] = dict(payload)) -> None:
            try:
                result["message"] = self._handle_bridge_url(data)
            except Exception as exc:
                result["error"] = str(exc) or "主程式無法接受此背景任務。"
            finally:
                done.set()

        try:
            self.after(0, _dispatch)
        except (tk.TclError, RuntimeError) as exc:
            raise RuntimeError(tr_log("主程式已關閉，無法加入背景任務。")) from exc
        if not done.wait(timeout=10.0):
            raise RuntimeError(tr_log("主程式忙碌，背景任務預檢逾時，請稍後重試。"))
        if result.get("error"):
            raise RuntimeError(str(result["error"]))
        return str(result.get("message") or "已加入背景任務。")

    def _queue_bridge_stop(self, payload: dict[str, Any]) -> dict[str, Any]:
        """由橋接執行緒排入 Tk 主執行緒，安全執行優雅停止（單場直播／VOD／全部）。"""
        result_box: dict[str, Any] = {}
        err_box: dict[str, str] = {}
        done = threading.Event()

        def _dispatch(data: dict[str, Any] = dict(payload)) -> None:
            try:
                result_box["data"] = self._handle_bridge_stop(data)
            except Exception as exc:
                err_box["error"] = str(exc) or "主程式無法執行停止指令。"
            finally:
                done.set()

        try:
            self.after(0, _dispatch)
        except (tk.TclError, RuntimeError) as exc:
            raise RuntimeError(tr_log("主程式已關閉，無法執行停止指令。")) from exc
        if not done.wait(timeout=5.0):
            raise RuntimeError(tr_log("主程式忙碌，停止指令逾時，請稍後重試。"))
        if err_box.get("error"):
            raise RuntimeError(err_box["error"])
        return dict(result_box.get("data") or {"message": "已送出停止指令。"})

    def _handle_bridge_stop(self, payload: dict[str, Any]) -> dict[str, Any]:
        """於 Tk 主執行緒執行：優雅停止指定直播側錄、目前 VOD 或全部進行中任務。"""
        target = str(payload.get("target") or "all").strip() or "all"
        active_lives = self._active_live_records_snapshot()

        if target.lower() == "all":
            stopped_lives = 0
            for it in active_lives:
                self.log(tr_log(f"[瀏覽器插件停止] 正在優雅停止並存檔：{it.get('title') or it.get('url')}"))
                it["token"].cancel()
                stopped_lives += 1

            stopped_vod = False
            self._generic_preempt_target_id = None
            if self._vod_cancel_token is not None:
                self.log(tr_log("[瀏覽器插件停止] 正在中止目前直播／VOD 下載任務..."))
                self._vod_cancel_token.cancel()
                stopped_vod = True
            if self._generic_cancel_token is not None:
                self.log_generic(tr_log("[瀏覽器插件停止] 正在中止目前影片下載任務..."))
                self._generic_cancel_token.cancel()
                stopped_vod = True
            if self._media_cancel_token is not None:
                self.log_media(tr_log("[瀏覽器插件停止] 正在中止目前圖片／GIF 下載任務..."))
                self._media_cancel_token.cancel()
                stopped_vod = True

            cleared_queue = 0
            with self._generic_queue_lock:
                before_len = len(self._generic_tasks)
                self._generic_tasks = [t for t in self._generic_tasks if t.status not in ("探測中", "排隊中", "已暫停")]
                cleared_queue += max(0, before_len - len(self._generic_tasks))
            if self._bridge_stream_queue:
                cleared_queue += len(self._bridge_stream_queue)
                self._bridge_stream_queue.clear()
            self._vod_paused_for_live = False
            self._refresh_generic_queue_tree()
            self._sync_live_stop_buttons()
            self._refresh_bridge_snapshot(schedule_next=False)

            if stopped_lives > 0:
                msg = f"已送出全部停止指令（正在寫入 {stopped_lives} 場直播的 MKV 檔尾並歸檔，且已清空待下載佇列）。"
            elif stopped_vod or cleared_queue > 0:
                msg = "已送出全部停止指令，正在中止目前任務並清空待下載佇列。"
            else:
                msg = "目前沒有進行中的側錄或下載任務。"
            return {
                "message": msg,
                "stopped_lives": stopped_lives,
                "stopped_vod": stopped_vod,
                "cleared_queue": cleared_queue,
            }

        if target.lower() == "vod":
            stopped_vod = False
            self._generic_preempt_target_id = None
            if self._vod_cancel_token is not None:
                self.log(tr_log("[瀏覽器插件停止] 正在中止目前直播／VOD 下載任務..."))
                self._vod_cancel_token.cancel()
                stopped_vod = True
            if self._generic_cancel_token is not None:
                self.log_generic(tr_log("[瀏覽器插件停止] 正在中止目前影片下載任務..."))
                self._generic_cancel_token.cancel()
                stopped_vod = True
            with self._generic_queue_lock:
                for t in self._generic_tasks:
                    if t.status == "已暫停":
                        t.status = "已停止"
                        t.note = "已由插件停止"
                        stopped_vod = True
            self._vod_paused_for_live = False
            self._refresh_generic_queue_tree()
            self._sync_live_stop_buttons()
            self._refresh_bridge_snapshot(schedule_next=False)
            return {
                "message": "已送出停止指令，正在中止目前 VOD 任務。" if stopped_vod else "目前沒有進行中的 VOD 任務。",
                "stopped_lives": 0,
                "stopped_vod": stopped_vod,
            }

        # 精準停止指定 stream_key 或正規化網址的單場直播（不影響平行側錄池中的其他場次）
        def _norm_url_for_match(raw_u: str) -> str:
            u_txt = str(raw_u or "").strip()
            if not u_txt:
                return ""
            try:
                sp = urllib.parse.urlsplit(u_txt)
                ignored = {
                    "t", "time_continue", "si", "pp", "feature", "index", "start_radio",
                    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "spm_id_from",
                }
                q_items = sorted(
                    (k, v)
                    for k, v in urllib.parse.parse_qsl(sp.query, keep_blank_values=False)
                    if k.lower() not in ignored
                )
                return urllib.parse.urlunsplit(
                    (sp.scheme.lower(), sp.netloc.lower(), sp.path.rstrip("/"), urllib.parse.urlencode(q_items), "")
                )
            except Exception:
                return u_txt

        target_is_url = target.startswith("http://") or target.startswith("https://")
        target_skey = compute_stream_key(target) if target_is_url else target
        target_norm_url = _norm_url_for_match(target) if target_is_url else ""

        matched: List[dict[str, Any]] = []
        for it in active_lives:
            it_skey = str(it.get("stream_key") or "").strip()
            it_url = str(it.get("url") or "").strip()
            it_norm_url = _norm_url_for_match(it_url) if it_url else ""
            if (
                (it_skey and (it_skey == target or (target_skey and it_skey == target_skey)))
                or (it_url and it_url == target)
                or (target_norm_url and it_norm_url and it_norm_url == target_norm_url)
            ):
                matched.append(it)

        if not matched:
            return {
                "message": "找不到對應的進行中直播側錄（可能已結束並歸檔）。",
                "stopped_lives": 0,
                "stopped_vod": False,
            }

        titles: List[str] = []
        for it in matched:
            t_name = str(it.get("title") or it.get("url") or "直播")
            titles.append(t_name)
            self.log(tr_log(f"[瀏覽器插件停止] 正在優雅停止並存檔：{t_name}"))
            it["token"].cancel()
        self._sync_live_stop_buttons()
        self._refresh_bridge_snapshot(schedule_next=False)
        return {
            "message": f"已送出停止指令（{titles[0]}），正在寫入 MKV 檔尾並歸檔…",
            "stopped_lives": len(matched),
            "stopped_vod": False,
        }

    def _queue_bridge_focus(self) -> None:
        done = threading.Event()
        err_box: dict[str, str] = {}

        def _do() -> None:
            try:
                self._restore_and_focus_window()
            except Exception as exc:
                err_box["error"] = str(exc)
            finally:
                done.set()

        try:
            self.after(0, _do)
        except (tk.TclError, RuntimeError) as exc:
            raise RuntimeError(tr_log("主程式視窗已關閉，無法喚醒。")) from exc
        if not done.wait(timeout=3.0):
            raise RuntimeError(tr_log("主程式忙碌，喚醒視窗逾時，請稍後重試。"))
        if err_box.get("error"):
            raise RuntimeError(err_box["error"])

    def _queue_bridge_open_settings(self) -> None:
        done = threading.Event()
        err_box: dict[str, str] = {}

        def _open() -> None:
            try:
                self._restore_and_focus_window()
                if not self._shutdown_started:
                    self.open_settings_dialog()
            except Exception as exc:
                err_box["error"] = str(exc)
            finally:
                done.set()

        try:
            self.after(0, _open)
        except (tk.TclError, RuntimeError) as exc:
            raise RuntimeError(tr_log("主程式視窗已關閉，無法開啟設定。")) from exc
        if not done.wait(timeout=3.0):
            raise RuntimeError(tr_log("主程式忙碌，開啟設定視窗逾時，請稍後重試。"))
        if err_box.get("error"):
            raise RuntimeError(err_box["error"])

    def _restore_and_focus_window(self) -> None:
        try:
            if self._shutdown_started or not self.winfo_exists():
                return
            self.deiconify()
            self.state("normal")
            self.lift()
            if sys.platform == "win32":
                try:
                    import ctypes
                    hwnd = int(self.winfo_id())
                    parent_hwnd = ctypes.windll.user32.GetParent(hwnd) or hwnd
                    ctypes.windll.user32.ShowWindow(parent_hwnd, 9)  # SW_RESTORE
                    ctypes.windll.user32.SetForegroundWindow(parent_hwnd)
                except Exception:
                    pass
            self.attributes("-topmost", True)
            self.after(220, lambda: self.attributes("-topmost", False) if self.winfo_exists() else None)
            self.focus_force()
        except tk.TclError:
            pass

    def _handle_bridge_url(self, payload: dict[str, Any]) -> str:
        url = str(payload.get("url") or "").strip()
        action = str(payload.get("action") or "").strip()
        mode = str(payload.get("mode") or "configure").strip().lower()
        if action == "analyze_no_download":
            return self._enqueue_bridge_stream(payload, force_stream_mode="assets_analyze")
        if mode == "direct":
            if action == "download_video":
                return self._enqueue_direct_bridge_download(payload)
            if action == "download_media":
                return self._enqueue_bridge_media_download(payload)
            if action == "download_thumbnail":
                return self._enqueue_bridge_thumbnail_download(payload)
            if action == "load_stream":
                return self._enqueue_bridge_stream(payload)
            raise ValueError(tr_log("不支援的背景操作類型。"))
        self._restore_and_focus_window()
        if action == "load_stream":
            self.notebook.select(self._vod_tab)
            self.url_var.set(url)
            start_sec = payload.get("start_sec")
            end_sec = payload.get("end_sec")
            ranges_list = payload.get("ranges")
            self.vod_range_start_var.set("")
            self.vod_range_end_var.set("")
            if isinstance(ranges_list, list) and ranges_list:
                raw_pairs: List[tuple[int, int]] = []
                for item in ranges_list:
                    if isinstance(item, dict) and item.get("start_sec") is not None and item.get("end_sec") is not None:
                        s_i = int(float(item["start_sec"]))
                        e_i = int(float(item["end_sec"]))
                        if e_i > s_i >= 0:
                            raw_pairs.append((s_i, e_i))
                merged_pairs = merge_overlapping_segments(raw_pairs) if raw_pairs else []
                parts = [f"{format_seconds(s_i)}-{format_seconds(e_i)}" for s_i, e_i in merged_pairs]
                if len(merged_pairs) == 1:
                    self._vod_ranges = []
                    self.vod_range_start_var.set(format_seconds(merged_pairs[0][0]))
                    self.vod_range_end_var.set(format_seconds(merged_pairs[0][1]))
                elif len(merged_pairs) >= 2:
                    self._vod_ranges = list(merged_pairs)
                    self.vod_range_start_var.set("")
                    self.vod_range_end_var.set("")
                self._sync_vod_ranges_button()
                rng_hint = f"（共 {len(parts)} 段區間：{', '.join(parts)}）" if parts else ""
            else:
                self._vod_ranges = []
                self._sync_vod_ranges_button()
                if start_sec is not None:
                    self.vod_range_start_var.set(format_seconds(int(float(start_sec))))
                if end_sec is not None:
                    self.vod_range_end_var.set(format_seconds(int(float(end_sec))))
                rng_hint = (
                    f"（範圍 {self.vod_range_start_var.get() or '00:00:00'}～{self.vod_range_end_var.get() or t('range.tail')}）"
                    if (start_sec is not None or end_sec is not None)
                    else ""
                )
            self.log(tr_log(f"[瀏覽器插件] 已填入直播網址{rng_hint}：{url}"))
            if bool(payload.get("auto_pipeline")):
                self.run_full_pipeline()
            elif bool(payload.get("auto_load")):
                self.run_download_and_load()
            elif len(self._vod_ranges) >= 1:
                self.after(50, self.open_vod_ranges_dialog)
            return "已載入主程式並填入網址與多段時間範圍（可檢視或右鍵修改各段 IN / OUT）。" if rng_hint else "已填入主程式直播網址。"
        elif action == "download_video":
            self.notebook.select(self._dl_tab)
            existing = self.generic_url_text.get("1.0", "end").strip()
            if url not in existing.splitlines():
                self.generic_url_text.insert("end", url + "\n")
            start_sec = payload.get("start_sec")
            end_sec = payload.get("end_sec")
            self.generic_range_start_var.set("")
            self.generic_range_end_var.set("")
            if start_sec is not None:
                self.generic_range_start_var.set(format_seconds(int(float(start_sec))))
            if end_sec is not None:
                self.generic_range_end_var.set(format_seconds(int(float(end_sec))))
            self.log(tr_log(f"[瀏覽器插件] 已將影片網址送至全平台下載分頁：{url}"))
            return "已送至主程式影片下載分頁。"
        elif action == "download_media":
            self.notebook.select(self._media_tab)
            existing = self.media_url_text.get("1.0", "end").strip()
            if url not in existing.splitlines():
                self.media_url_text.insert("end", url + "\n")
            self.log(tr_log(f"[瀏覽器插件] 已將圖片／GIF 網址送至下載分頁：{url}"))
            return "已送至主程式圖片／GIF 分頁。"
        raise ValueError(tr_log("不支援的操作類型。"))

    def _enqueue_direct_bridge_download(self, payload: Mapping[str, Any]) -> str:
        url = str(payload.get("url") or "").strip()
        if not url:
            raise ValueError(tr_log("請提供有效的影片網址。"))
        try:
            start_sec = int(float(payload["start_sec"])) if payload.get("start_sec") is not None else None
            end_sec = int(float(payload["end_sec"])) if payload.get("end_sec") is not None else None
        except (TypeError, ValueError, OverflowError):
            raise ValueError(tr_log("影片下載時間範圍格式錯誤。"))
        quality = to_canonical_zh(self.bridge_video_quality_var.get().strip()) or "最高畫質 MP4（預設）"
        if quality not in GENERIC_QUALITY_MAP:
            raise ValueError(tr_log("設定中的影片下載畫質無效，請至主程式設定修正。"))
        if start_sec is not None and start_sec < 0 or end_sec is not None and end_sec < 0:
            raise ValueError(tr_log("影片下載時間範圍不可小於零秒。"))
        if start_sec is not None and end_sec is not None and end_sec <= start_sec:
            raise ValueError(tr_log("影片下載結束時間必須晚於起始時間。"))
        if self._is_generic_task_in_queue(url, quality, start_sec, end_sec):
            self.log_generic(tr_log(f"[瀏覽器插件] 相同網址與範圍已在佇列中：{url}"))
            return "相同網址與時間範圍已在下載佇列中。"
        out_dir = Path(self.generic_out_dir_var.get().strip() or (Path(__file__).resolve().parent / "video_downloads"))
        title = str(payload.get("title") or "").strip()
        segment_note = str(payload.get("note") or "").strip()[:500]
        guessed_stem = sanitize_download_title(title or Path(urllib.parse.urlsplit(url).path).stem or "video")
        ext = ".mp3" if "MP3" in quality else ".mp4"
        range_prefix = format_range_prefix(start_sec, end_sec) if (start_sec is not None or end_sec is not None) else ""
        existing_file = find_existing_generic_file(out_dir, guessed_stem, ext, url, self._url_map_by_path, range_prefix)
        if existing_file is not None:
            self.log_generic(tr_log(f"[瀏覽器插件] 偵測到重複檔案，已略過：{existing_file}"))
            return f"檔案已存在，已略過重複下載：{existing_file.name}"
        required = estimate_vod_download_bytes(
            duration_sec=max(0, (end_sec or 0) - (start_sec or 0)),
            video_only=True,
        ) if end_sec is not None else 500 * 1024 * 1024
        space = check_disk_space(out_dir, required)
        if space and not space[0]:
            raise ValueError("影片儲存位置空間不足（目前剩餘 {}，預估需要 {}）。".format(
                format_bytes_human(space[1]), format_bytes_human(space[2])
            ))
        raw_ranges = payload.get("ranges")
        merged_segments: Optional[List[tuple[int, int]]] = None
        if isinstance(raw_ranges, list) and raw_ranges:
            pairs: List[tuple[int, int]] = []
            for item in raw_ranges:
                if isinstance(item, dict) and item.get("start_sec") is not None and item.get("end_sec") is not None:
                    s_i = int(float(item["start_sec"]))
                    e_i = int(float(item["end_sec"]))
                    if e_i > s_i >= 0:
                        pairs.append((s_i, e_i))
            if pairs:
                merged_segments = merge_overlapping_segments(pairs)
                if len(merged_segments) == 1:
                    start_sec, end_sec = merged_segments[0]
                    merged_segments = None
                else:
                    start_sec, end_sec = None, None
        worker_was_running = self._generic_dl_running
        browser_sel = self._get_selected_browser()
        snap_live_from_start = bool(self.live_from_start_var.get()) if hasattr(self, "live_from_start_var") else False
        need_bg_live_probe = (
            start_sec is None
            and end_sec is None
            and not merged_segments
            and not is_non_live_social_post_url(url)
            and (worker_was_running or bool(self._active_live_records_snapshot()))
        )
        task = GenericDownloadTask(
            task_id=uuid.uuid4().hex, url=url, target_url=url, quality=quality, out_dir=out_dir,
            display_name=((title + "｜" + segment_note) if title and segment_note else (segment_note or title or url)), start_sec=start_sec, end_sec=end_sec,
            segments=merged_segments,
            status="探測中" if need_bg_live_probe else "排隊中",
            note="探測直播狀態中..." if need_bg_live_probe else "",
            browser=browser_sel, background_direct=True,
            referer=str(payload.get("referer") or payload.get("page_url") or "").strip(),
            user_agent=str(payload.get("user_agent") or "").strip(),
        )
        with self._generic_queue_lock:
            self._generic_tasks.append(task)
            pending_cnt = sum(1 for t in self._generic_tasks if t.status in ("探測中", "排隊中", "下載中", "下載中..."))
        if worker_was_running:
            self._generic_bridge_restart_requested = True
        self._save_config()
        self.log_generic(tr_log(f"[瀏覽器插件] 已加入背景下載佇列（佇列共 {pending_cnt} 筆）：{title or url}"))
        # 若未指定時間區間且目前 VOD 佇列忙碌或已有直播側錄中，先鎖定為「探測中」防止 VOD Worker 搶先取出，
        # 待前置探測確認為直播時轉交平行側錄池，確認非直播才轉回「排隊中」並喚醒 VOD 佇列
        if need_bg_live_probe:
            def _bg_probe_live() -> None:
                is_live_now, live_meta = False, {}
                try:
                    is_live_now, live_meta = probe_is_live_stream(url, cookies_from_browser=browser_sel or None)
                except Exception as probe_exc:
                    self.log_generic(tr_log(f"[平行直播側錄] 前置直播探測略過（{probe_exc}），轉回背景影片佇列。"))

                if is_live_now:
                    ok_live, msg_live = self._start_parallel_live_recording(
                        url,
                        quality=quality,
                        browser=browser_sel or None,
                        title=live_meta.get("title") or title or url,
                        uploader=live_meta.get("uploader") or "",
                        live_session_id=live_meta.get("live_session_id") or "",
                        live_from_start=snap_live_from_start,
                    )
                    requeue_vod = False
                    has_live_slot = len(self._active_live_records_snapshot()) < self.MAX_CONCURRENT_LIVE_RECORDS
                    with self._generic_queue_lock:
                        if task in self._generic_tasks and task.status == "探測中":
                            if ok_live or ("已在平行側錄中" in msg_live):
                                self._generic_tasks.remove(task)
                            else:
                                task.status = "排隊中"
                                task.note = msg_live[:45]
                                task.waiting_live_slot = True
                                requeue_vod = has_live_slot
                    if not ok_live:
                        self.log_generic(tr_log(f"[平行直播側錄] {msg_live}"))
                    try:
                        self.after(0, self._refresh_generic_queue_tree)
                        if requeue_vod:
                            self.after(0, self._start_generic_queue_worker)
                    except (tk.TclError, RuntimeError):
                        pass
                    return

                # 確認非直播（或探測失敗）：從「探測中」安全轉回「排隊中」交由 VOD Worker 接手
                promoted = False
                with self._generic_queue_lock:
                    if task in self._generic_tasks and task.status == "探測中":
                        task.status = "排隊中"
                        task.note = ""
                        promoted = True
                if promoted:
                    try:
                        self.after(0, self._refresh_generic_queue_tree)
                        self.after(0, self._start_generic_queue_worker)
                    except (tk.TclError, RuntimeError):
                        pass

            threading.Thread(target=_bg_probe_live, name="VTPulseLiveProbe", daemon=True).start()
        try:
            self.after(0, self._refresh_generic_queue_tree)
            if not need_bg_live_probe:
                self.after(0, self._start_generic_queue_worker)
        except (tk.TclError, RuntimeError):
            pass
        return f"已加入背景影片下載佇列（目前排隊第 {pending_cnt} 筆）。" if worker_was_running else "已開始背景影片下載。"

    def _bridge_llm_preflight_error(self) -> str:
        provider = self.llm_provider_var.get().strip() or LLM_PROVIDER_GEMINI
        base_url = self.llm_base_url_var.get().strip() or DEFAULT_OPENAI_BASE_URL
        if self._is_cloud_llm_blocked(provider, base_url):
            return "目前已啟用「🔒 僅本機模式」，此直播分析設定會呼叫雲端 AI；請改用本機模型或調整分析設定。"
        if provider == LLM_PROVIDER_GEMINI:
            return "" if get_gemini_api_key() else "尚未設定 Gemini API Key；請先於主程式的 AI 設定中完成設定。"
        from llm_client import is_strict_loopback_url
        is_local = is_strict_loopback_url(base_url)
        if not is_local and not get_openai_api_key():
            return "尚未設定 OpenAI 相容端點 API Key；請先於主程式的 AI 設定中完成設定。"
        return ""

    def _enqueue_bridge_stream(self, payload: Mapping[str, Any], *, force_stream_mode: Optional[str] = None) -> str:
        url = str(payload.get("url") or "").strip()
        if not url:
            raise ValueError(tr_log("請提供有效的直播網址。"))
        mode = force_stream_mode or (self.bridge_stream_mode_var.get().strip() or "full_analyze")
        if mode not in BRIDGE_STREAM_MODE_LABELS:
            raise ValueError(tr_log("插件直播一條龍預設下載程度無效，請至設定頁重新選擇。"))
        analyze = mode in ("assets_analyze", "full_analyze")
        _split, songs_only = self._get_song_split_flags()
        if analyze and not songs_only:
            key_error = self._bridge_llm_preflight_error()
            if key_error:
                self.log(tr_log(f"[瀏覽器插件] [預檢失敗] {key_error}"))
                raise ValueError(key_error)
        downloads_dir = Path(__file__).resolve().parent / "downloads"
        existing_assets = find_existing_downloaded_vod(downloads_dir, url)
        if existing_assets is None:
            required_bytes = 250 * 1024 * 1024 if mode == "assets_analyze" else estimate_vod_download_bytes(video_only=False)
            space = check_disk_space(downloads_dir, required_bytes)
            if space and not space[0]:
                msg = "直播素材儲存空間不足（目前剩餘 {}，預估需要 {}）。".format(
                    format_bytes_human(space[1]), format_bytes_human(space[2])
                )
                self.log(tr_log(f"[瀏覽器插件] [預檢失敗] {msg}"))
                raise ValueError(msg)
        with self._bridge_stream_lock:
            queued_urls = {str(item.get("url") or "").casefold() for item in self._bridge_stream_queue}
            if url.casefold() in queued_urls or self._bridge_stream_current_url.casefold() == url.casefold():
                return "相同直播網址已在背景處理佇列中。"
            self._bridge_stream_queue.append({
                "url": url,
                "title": str(payload.get("title") or "").strip(),
                "mode": mode,
                "browser": self._get_selected_browser(),
                "params": self._snapshot_pipeline_params(),
            })
            should_start = not self._bridge_stream_running
            queue_pos = len(self._bridge_stream_queue) + (1 if self._bridge_stream_running else 0)
            if should_start:
                self._bridge_stream_running = True
        self.log(tr_log(f"[瀏覽器插件] 已加入直播一條龍背景佇列（第 {queue_pos} 順位）：{url}（{BRIDGE_STREAM_MODE_LABELS[mode]}）"))
        self._save_config()
        if should_start:
            self._run_in_thread(self._run_bridge_stream_queue)
        if mode == "assets_analyze":
            return (
                "已立即開始免下載原片＋Step 1 AI 精華分析（不下載完整影片原片、不自動切片）。"
                if should_start
                else f"因前方有任務正在進行，已將免下載原片＋Step 1 分析排入佇列第 {queue_pos} 位。"
            )
        return "已立即開始直播一條龍背景處理。" if should_start else f"因前方有任務正在進行，已排入佇列第 {queue_pos} 位。"

    def _run_bridge_stream_queue(self) -> None:
        try:
            while True:
                with self._bridge_stream_lock:
                    if self._shutdown_started:
                        self._bridge_stream_queue.clear()
                    if not self._bridge_stream_queue:
                        self._bridge_stream_running = False
                        return
                    task = self._bridge_stream_queue.pop(0)
                url = str(task["url"])
                task_title = str(task.get("title") or "").strip()
                with self._bridge_stream_lock:
                    self._bridge_stream_current_url = url
                    self._bridge_stream_current_title = task_title
                mode = str(task["mode"])
                self._step1_cancel_event.clear()
                self._set_step1_running(True)
                self.log(tr_log(f"[瀏覽器插件] 開始背景直播流程：{url}（{BRIDGE_STREAM_MODE_LABELS.get(mode, mode)}）"))
                try:
                    cloud_cut = mode == "assets_analyze"
                    task_snap = task.get("params") or {}
                    ok = self._do_download(
                        url_override=url,
                        allow_video_only_prompt=False,
                        skip_filename_confirm=True,
                        background=True,
                        browser_override=task.get("browser"),
                        cloud_cut_mode_override=cloud_cut,
                        live_from_start_override=task_snap.get("live_from_start"),
                        prefer_streamlink_twitch_override=task_snap.get("prefer_streamlink_twitch"),
                        youtube_sponsorblock_override=task_snap.get("youtube_sponsorblock"),
                        title_override=task_title,
                    )
                    if not ok:
                        if getattr(self, "_last_download_cancelled", False):
                            self.log(tr_log(f"⏹ 已手動停止背景直播任務：{url}"))
                        else:
                            self.log(tr_log(f"[瀏覽器插件] [失敗] 直播素材下載未完成：{url}"))
                        continue
                    if mode == "full_assets":
                        self.log(tr_log(f"[瀏覽器插件] 背景素材下載完成：{url}"))
                        continue
                    task_params = self._refresh_pipeline_params_from_last_download(task.get("params") or {})
                    vid_p = str(task_params.get("video_path") or "").strip()
                    self._active_analysis_url = url
                    self._active_analysis_title = (Path(vid_p).stem if vid_p else "") or task_title or url
                    if not self._prepare_duplicate_clip_policy(background=True, params_override=task_params):
                        self.log(tr_log(f"[瀏覽器插件] [失敗] 無法準備既有精華資料夾：{url}"))
                        continue
                    if not self._do_rust_scan(params_override=task_params):
                        self.log(tr_log(f"[瀏覽器插件] [失敗] Step 1 未找到可分析的熱點：{url}"))
                        continue
                    if not self._do_gemini_analysis(params_override=task_params):
                        self.log(tr_log(f"[瀏覽器插件] [失敗] AI 分析未產生可切片片段：{url}"))
                        continue
                    if self._do_ffmpeg_cut(params_override=task_params, background=True):
                        self.log(tr_log(f"[瀏覽器插件] 直播一條龍背景處理完成：{url}，輸出 {self._last_cut_count} 支精華。"))
                    else:
                        self.log(tr_log(f"[瀏覽器插件] [失敗] Step 2 未輸出精華：{url}"))
                except Exception as exc:
                    self.log(tr_log(f"[瀏覽器插件] [失敗] 背景直播流程發生錯誤：{url}｜{exc}"))
                finally:
                    self._active_analysis_url = ""
                    self._active_analysis_title = ""
                    self._set_step1_running(False)
                    with self._bridge_stream_lock:
                        if self._bridge_stream_current_url == url:
                            self._bridge_stream_current_url = ""
                            self._bridge_stream_current_title = ""
        finally:
            try:
                self.after(0, self._refresh_bridge_snapshot)
            except (tk.TclError, RuntimeError):
                pass

    def _enqueue_bridge_thumbnail_download(self, payload: Mapping[str, Any]) -> str:
        url = str(payload.get("url") or "").strip()
        if not url:
            raise ValueError(t("bridge.thumbnail_not_found"))
        cand_thumb = str(payload.get("thumbnail_url") or "").strip()
        referer = str(payload.get("referer") or payload.get("page_url") or "").strip()
        user_agent = str(payload.get("user_agent") or "").strip()
        raw_title = str(payload.get("title") or "").strip()
        browser = self._get_selected_browser()
        resolved_thumb, resolved_title = resolve_video_thumbnail_url(
            url,
            candidate_thumbnail_url=cand_thumb,
            referer=referer,
            user_agent=user_agent,
            cookies_from_browser=browser or None,
        )
        if not resolved_thumb:
            raise ValueError(t("bridge.thumbnail_not_found"))
        final_title = sanitize_download_title(resolved_title or raw_title)[:60] if (resolved_title or raw_title) else ""
        media_payload: dict[str, Any] = {
            "url": resolved_thumb,
            "action": "download_media",
            "mode": "direct",
            "custom_filename": final_title,
        }
        if referer:
            media_payload["referer"] = referer
        if user_agent:
            media_payload["user_agent"] = user_agent
        return self._enqueue_bridge_media_download(media_payload)

    def _enqueue_bridge_media_download(self, payload: Mapping[str, Any]) -> str:
        url = str(payload.get("url") or "").strip()
        if not url:
            raise ValueError(tr_log("請提供有效的圖片／GIF 網址。"))
        custom_filename = str(payload.get("custom_filename") or "").strip()
        referer = str(payload.get("referer") or payload.get("page_url") or "").strip()
        user_agent = str(payload.get("user_agent") or "").strip()
        if extract_twitch_channel_name(url):
            tw_avatar, tw_ch = resolve_twitch_channel_avatar_url(url, user_agent=user_agent)
            if not tw_avatar:
                raise ValueError(t("bridge.twitch_avatar_not_found"))
            url = tw_avatar
            if not custom_filename and tw_ch:
                custom_filename = f"twitch_{tw_ch}_avatar"
        else:
            url = resolve_twitch_avatar_high_res_url(url, referer=referer, user_agent=user_agent)
        out_dir = Path(self.media_out_dir_var.get().strip() or (Path(__file__).resolve().parent / "image_downloads"))
        webp_action = normalize_webp_action(self.media_webp_auto_var.get())
        stem = sanitize_download_title(custom_filename) if custom_filename else (sanitize_download_title(Path(urllib.parse.urlsplit(url).path).stem) or "image")
        existing = find_existing_media_file(out_dir, stem, url, webp_action, self._url_map_by_path)
        if existing is not None:
            self.log_media(tr_log(f"[瀏覽器插件] 偵測到重複媒體，已略過：{existing}"))
            return f"檔案已存在，已略過重複下載：{existing.name}"
        key = url.casefold()
        out_dir.mkdir(parents=True, exist_ok=True)
        space = check_disk_space(out_dir, 15 * 1024 * 1024)
        if space and not space[0]:
            raise ValueError("圖片／GIF 儲存位置空間不足（目前剩餘 {}，預估需要 {}）。".format(
                format_bytes_human(space[1]), format_bytes_human(space[2])
            ))
        token = DownloadCancelToken()
        with self._bridge_media_lock:
            if key in self._bridge_media_pending:
                return "相同圖片／GIF 網址已在背景佇列中。"
            self._bridge_media_pending.add(key)
            self._bridge_media_tokens[key] = token
            self._bridge_media_active += 1
            media_pos = self._bridge_media_active
        browser = self._get_selected_browser()
        self._save_config()

        def _work() -> None:
            try:
                self.log_media(tr_log(f"[瀏覽器插件] 背景下載圖片／GIF：{url}"))
                with self._bridge_media_worker_lock:
                    files = download_image_or_gif(
                        url=url,
                        output_dir=out_dir,
                        webp_action=webp_action,
                        custom_filename=custom_filename,
                        cookies_from_browser=browser or None,
                        cancel_token=token,
                        log=self.log_media,
                        referer=referer,
                        user_agent=user_agent,
                    )
                if not files:
                    raise RuntimeError(tr_log("來源頁面沒有可下載的圖片或 GIF。"))
                for file_path in files:
                    self._append_media_history("完成", url, file_path)
                self.log_media(tr_log(f"[瀏覽器插件] 圖片／GIF 背景下載完成，共 {len(files)} 個檔案。"))
            except Exception as exc:
                self._append_media_history("失敗", url, Path())
                self.log_media(tr_log(f"[瀏覽器插件] [失敗] 圖片／GIF 下載失敗：{url}｜{exc}"))
            finally:
                with self._bridge_media_lock:
                    self._bridge_media_pending.discard(key)
                    self._bridge_media_tokens.pop(key, None)
                    self._bridge_media_active = max(0, self._bridge_media_active - 1)

        self._run_in_thread(_work)
        return "已開始背景下載圖片／GIF。" if media_pos <= 1 else f"已加入圖片／GIF 背景佇列（目前排隊第 {media_pos} 筆）。"

    def _queue_bridge_marker(self, payload: dict[str, Any]) -> None:
        try:
            data = dict(payload)
            data.setdefault("created_at", time.time())
            self.after(0, lambda data=data: self._handle_bridge_marker(data))
        except (tk.TclError, RuntimeError):
            pass

    def _bridge_marker_key(self, url: str) -> str:
        video_id = extract_video_id(url)
        if video_id:
            host = (urllib.parse.urlsplit(url).hostname or "").lower()
            if host.endswith("youtube.com") or host == "youtu.be":
                platform = "youtube"
            elif host.endswith("bilibili.com") or host == "b23.tv":
                platform = "bilibili"
            elif host.endswith("twitch.tv"):
                platform = "twitch"
            else:
                platform = host or "video"
            return f"{platform}:{video_id}"
        return "url:" + url.strip().rstrip("/").casefold()

    def _bridge_urls_match(self, first: str, second: str) -> bool:
        first_id = extract_video_id(first)
        second_id = extract_video_id(second)
        if first_id and second_id:
            return self._bridge_marker_key(first) == self._bridge_marker_key(second)
        return bool(first.strip() and second.strip() and first.strip().rstrip("/").casefold() == second.strip().rstrip("/").casefold())

    def _handle_bridge_marker(self, payload: dict[str, Any]) -> None:
        url = str(payload.get("url") or "").strip()
        current_url = self._current_vod_url.strip()
        start_raw = payload.get("start_sec")
        end_raw = payload.get("end_sec")
        has_interval = start_raw is not None and end_raw is not None
        start_sec = float(start_raw) if has_interval else None
        end_sec = float(end_raw) if has_interval else None
        if has_interval and (start_sec < 0 or end_sec <= start_sec):
            has_interval = False
        marker = {
            "url": url,
            "title": str(payload.get("title") or "").strip()[:300],
            "timestamp_sec": max(0.0, float(payload.get("timestamp_sec", payload.get("time_sec", start_sec or 0.0)))),
            "created_at": float(payload.get("created_at", time.time())),
            "note": str(payload.get("note") or "").strip()[:500],
            "pre_sec": max(0.0, min(3600.0, float(payload.get("pre_sec", 30.0)))),
            "post_sec": max(0.0, min(3600.0, float(payload.get("post_sec", 45.0)))),
        }
        if has_interval:
            marker.update({
                "start_sec": start_sec,
                "end_sec": end_sec,
                "in_created_at": payload.get("in_created_at"),
                "out_created_at": payload.get("out_created_at"),
            })
        if self._bridge_urls_match(url, current_url):
            context = getattr(self, "_bridge_live_record_context", None)
            current_video = self.video_var.get().strip() if hasattr(self, "video_var") else ""
            current_video_key = os.path.normcase(str(Path(current_video).resolve())).casefold() if current_video else ""
            if context and len(context) > 2 and context[2] != current_video_key:
                context = None
            if context and has_interval and not marker_belongs_to_live_segment(marker, context[0], context[1]):
                pass
            else:
                self._append_bridge_marker(marker, context[0], context[1]) if context else self._append_bridge_marker(marker)
                return
        key = self._bridge_marker_key(url)
        self.bridge_pending_markers.setdefault(key, []).append(marker)
        self._save_config()
        self.log(tr_log(f"[瀏覽器插件] 已暫存「{marker['title'] or url}」的時間標記；載入該直播時可匯入。"))

    def _append_bridge_marker(self, marker: Mapping[str, Any], recorded_at: Optional[float] = None, video_dur: Optional[float] = None) -> None:
        is_interval = marker.get("start_sec") is not None and marker.get("end_sec") is not None
        timestamp = float(marker.get("timestamp_sec", 0.0))
        corrected = False
        if is_interval:
            start_sec = float(marker.get("start_sec", 0.0))
            end_sec = float(marker.get("end_sec", 0.0))
            if recorded_at is not None and video_dur is not None:
                aligned = align_live_marker_interval(marker, recorded_at, video_dur)
                if aligned is None:
                    return
                start_sec, end_sec, corrected = aligned
        else:
            created_at = float(marker.get("created_at", 0.0) or 0.0)
            if recorded_at is not None and video_dur is not None:
                timestamp, corrected = correct_live_segment_marker_time(timestamp, created_at, recorded_at, video_dur)
            pre_sec = max(0.0, min(3600.0, float(marker.get("pre_sec", 30.0))))
            post_sec = max(0.0, min(3600.0, float(marker.get("post_sec", 45.0))))
            start_sec = max(0.0, timestamp - pre_sec)
            end_sec = max(timestamp + post_sec, start_sec + 1.0)
        if corrected:
            self.log(tr_log("[瀏覽器插件] 已依側錄開錄時間自動校正分段標記秒數。"))
        note = str(marker.get("note") or "").strip()
        marker_sec = start_sec if is_interval else timestamp
        clip_title = note or f"[手動標記 {format_seconds(int(marker_sec))}]"
        page_title = str(marker.get("title") or "").strip()
        clip = HighlightClip(
            is_highlight=True,
            start_time=start_sec,
            end_time=end_sec,
            title=clip_title,
            reason=(f"瀏覽器看台即時標記｜{page_title}" if page_title else "瀏覽器看台即時標記"),
            peak_sec=int(marker_sec),
            setup=note,
            punchline="",
            selected=True,
            manual_trimmed=True,
            ai_orig_start=start_sec,
            ai_orig_end=end_sec,
        )
        self._clip_undo_stack.append(copy.deepcopy(self.clips))
        if len(self._clip_undo_stack) > 30:
            self._clip_undo_stack = self._clip_undo_stack[-30:]
        self._clip_redo_stack.clear()
        self.clips.append(clip)
        self._selected_clip_idx = len(self.clips) - 1
        self._refresh_clip_tree()
        if self.clip_tree.exists(str(self._selected_clip_idx)):
            self.clip_tree.selection_set(str(self._selected_clip_idx))
            self.clip_tree.see(str(self._selected_clip_idx))
        self.log(tr_log(f"[瀏覽器插件] 已加入手動標記「{clip_title}」：{format_seconds(int(start_sec))}～{format_seconds(int(end_sec))}。"))

    def _maybe_offer_bridge_markers(self, url: str) -> None:
        key = self._bridge_marker_key(url)
        markers = self.bridge_pending_markers.get(key, [])
        context = getattr(self, "_bridge_live_record_context", None)
        current_video = self.video_var.get().strip() if hasattr(self, "video_var") else ""
        current_video_key = os.path.normcase(str(Path(current_video).resolve())).casefold() if current_video else ""
        if context and len(context) > 2 and context[2] != current_video_key:
            context = None
        eligible = partition_bridge_markers_for_segment(markers, context[0], context[1])[0] if context else list(markers)
        if not eligible or key in self._bridge_prompted_marker_keys:
            return
        self._bridge_prompted_marker_keys.add(key)
        title = str(eligible[0].get("title") or self.vod_title_var.get().strip() or url)

        def _import() -> None:
            current = self.bridge_pending_markers.get(key, [])
            import_context = getattr(self, "_bridge_live_record_context", None)
            active_video = self.video_var.get().strip() if hasattr(self, "video_var") else ""
            active_video_key = os.path.normcase(str(Path(active_video).resolve())).casefold() if active_video else ""
            if import_context and len(import_context) > 2 and import_context[2] != active_video_key:
                import_context = None
            if import_context:
                imported, remaining = partition_bridge_markers_for_segment(current, import_context[0], import_context[1])
            elif context:
                imported, remaining = [], list(current)
            else:
                imported, remaining = list(current), []
            if remaining:
                self.bridge_pending_markers[key] = remaining
            else:
                self.bridge_pending_markers.pop(key, None)
            self._bridge_prompted_marker_keys.discard(key)
            self._save_config()
            for item in imported:
                if import_context:
                    self._append_bridge_marker(item, import_context[0], import_context[1])
                else:
                    self._append_bridge_marker(item)
            self.log(tr_log(f"[瀏覽器插件] 已匯入 {len(imported)} 個「{title}」的暫存標記。"))

        def _later() -> None:
            self._bridge_prompted_marker_keys.discard(key)

        self._show_bridge_confirmation(
            "匯入瀏覽器時間標記",
            f"找到 {len(eligible)} 個屬於「{title}」的看台時間標記，要加入目前精華候選清單嗎？",
            _import,
            yes_text="匯入標記",
            no_text="稍後",
            on_no=_later,
        )

    def _on_close(self) -> None:
        if self._shutdown_started:
            return
        if hasattr(self, "_cancel_scheduled_save_config"):
            self._cancel_scheduled_save_config(flush=True)
        try:
            self._save_clips_draft()
        except Exception as exc:
            self.log(tr_log(f"[警告] 關閉前保存候選精華草稿失敗：{exc}"))
        if bool(self.background_run_var.get()):
            self._save_config()
            self.withdraw()
            if self._tray_icon is None:
                self._tray_icon = WindowsTrayIcon(
                    on_show=lambda: self._queue_bridge_focus(),
                    on_exit=lambda: self._queue_exit_confirmation(),
                )
            if not self._tray_icon.start():
                detail = self._tray_icon._error.strip()
                self.log(tr_log("[背景運行] 系統匣圖示無法建立；程式仍會持續在背景執行，可重新啟動主程式喚醒。" + (" 詳細資訊：" + detail if detail else "")))
            return
        if self._has_active_background_tasks():
            self._show_exit_confirmation()
            return
        self._shutdown_and_exit()

    def _has_active_background_tasks(self) -> bool:
        if (
            getattr(self, "_batch_running", False)
            or getattr(self, "_generic_dl_running", False)
            or getattr(self, "_generic_running", False)
            or getattr(self, "_media_dl_running", False)
            or getattr(self, "_media_running", False)
            or getattr(self, "_step1_running", False)
            or getattr(self, "_srt_running", False)
            or getattr(self, "_cuda_install_in_progress", False)
        ):
            return True
        if (
            getattr(self, "_vod_cancel_token", None) is not None
            or getattr(self, "_generic_cancel_token", None) is not None
            or getattr(self, "_media_cancel_token", None) is not None
        ):
            return True
        generic_lock = getattr(self, "_generic_queue_lock", None)
        if generic_lock is not None:
            with generic_lock:
                if any(task.status in ("探測中", "排隊中", "下載中", "下載中...") for task in getattr(self, "_generic_tasks", [])):
                    return True
        if getattr(self, "_bridge_stream_running", False) or getattr(self, "_bridge_media_active", 0) > 0:
            return True
        try:
            if hasattr(self, "_active_live_records_snapshot") and self._active_live_records_snapshot():
                return True
        except Exception:
            pass
        sched = getattr(self, "live_scheduler", None)
        if sched is not None:
            try:
                if sched.has_waiting_items():
                    return True
            except Exception:
                pass
        if bool(getattr(self, "_sheet_window_running", False)):
            return True
        sheet_win = getattr(self, "_sheet_window", None)
        if sheet_win is not None and bool(getattr(sheet_win, "_running", False)):
            return True
        sep_tab = getattr(self, "vocal_sep_tab", None)
        if sep_tab is not None:
            try:
                if bool(getattr(sep_tab, "_running", False)) or bool(getattr(sep_tab, "_installing", False)):
                    return True
            except (AttributeError, tk.TclError):
                pass
        return False

    def _queue_exit_confirmation(self) -> None:
        try:
            self.after(0, self._show_exit_confirmation)
        except (tk.TclError, RuntimeError):
            pass

    def _show_exit_confirmation(self) -> None:
        if self._shutdown_started:
            return
        win = tk.Toplevel(self)
        win.title(tr_text("確認完全結束"))
        # 若主視窗目前縮小在系統匣（withdrawn），不可設 transient(self)，否則 Windows 會一併隱藏確認視窗導致卡死
        parent_hidden = False
        try:
            parent_hidden = self.state() == "withdrawn"
        except tk.TclError:
            parent_hidden = True
        if not parent_hidden:
            win.transient(self)
        else:
            win.attributes("-topmost", True)
        win.grab_set()
        buttons = ttk.Frame(win)
        buttons.pack(side="bottom", fill="x", padx=16, pady=(6, 14))
        has_waiting_sched = bool(getattr(self, "live_scheduler", None) and self.live_scheduler.has_waiting_items())
        live_count = len(self._active_live_records_snapshot())
        exit_msg = (
            t("recording.exit_confirm", count=live_count)
            if live_count
            else t("planner.exit_confirm_with_schedule")
            if has_waiting_sched
            else "目前仍有下載或分析工作正在執行。完全結束會停止這些工作並中斷插件連線，確定要結束嗎？"
        )
        ttk.Label(
            win,
            text=exit_msg,
            wraplength=500, justify="left",
        ).pack(side="top", anchor="w", padx=16, pady=(16, 10))
        ttk.Button(buttons, text="取消", command=win.destroy).pack(side="right", padx=(6, 0))
        if has_waiting_sched and not parent_hidden:
            def _minimize_to_tray_and_wait() -> None:
                win.destroy()
                self.background_run_var.set(True)
                self._on_close()
            ttk.Button(buttons, text=t("planner.btn_minimize_tray"), command=_minimize_to_tray_and_wait).pack(side="right", padx=(6, 0))
        ttk.Button(buttons, text="完全結束程式", command=lambda: (win.destroy(), self._shutdown_and_exit())).pack(side="right")
        win.protocol("WM_DELETE_WINDOW", win.destroy)
        self._fit_dialog_to_content(win, min_w=430, max_w=620, min_h=140, max_h=260)

    def _shutdown_and_exit(self) -> None:
        if self._shutdown_started:
            return
        if hasattr(self, "_cancel_scheduled_save_config"):
            self._cancel_scheduled_save_config(flush=True)
        self._shutdown_started = True
        try:
            self._save_clips_draft()
        except Exception as exc:
            self.log(tr_log(f"[警告] 結束前保存候選精華草稿失敗：{exc}"))
        # 僅在使用者明確選擇完全結束時停止執行中的工作。
        self._batch_stop_event.set()
        self._srt_stop_evt.set()
        self._step1_cancel_event.set()
        with self._bridge_stream_lock:
            self._bridge_stream_queue.clear()
        if self._sheet_window and self._sheet_window.winfo_exists():
            try:
                self._sheet_window._stop_batch()
            except Exception:
                pass
        self._sheet_window_running = False
        for tok in (self._vod_cancel_token, self._generic_cancel_token, self._media_cancel_token):
            if tok is not None:
                try:
                    tok.cancel()
                except Exception:
                    pass
        with self._bridge_media_lock:
            media_tokens = list(self._bridge_media_tokens.values())
        for tok in media_tokens:
            try:
                tok.cancel()
            except Exception:
                pass
        try:
            live_items = self._active_live_records_snapshot() if hasattr(self, "_active_live_records_snapshot") else []
        except Exception:
            live_items = []
        for item in live_items:
            tok = item.get("token") if isinstance(item, dict) else None
            if tok is not None:
                try:
                    tok.cancel()
                except Exception:
                    pass
        sep_tab = getattr(self, "vocal_sep_tab", None)
        if sep_tab is not None:
            try:
                if getattr(sep_tab, "_running", False) or getattr(sep_tab, "_installing", False):
                    if hasattr(sep_tab, "_stop_run"):
                        sep_tab._stop_run()
                    elif hasattr(sep_tab, "_cancel_event"):
                        sep_tab._cancel_event.set()
                elif hasattr(sep_tab, "_cancel_event"):
                    sep_tab._cancel_event.set()
            except Exception:
                pass
        if self._bridge_status_after_id:
            try:
                self.after_cancel(self._bridge_status_after_id)
            except Exception:
                pass
        self._stop_local_bridge(silent=True)
        sched = getattr(self, "live_scheduler", None)
        if sched is not None:
            try:
                sched.stop()
            except Exception:
                pass
        rp = getattr(self, "relay_pipeline", None)
        if rp is not None:
            try:
                self._relay_stop_evt.set()
                rp.stop()
            except Exception:
                pass
        if self._tray_icon is not None:
            self._tray_icon.stop()
            self._tray_icon = None
        self._save_config()
        self._save_transcript_cache()
        self.destroy()

    def _quit_for_auto_update(self) -> None:
        """一鍵自動更新交棒專用優雅退出（強制結束系統匣、停止本機橋接與背景任務並退出 Tk 主迴圈）。"""
        if getattr(self, "_shutdown_started", False):
            return
        try:
            self.log(t("update_dlg.status_restarting"))
        except Exception:
            pass
        upd_win = getattr(self, "_update_dialog_window", None)
        if upd_win is not None:
            try:
                if upd_win.winfo_exists():
                    upd_win.destroy()
            except Exception:
                pass
            self._update_dialog_window = None
        self._shutdown_and_exit()
        try:
            self.quit()
        except Exception:
            pass

    def _pick_video(self) -> None:
        p = filedialog.askopenfilename(
            filetypes=[
                ("影片檔案", "*.mp4 *.mkv *.mov *.flv *.ts *.webm *.m4v *.avi *.mpg *.mpeg *.m2ts"),
                ("所有檔案", "*.*"),
            ]
        )
        if not p:
            return
        video_path = Path(p)
        self.video_var.set(str(video_path))
        self._auto_fill_companion_assets(video_path)
        self._register_external_vod_file(video_path)
        self._load_existing_clips_for_current_vod()

    def _register_external_vod_file(self, video_path: Path) -> Optional[str]:
        """將主頁載入的外部原片建檔；downloads/ 內素材維持原有掃描方式。"""
        supported = {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".m4v", ".avi", ".mpg", ".mpeg", ".m2ts"}
        if not video_path.is_file() or video_path.suffix.lower() not in supported:
            return None
        try:
            resolved = video_path.resolve()
        except OSError:
            resolved = video_path.absolute()

        downloads_root = (Path(__file__).resolve().parent / "downloads").resolve()
        try:
            resolved.relative_to(downloads_root)
            return None
        except ValueError:
            pass

        def _normalize(path_text: str) -> str:
            try:
                path_obj = Path(path_text).resolve()
            except OSError:
                path_obj = Path(os.path.abspath(path_text))
            return os.path.normcase(str(path_obj)).casefold()

        normalized = _normalize(str(resolved))
        for existing_key, record in self.external_vod_records.items():
            if not isinstance(record, dict):
                continue
            existing_path = str(record.get("video_path") or "").strip()
            if existing_path and _normalize(existing_path) == normalized:
                record["explicit_ai_import"] = True
                self._current_vod_folder = str(existing_key)
                saved_title = str(record.get("custom_title") or "").strip()
                saved_uploader = str(record.get("custom_uploader") or "").strip()
                if saved_title:
                    self.vod_title_var.set(saved_title)
                if saved_uploader:
                    self._current_vod_uploader = saved_uploader
                return str(existing_key)

        safe_stem = re.sub(r"[^A-Za-z0-9_一-鿿-]+", "_", resolved.stem).strip("_.-")[:72] or "影片"
        digest = hashlib.sha256(normalized.encode("utf-8", errors="ignore")).hexdigest()[:10]
        key = f"ext_{digest}_{safe_stem}"
        suffix = 2
        while key in self.external_vod_records:
            key = f"ext_{digest}_{safe_stem}_{suffix}"
            suffix += 1
        title = self.vod_title_var.get().strip() or resolved.stem
        uploader = str(getattr(self, "_current_vod_uploader", "") or "").strip()
        self.external_vod_records[key] = {
            "video_path": str(resolved),
            "custom_title": title,
            "custom_uploader": uploader,
            "note": "",
            "added_at": time.time(),
            "explicit_ai_import": True,
        }
        self._current_vod_folder = key

        def _finish_registration() -> None:
            if self.auto_group_enabled_var.get():
                self._auto_assign_vod_group(key, title, uploader)
            self._save_config()
            if self._library_window and self._library_window.winfo_exists():
                self._library_window.refresh_library()
            self.log(tr_log(f"[本機直播庫] 已自動登記外部影片「{title}」；原始檔案仍保留在原路徑。"))

        try:
            self.after(0, _finish_registration)
        except RuntimeError:
            pass
        return key

    def _has_matching_stream_library_record(self, source_url: str, *, recorded_at: Optional[float] = None) -> bool:
        """檢查本機直播庫登記表是否已存在同 stream_key 的既有場次（例如先直播側錄、結束後再跑一條龍）。"""
        skey = compute_stream_key(source_url, recorded_at=recorded_at)
        if not skey:
            return False
        skey_low = skey.casefold()
        records = getattr(self, "external_vod_records", None)
        if not isinstance(records, dict):
            return False
        for rec in list(records.values()):
            if not isinstance(rec, dict):
                continue
            rec_sk = str(rec.get("stream_key") or "").strip()
            if not rec_sk and rec.get("source_url"):
                try:
                    rec_ts = float(rec.get("added_at") or recorded_at or time.time())
                except (TypeError, ValueError):
                    rec_ts = recorded_at or time.time()
                rec_sk = compute_stream_key(str(rec.get("source_url")), recorded_at=rec_ts)
            if rec_sk and rec_sk.casefold() == skey_low:
                return True
        return False

    def _assign_project_vod_group(self, entry_key: str, project: str, uploader: str) -> None:
        """將新歸庫場次放入企劃的主播子資料夾，保留既有歸屬。"""
        valid = {format_vod_group_key(g) for g in self.vod_groups if g.get("name")}
        current = self.vod_group_map.get(entry_key, "")
        if current and current in valid:
            return
        project = project.strip()
        if not project:
            return
        if project not in valid:
            self.vod_groups.append({"name": project, "color": "#4f46e5"})
        leaf = uploader.replace("/", " ").replace("\\", " ").strip()
        target = project
        if leaf:
            target = project + VOD_GROUP_SEP + leaf
            if target not in valid:
                self.vod_groups.append({"name": leaf, "parent": project, "color": "", "keywords": ""})
        self.vod_group_map[entry_key] = target
        self.log(tr_log(f"[自動分類] 已歸類至群組「{target}」。"))

    def _register_stream_file_to_library(
        self,
        file_path: Path,
        source_url: str,
        *,
        title: str = "",
        uploader: str = "",
        kind: str = "live_record",
        recorded_at: Optional[float] = None,
        start_sec: Optional[float] = None,
        end_sec: Optional[float] = None,
        live_session_id: str = "",
        record_start_utc: Optional[float] = None,
        record_start_iso: str = "",
        target_group: str = "",
        relay_order_index: int = 0,
    ) -> None:
        """安全透過主執行緒將即時側錄／背景下載／IN-OUT 區間檔案依 stream_key 歸併至本機直播庫。"""
        supported = {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".m4v", ".avi", ".mpg", ".mpeg", ".m2ts"}
        if not file_path or not file_path.is_file() or file_path.suffix.lower() not in supported:
            return
        rec_ts = float(recorded_at) if recorded_at is not None else time.time()
        eff_title = format_relay_leg_title(title, relay_order_index) if int(relay_order_index or 0) > 0 else title

        def _do_merge() -> None:
            if getattr(self, "_shutdown_started", False):
                return
            entry_key, is_new, total_segs = register_stream_recording_to_library(
                self.external_vod_records,
                file_path,
                source_url,
                title=eff_title,
                uploader=uploader,
                kind=kind,
                recorded_at=rec_ts,
                start_sec=start_sec,
                end_sec=end_sec,
                live_session_id=live_session_id,
                record_start_utc=record_start_utc,
                record_start_iso=record_start_iso,
            )
            if int(relay_order_index or 0) > 0:
                rec_obj = self.external_vod_records.get(entry_key)
                if isinstance(rec_obj, dict):
                    cur_ct = str(rec_obj.get("custom_title") or eff_title or "").strip()
                    rec_obj["custom_title"] = format_relay_leg_title(cur_ct, relay_order_index)
            tgt_grp = str(target_group or "").strip()
            if tgt_grp:
                rec = self.external_vod_records.get(entry_key) or {}
                self._assign_project_vod_group(
                    entry_key, tgt_grp, str(rec.get("custom_uploader") or uploader or "").strip()
                )
            elif is_new and self.auto_group_enabled_var.get():
                rec = self.external_vod_records.get(entry_key) or {}
                self._auto_assign_vod_group(
                    entry_key,
                    str(rec.get("custom_title") or eff_title),
                    str(rec.get("custom_uploader") or uploader),
                )
            if os.environ.get("VTPULSE_TEST_MODE", "").strip() != "1":
                self._save_config()
            if self._library_window and self._library_window.winfo_exists():
                self._library_window.refresh_library()
            rec_title = str((self.external_vod_records.get(entry_key) or {}).get("custom_title") or title or file_path.stem)
            if is_new:
                self.log(tr_log(f"[本機直播庫] 已自動建立同場直播紀錄「{rec_title}」（第 1 段）。"))
            else:
                self.log(tr_log(f"[本機直播庫] 已自動歸併至同場直播「{rec_title}」（累計共 {total_segs} 段）。"))
            rp = getattr(self, "relay_pipeline", None)
            if rp is not None:
                rp.notify_download_completed()

        try:
            self.after(0, _do_merge)
        except (tk.TclError, RuntimeError):
            pass

    def _load_existing_clips_for_current_vod(self) -> int:
        """若目前載入的直播在 clips/<資料夾>/ 已有既有切片，自動一併匯入主畫面清單與總覽條"""
        clip_dir = self._get_target_clip_dir()
        existing_mp4s, _, _ = scan_existing_clips(clip_dir)
        loaded = [clip for _, clip in load_clips_from_mp4_batch(existing_mp4s) if clip is not None]
        self.clips = loaded
        self._selected_clip_idx = 0 if loaded else None
        self._refresh_clip_tree()
        if loaded:
            self.clip_tree.selection_set("0")
            self._on_clip_select()
            self.log(tr_log(f"[既有精華] 已自動同步匯入 {len(loaded)} 支既有 Clip（來源：{clip_dir}）。"))
        return len(loaded)

    def _auto_fill_companion_assets(self, video_path: Path) -> None:
        """載入影片時，自動配對同資料夾相同名稱的 .live_chat.json、CC 字幕與標題"""
        parent = video_path.parent
        stem = video_path.stem

        # 1. 自動尋找同名彈幕檔（支援 YouTube .live_chat.json / Twitch .twitch_chat.jsonl / B站 .danmaku.xml）
        chat_path = Path()
        for suffix in (".live_chat.json", ".twitch_chat.jsonl", ".danmaku.xml", ".xml"):
            cand = parent / f"{stem}{suffix}"
            if cand.is_file():
                chat_path = cand
                break
        if not chat_path.is_file():
            candidates = (
                list(parent.glob("*.live_chat.json"))
                + list(parent.glob("*.twitch_chat.jsonl"))
                + list(parent.glob("*.danmaku.xml"))
                + list(parent.glob("*.xml"))
            )
            chat_path = candidates[0] if len(candidates) == 1 else Path()

        if chat_path.is_file():
            self.chat_var.set(str(chat_path))
            self.log(tr_log(f"[自動配對] 已自動載入對應彈幕檔：{chat_path.name}"))
        else:
            self.chat_var.set("")

        self._current_heatmap = load_youtube_heatmap(video_path)
        if self._current_heatmap:
            self.log(tr_log(f"[YouTube 熱力圖] 已載入 {len(self._current_heatmap)} 段「最多人重播」曲線，將於熱點預篩與總覽條套用。"))

        # 2. 自動尋找同名 CC 字幕（找不到則清空，避免殘留上一支的字幕）
        _lang_priority = ("zh-Hant", "zh-TW", "zh-Hans", "zh", "ja", "en")
        sub_candidates = [
            f for f in list(parent.glob("*.vtt")) + list(parent.glob("*.srt"))
            if f.name.startswith(f"{stem}.")
        ]
        sub_candidates.sort(
            key=lambda f: next((i for i, lang in enumerate(_lang_priority) if f".{lang}." in f.name), len(_lang_priority))
        )
        if sub_candidates:
            self.sub_var.set(str(sub_candidates[0]))
            self.log(tr_log(f"[自動配對] 已自動載入對應 CC 字幕：{sub_candidates[0].name}"))
        else:
            self.sub_var.set("")

        # 3. 自動載入直播標題、主播與日期（優先 .info.json，否則以影片檔名作為標題與歸檔資料夾名）
        vod_title = ""
        vod_uploader = ""
        vod_mmdd = ""
        source_url = ""
        info_path = parent / f"{stem}.info.json"
        if info_path.is_file():
            try:
                info_data = json.loads(info_path.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(info_data, dict):
                    vod_title = str(info_data.get("title", "")).strip()
                    vod_uploader = str(info_data.get("uploader") or info_data.get("channel") or "").strip()
                    vod_mmdd = extract_mmdd_from_info(info_data)
                    source_url = str(info_data.get("webpage_url") or info_data.get("original_url") or "").strip()
            except Exception:
                vod_title = ""
        self.vod_title_var.set(vod_title or stem)
        self._current_vod_uploader = vod_uploader
        self._current_vod_folder = sanitize_download_title(stem) or sanitize_download_title(vod_title)
        self._current_vod_mmdd = vod_mmdd
        self._current_vod_url = source_url
        self._update_asset_status_label()
        self._ensure_video_duration_async(video_path)
        self._load_overview_preview_curve_async(
            video_path=video_path,
            chat_path=chat_path if chat_path.is_file() else None,
            info_path=info_path if info_path.is_file() else None,
        )
        self._maybe_auto_apply_preset_for_title(vod_title or stem)
        try:
            video_path.resolve().relative_to((Path(__file__).resolve().parent / "downloads").resolve())
            is_download_asset = True
        except (OSError, ValueError):
            is_download_asset = False
        if is_download_asset:
            self._auto_assign_vod_group(parent.name, vod_title or stem, vod_uploader)
        try:
            self._warn_if_short_segment_has_longer_vod(video_path)
        except Exception:
            pass
        if source_url:
            self.after_idle(lambda url=source_url: self._maybe_offer_bridge_markers(url))

    def _warn_if_short_segment_has_longer_vod(
        self,
        video_path: Path,
        *,
        current_dur: Optional[float] = None,
        clip_start_sec: Optional[float] = None,
    ) -> Optional[str]:
        """若目前載入的為較短側錄分段且同直播庫索引／同資料夾另有較長完整檔，於執行日誌印出溫和提示。"""
        found = find_longer_vod_sibling(
            video_path,
            current_dur=current_dur,
            external_vod_records=getattr(self, "external_vod_records", None),
        )
        if found is None:
            return None
        longer_path, cur_d, longer_d, is_live_seg = found
        clip_out_of_range = clip_start_sec is not None and float(clip_start_sec) >= cur_d
        if not clip_out_of_range and not (is_live_seg or cur_d <= 1800.0):
            return None
        dedup_key = (str(video_path), str(longer_path))
        if not clip_out_of_range and getattr(self, "_last_short_segment_hint_key", None) == dedup_key:
            return None
        self._last_short_segment_hint_key = dedup_key
        msg = t(
            "trim.short_segment_longer_vod_log",
            current_name=video_path.name,
            current_dur=format_hms_clock(cur_d),
            longer_name=longer_path.name,
            longer_dur=format_hms_clock(longer_d),
        )
        if hasattr(self, "log"):
            self.log(msg)
        return msg

    def _schedule_browser_extension_update_check(self) -> None:
        """啟動完成後於背景執行純本機瀏覽器插件指紋檢查（測試環境自動略過以免汙染本機快取）。"""
        if getattr(self, "_shutdown_started", False):
            return
        if os.environ.get("VTPULSE_TEST_MODE", "").strip() == "1":
            return
        app_name = Path(sys.argv[0] or "").name.lower()
        if "test_gui_smoke" in app_name or "unittest" in sys.modules or "pytest" in sys.modules:
            return
        ext_dir = Path(__file__).resolve().parent / "browser_extension"
        cache_path = EXTENSION_FINGERPRINT_CACHE_PATH

        def _worker() -> None:
            self._run_browser_extension_update_check(ext_dir=ext_dir, cache_path=cache_path)

        threading.Thread(target=_worker, name="vtp-ext-fp-check", daemon=True).start()

    def _run_browser_extension_update_check(
        self,
        *,
        ext_dir: Optional[Path] = None,
        cache_path: Optional[Path] = None,
    ) -> bool:
        """純本機比對 browser_extension/ 指紋；僅於既有基準變動時透過 after(0, ...) 顯示非阻斷提醒。"""
        target_ext_dir = Path(ext_dir) if ext_dir is not None else (Path(__file__).resolve().parent / "browser_extension")
        target_cache_path = Path(cache_path) if cache_path is not None else EXTENSION_FINGERPRINT_CACHE_PATH
        changed, _prev_fp, current_fp = check_browser_extension_fingerprint_change(
            target_ext_dir,
            target_cache_path,
            auto_save_baseline=True,
        )
        if not changed or not current_fp:
            return False

        def _notify_on_ui() -> None:
            if getattr(self, "_shutdown_started", False):
                return
            try:
                if hasattr(self, "winfo_exists") and not self.winfo_exists():
                    return
            except (tk.TclError, RuntimeError):
                return
            msg = t("bridge.ext_updated_banner")
            save_browser_extension_fingerprint(target_cache_path, current_fp)
            if hasattr(self, "log"):
                self.log(t("bridge.ext_updated_log"))
            if hasattr(self, "status_var") and self.status_var is not None:
                try:
                    self.status_var.set(t("bridge.ext_updated_status"))
                except (tk.TclError, RuntimeError):
                    pass
            self._show_browser_extension_update_banner(
                message=msg,
                fingerprint=current_fp,
                cache_path=target_cache_path,
            )

        try:
            self.after(0, _notify_on_ui)
        except (tk.TclError, RuntimeError, AttributeError):
            pass
        return True

    def _show_browser_extension_update_banner(
        self,
        *,
        message: str,
        fingerprint: str,
        cache_path: Path,
    ) -> None:
        """在主視窗頂部顯示非阻斷溫和提示條，提醒使用者至 chrome://extensions 重新載入插件。"""
        self._dismiss_browser_extension_update_banner(save_fp=False)
        if not hasattr(self, "notebook"):
            return
        banner = tk.Frame(
            self,
            bg="#fef3c7",
            highlightbackground="#f59e0b",
            highlightthickness=1,
            padx=10,
            pady=6,
        )
        lbl = tk.Label(
            banner,
            text=f"🧩 {message}",
            bg="#fef3c7",
            fg="#92400e",
            font=("Microsoft JhengHei UI", 9, "bold"),
            justify="left",
            anchor="w",
            wraplength=760,
        )
        lbl.pack(side="left", fill="x", expand=True, padx=(0, 8))

        def _ack_and_close() -> None:
            self._dismiss_browser_extension_update_banner(save_fp=True)

        def _open_guide_and_ack() -> None:
            self._dismiss_browser_extension_update_banner(save_fp=True)
            if hasattr(self, "open_browser_bridge_dialog"):
                self.open_browser_bridge_dialog()

        btn_ack = ttk.Button(banner, text=t("bridge.ext_updated_ack_btn"), command=_ack_and_close)
        btn_ack.pack(side="right", padx=(4, 0))
        btn_guide = ttk.Button(banner, text=t("bridge.ext_updated_guide_btn"), command=_open_guide_and_ack)
        btn_guide.pack(side="right", padx=(4, 0))

        self._ext_update_banner = banner
        self._ext_update_pending_fp = fingerprint
        self._ext_update_cache_path = Path(cache_path)
        try:
            banner.pack(before=self.notebook, fill="x", padx=8, pady=(4, 2))
        except (tk.TclError, RuntimeError):
            try:
                banner.pack(fill="x", padx=8, pady=(4, 2))
            except (tk.TclError, RuntimeError):
                pass

    def _dismiss_browser_extension_update_banner(self, *, save_fp: bool = True) -> None:
        """關閉瀏覽器插件更新提醒條；若 save_fp=True 則更新基準指紋，下次重開不再重複提醒。"""
        if save_fp:
            fp = str(getattr(self, "_ext_update_pending_fp", "") or "").strip()
            cp = getattr(self, "_ext_update_cache_path", None)
            if fp and cp is not None:
                save_browser_extension_fingerprint(Path(cp), fp)
        banner = getattr(self, "_ext_update_banner", None)
        self._ext_update_banner = None
        if banner is not None:
            try:
                if banner.winfo_exists():
                    banner.destroy()
            except (tk.TclError, RuntimeError):
                pass

    def _on_toggle_cloud_cut_mode(self) -> None:
        self._save_config()
        self._update_cloud_cut_btn_label()
        self._sync_ui_button_states()

    def _update_cloud_cut_btn_label(self) -> None:
        if hasattr(self, "vod_dl_btn"):
            txt = t("tab1.load_stream_cloud") if self.cloud_cut_mode_var.get() else t("tab1.dl_and_load")
            self.vod_dl_btn.configure(text=txt)

    def _sync_ui_button_states(self) -> None:
        """依目前專案具備的素材（本機原片／純音訊／彈幕／字幕／網址／候選清單），自動鎖定不可用功能按鈕"""
        if not hasattr(self, "step1_btn"):
            return
        v_str = self.video_var.get().strip() if hasattr(self, "video_var") else ""
        c_str = self.chat_var.get().strip() if hasattr(self, "chat_var") else ""
        s_str = self.sub_var.get().strip() if hasattr(self, "sub_var") else ""
        vp = Path(v_str) if v_str else None
        cp = Path(c_str) if c_str else None
        sp = Path(s_str) if s_str else None

        has_local_video = bool(vp and vp.is_file() and vp.suffix.lower() in {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".m4v", ".avi", ".mpg", ".mpeg", ".m2ts"})
        has_local_audio = bool(vp and vp.is_file() and vp.suffix.lower() in {".mp3", ".m4a", ".wav", ".opus", ".m4b", ".aac", ".flac"})
        has_local_media = has_local_video or has_local_audio
        has_any_media = bool(vp and vp.is_file())
        has_chat = bool(cp and cp.is_file())
        has_sub = bool(sp and sp.is_file())
        has_url = bool(self._current_vod_url or extract_first_url(self.url_var.get() if hasattr(self, "url_var") else ""))

        can_step1 = has_any_media or has_chat or has_sub or bool(self._current_heatmap)
        has_clips = len(self.clips) > 0
        has_sel_clip = (self._selected_clip_idx is not None) and (0 <= self._selected_clip_idx < len(self.clips))
        has_loaded_vod = has_any_media or has_chat or has_sub or bool(self._current_vod_folder) or bool(self.vod_title_var.get().strip())
        can_step2 = has_clips and (has_local_media or has_url)
        can_trim = has_sel_clip and (has_local_media or has_url)
        can_export_tl = has_local_video and has_clips

        self.step1_btn.configure(state="normal" if can_step1 else "disabled")
        self.step2_btn.configure(
            text=tr_text("Step 2: ⚡ 雲端直切" if ((not has_local_media) and has_url) else "Step 2: 開始無損切片"),
            state="normal" if can_step2 else "disabled",
        )
        self.trim_btn.configure(state="normal" if can_trim else "disabled")
        self.export_timeline_btn.configure(state="normal" if can_export_tl else "disabled")
        if hasattr(self, "vod_tags_btn"):
            self.vod_tags_btn.configure(state="normal" if (has_loaded_vod or has_clips) else "disabled")
        if hasattr(self, "write_memory_btn"):
            self.write_memory_btn.configure(state="normal" if has_sel_clip else "disabled")

    def _toggle_auto_group_from_badge(self) -> None:
        """點擊指示燈一鍵切換自動分類開／關"""
        self.auto_group_enabled_var.set(not self.auto_group_enabled_var.get())
        self._save_config()
        if self.auto_group_enabled_var.get():
            v_str = self.video_var.get().strip()
            if v_str and Path(v_str).is_file():
                self._auto_assign_vod_group(
                    Path(v_str).parent.name,
                    self.vod_title_var.get().strip(),
                    self._current_vod_uploader,
                )
            else:
                self._update_auto_group_badge("")
        else:
            self._update_auto_group_badge("")

    def _update_auto_group_badge(self, _group_name: str = "") -> None:
        """更新輸入網址區的自動分類顯示燈狀態（開啟時固定顯示『● 自動分類』，不隨載入專案改名）"""
        if not hasattr(self, "auto_group_badge_lbl"):
            return
        if not self.auto_group_enabled_var.get():
            self.auto_group_badge_lbl.configure(text=tr_text("○ 自動分類：關"), bg="#f3f4f6", fg="#6b7280")
        else:
            self.auto_group_badge_lbl.configure(text=tr_text("● 自動分類"), bg="#dcfce7", fg="#166534")

    def _match_vod_group_with_autocreate(self, title: str, uploader: str) -> str:
        """執行自動分類比對；若開啟自動新增新主播子資料夾則同步寫入分類資料夾清單"""
        created: List[dict[str, Any]] = []
        matched = match_vod_group_auto(
            title,
            uploader,
            self.vod_groups,
            priority_mode=self.auto_group_priority_var.get(),
            auto_create_streamer=bool(self.auto_group_create_streamer_var.get()),
            streamer_root=self.auto_group_streamer_root_var.get().strip(),
            created_out=created,
        )
        if created:
            existing_keys = {format_vod_group_key(g) for g in self.vod_groups if g.get("name")}
            for item in created:
                k = format_vod_group_key(item)
                if k in existing_keys:
                    continue
                p = str(item.get("parent", "")).strip()
                ins_idx = len(self.vod_groups)
                if p:
                    last_fam = -1
                    for i, g in enumerate(self.vod_groups):
                        gk = format_vod_group_key(g)
                        if gk == p or gk.startswith(p + VOD_GROUP_SEP):
                            last_fam = i
                    if last_fam >= 0:
                        ins_idx = last_fam + 1
                self.vod_groups.insert(ins_idx, item)
                existing_keys.add(k)
                self.log(tr_log(f"[自動分類] 已自動建立新主播子資料夾：「{k}」（透明顯色）。"))
        return matched

    def _auto_assign_vod_group(self, folder_name: str, title: str, uploader: str) -> None:
        """輸入／載入直播後，若開啟自動分類且尚未手動分類，則自動依主播名稱與關鍵字歸類並點亮顯示燈"""
        fname = (folder_name or "").strip()
        if not fname:
            self._update_auto_group_badge("")
            return
        valid_names = {format_vod_group_key(g) for g in self.vod_groups if g.get("name")}
        cur = self.vod_group_map.get(fname, "")
        if cur and cur in valid_names:
            self._update_auto_group_badge(cur)
            return
        if not self.auto_group_enabled_var.get():
            self._update_auto_group_badge("")
            return
        matched = self._match_vod_group_with_autocreate(title, uploader)
        if matched:
            self.vod_group_map[fname] = matched
            self._save_config()
            self._update_auto_group_badge(matched)
            who = f"主播「{uploader}」" if uploader else "直播標題"
            self.log(tr_log(f"[自動分類] 已依{who}自動歸類至群組「{matched}」。"))
        else:
            self._update_auto_group_badge("")

    def reclassify_all_vod_groups(
        self,
        *,
        auto_group_enabled_override: Optional[bool] = None,
        create_streamer_override: Optional[bool] = None,
        streamer_root_override: Optional[str] = None,
        priority_override: Optional[str] = None,
    ) -> tuple[int, int]:
        """依最新自動分類優先級與分類資料夾順序，重新計算所有本機直播的歸類（支援隔離預覽設定不提前覆寫主設定）"""
        saved_vars = (
            bool(self.auto_group_enabled_var.get()),
            bool(self.auto_group_create_streamer_var.get()),
            self.auto_group_streamer_root_var.get(),
            self.auto_group_priority_var.get(),
        )
        has_override = any(
            v is not None
            for v in (auto_group_enabled_override, create_streamer_override, streamer_root_override, priority_override)
        )
        if has_override:
            if auto_group_enabled_override is not None:
                self.auto_group_enabled_var.set(bool(auto_group_enabled_override))
            if create_streamer_override is not None:
                self.auto_group_create_streamer_var.set(bool(create_streamer_override))
            if streamer_root_override is not None:
                self.auto_group_streamer_root_var.set(str(streamer_root_override).strip() or "主播")
            if priority_override is not None:
                self.auto_group_priority_var.set(str(priority_override).strip() or "uploader_first")
        try:
            downloads_dir = Path(__file__).resolve().parent / "downloads"
            clips_base = Path(self.out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))
            entries = scan_local_vod_library(
                downloads_dir,
                clips_base,
                external_records=self.external_vod_records,
                entry_overrides=self.vod_library_overrides,
            )
            priority_mode = self.auto_group_priority_var.get().strip() or "uploader_first"
            matched_count = 0
            for e in entries:
                matched = self._match_vod_group_with_autocreate(e.title, e.uploader)
                if matched:
                    self.vod_group_map[e.folder_name] = matched
                    matched_count += 1
                elif e.folder_name in self.vod_group_map:
                    del self.vod_group_map[e.folder_name]
        finally:
            if has_override:
                self.auto_group_enabled_var.set(saved_vars[0])
                self.auto_group_create_streamer_var.set(saved_vars[1])
                self.auto_group_streamer_root_var.set(saved_vars[2])
                self.auto_group_priority_var.set(saved_vars[3])
        self._save_config()
        cur_grp = self.vod_group_map.get(self._current_vod_folder, "") if self._current_vod_folder else ""
        self._update_auto_group_badge(cur_grp)
        if self._library_window and self._library_window.winfo_exists():
            self._library_window._refresh_group_controls()
            self._library_window._apply_filter()
        self.log(
            tr_log(f"[自動分類] 已依優先級「{AUTO_GROUP_PRIORITY_KEY_TO_LABEL.get(priority_mode, priority_mode)}」"
            f"重新分類完成（共 {len(entries)} 場，已歸類 {matched_count} 場）。")
        )
        return len(entries), matched_count

    def list_all_known_streamers(self) -> List[str]:
        """彙整系統所有已知主播名單（主播記憶＋群組＋已標記直播），排除通用分類與日期"""
        generic_lows = {str(g).strip().lower() for g in _BUILTIN_GENERIC_GROUP_NAMES}
        out: List[str] = []

        def _add(name: str) -> None:
            s = (name or "").strip()
            if not s or s.lower() in generic_lows or s in out:
                return
            if re.fullmatch(r"(?:\d{2,4}[/\-.])?\d{1,2}[/\-.]\d{1,2}|\d{5}(?:\.0+)?", s):
                return
            out.append(s)

        for n in self.streamer_memory.list_streamers():
            _add(n)
        s_root = self.auto_group_streamer_root_var.get().strip()
        for g in self.vod_groups:
            gn = str(g.get("name") or "").strip()
            gp = str(g.get("parent") or "").strip()
            if s_root and gp == s_root:
                _add(gn)
            elif not gp and gn != s_root:
                _add(gn)
        for meta in self.vod_tags_map.values():
            for s in meta.get("streamers") or []:
                _add(s)
        return out

    def delete_game_tag_everywhere(self, tag_name: str) -> None:
        """從自訂遊戲／類型清單與所有已標記直播中永久移除指定標籤"""
        tn = (tag_name or "").strip()
        if not tn:
            return
        self.custom_game_tags = [t for t in self.custom_game_tags if str(t).strip() != tn]
        for meta in self.vod_tags_map.values():
            if isinstance(meta.get("tags"), list) and tn in meta["tags"]:
                meta["tags"] = [x for x in meta["tags"] if str(x).strip() != tn]
        self._save_config()
        if self._library_window and self._library_window.winfo_exists():
            try:
                self._library_window._refresh_group_controls()
                self._library_window._apply_filter()
            except Exception:
                pass
        self.log(tr_log(f"[標籤管理] 已永久移除遊戲／類型標籤「{tn}」。"))

    def delete_streamer_tag_everywhere(self, streamer_name: str) -> None:
        """從所有已標記直播與目前精華清單的出演名單中移除指定主播標籤"""
        sn = (streamer_name or "").strip()
        if not sn:
            return
        for meta in self.vod_tags_map.values():
            if isinstance(meta.get("streamers"), list) and sn in meta["streamers"]:
                meta["streamers"] = [x for x in meta["streamers"] if str(x).strip() != sn]
        for c in getattr(self, "clips", []):
            if getattr(c, "streamers", None) and sn in c.streamers:
                c.streamers = [x for x in c.streamers if str(x).strip() != sn]
        self._save_config()
        if self._library_window and self._library_window.winfo_exists():
            try:
                self._library_window._refresh_group_controls()
                self._library_window._apply_filter()
            except Exception:
                pass
        self.log(tr_log(f"[標籤管理] 已移除主播標籤「{sn}」。"))

    def list_all_game_tags(self) -> List[str]:
        """彙整所有已知『遊戲／類型』標籤（內建常用＋自訂＋所有直播已標記標籤）"""
        out: List[str] = []
        for t in self.custom_game_tags:
            tt = str(t or "").strip()
            if tt and tt not in out:
                out.append(tt)
        for meta in self.vod_tags_map.values():
            for t in meta.get("tags") or []:
                tt = str(t or "").strip()
                if tt and tt not in out:
                    out.append(tt)
        return out

    def get_vod_meta_tags(
        self,
        folder_name: str,
        title: str = "",
        uploader: str = "",
    ) -> tuple[List[str], List[str]]:
        """取得某場直播的 (出演主播清單, 遊戲／類型標籤清單)；未手動設定時自動推斷"""
        fname = (folder_name or "").strip()
        if fname and fname in self.vod_tags_map:
            meta = self.vod_tags_map[fname]
            return list(meta.get("streamers") or []), list(meta.get("tags") or [])

        grp = self.vod_group_map.get(fname, "") if fname else ""
        s_root = self.auto_group_streamer_root_var.get().strip()
        grp_streamer = extract_streamer_from_group_key(grp, s_root)
        prim = resolve_streamer_name(
            group_name=grp_streamer or grp,
            uploader=uploader,
            vod_title=title,
            generic_group_names=list(_BUILTIN_GENERIC_GROUP_NAMES) + ([s_root] if s_root else []),
        )
        known = self.list_all_known_streamers()
        streamers = detect_collab_streamers(title or fname, known_streamers=known, primary_streamer=prim)
        tags = extract_game_type_tags_from_title(title or fname, known_streamers=known + streamers)
        return streamers, tags

    def rename_vod_label_everywhere(self, old_name: str, new_name: str) -> None:
        """
        資料夾改名時，同步就地修改對應的主播／遊戲標籤與主播記憶名稱（不新增重複項）：
        - vod_tags_map 內的 streamers 與 tags
        - custom_game_tags
        - streamer_memory.profiles（若舊名存在且新名尚不存在則就地改名）
        - 主畫面目前候選精華清單 clips 的出演人員
        """
        old_s = (old_name or "").strip()
        new_s = (new_name or "").strip()
        if not old_s or not new_s or old_s == new_s:
            return

        def _replace_list_inplace(items: List[str]) -> List[str]:
            out: List[str] = []
            for x in items:
                val = new_s if x == old_s else x
                if val and val not in out:
                    out.append(val)
            return out

        for meta in self.vod_tags_map.values():
            if isinstance(meta.get("streamers"), list) and old_s in meta["streamers"]:
                meta["streamers"] = _replace_list_inplace(meta["streamers"])
            if isinstance(meta.get("tags"), list) and old_s in meta["tags"]:
                meta["tags"] = _replace_list_inplace(meta["tags"])

        if old_s in self.custom_game_tags:
            self.custom_game_tags = _replace_list_inplace(self.custom_game_tags)

        if old_s in self.streamer_memory.profiles and new_s not in self.streamer_memory.profiles:
            prof = self.streamer_memory.profiles.pop(old_s)
            prof.name = new_s
            self.streamer_memory.profiles[new_s] = prof
            self.streamer_memory.save()
            if self._memory_window and self._memory_window.winfo_exists():
                self._memory_window._refresh_streamer_list(select_name=new_s)

        clips_changed = False
        for c in getattr(self, "clips", []):
            if getattr(c, "streamers", None) and old_s in c.streamers:
                c.streamers = _replace_list_inplace(c.streamers)
                clips_changed = True
        if clips_changed and hasattr(self, "_refresh_clip_tree"):
            try:
                self._refresh_clip_tree()
            except Exception:
                pass

    def set_vod_meta_tags(
        self,
        folder_name: str,
        streamers: Sequence[str],
        tags: Sequence[str],
    ) -> None:
        """儲存某場直播的雙維度標籤（出演主播＋遊戲／類型）並同步更新設定"""
        fname = (folder_name or "").strip()
        if not fname:
            return
        clean_s = [str(x).strip() for x in streamers if str(x).strip()]
        clean_t = [str(x).strip() for x in tags if str(x).strip()]
        self.vod_tags_map[fname] = {"streamers": clean_s, "tags": clean_t}
        if clean_s:
            existing_grp = str(self.vod_group_map.get(fname, "") or "").strip()
            # 保護既有兩層以上路徑分類（例如 主播/某某/遊戲），不強制覆寫為單層
            if "/" not in existing_grp:
                self.vod_group_map[fname] = clean_s[0]
                if fname == self._current_vod_folder:
                    self._update_auto_group_badge(clean_s[0])
        for t in clean_t:
            if t not in self.custom_game_tags:
                self.custom_game_tags.append(t)
        self._save_config()

    def open_vod_tags_dialog(
        self,
        folder_name: Optional[str] = None,
        title: str = "",
        uploader: str = "",
        parent: Optional[tk.Misc] = None,
        on_saved: Optional[Callable[[List[str], List[str]], None]] = None,
    ) -> None:
        """開啟主播標籤編輯視窗（在主畫面有選取 Clip 時可批次貼主播標籤，沒選取時直接套用至整場全部 Clip）"""
        from_main = (folder_name is None)
        fname = (folder_name if folder_name is not None else self._current_vod_folder).strip()
        if not fname:
            v_str = self.video_var.get().strip()
            if v_str:
                fname = Path(v_str).parent.name
        if not fname:
            messagebox.showinfo(tr_log("提示"), tr_log("請先載入一場直播，再管理標籤。"), parent=parent or self)
            return
        use_title = title or self.vod_title_var.get().strip() or fname
        use_uploader = uploader or self._current_vod_uploader
        vod_s, init_t = self.get_vod_meta_tags(fname, title=use_title, uploader=use_uploader)

        sel_indices = self._get_selected_clip_indices() if (from_main and self.clips) else []
        if sel_indices and self.clips[sel_indices[0]].streamers:
            init_s = list(self.clips[sel_indices[0]].streamers)
        else:
            init_s = list(vod_s)

        def _after_save(new_s: List[str], new_t: List[str], scope: str) -> None:
            s_txt = "、".join(new_s) if new_s else "（未指定）"
            t_txt = "、".join(new_t) if new_t else "（無）"
            if from_main and self.clips:
                self._push_clip_undo()
                if scope == "selected_clips" and sel_indices:
                    for idx in sel_indices:
                        if 0 <= idx < len(self.clips):
                            self.clips[idx].streamers = list(new_s)
                    self._refresh_clip_tree(sync_sheet=False)
                    self.clip_tree.selection_set([str(i) for i in sel_indices if self.clip_tree.exists(str(i))])
                    self.log(tr_log(f"[主播標籤] 已為選取的 {len(sel_indices)} 支 Clip 貼上主播：{s_txt}（按 Ctrl+Z 可復原）"))
                else:
                    for c in self.clips:
                        c.streamers = list(new_s)
                    self._refresh_clip_tree(sync_sheet=False)
                    self.log(tr_log(f"[主播標籤] 已套用至整場與全部 {len(self.clips)} 支 Clip → 主播：{s_txt}｜遊戲／類型：{t_txt}"))
            else:
                self.log(tr_log(f"[主播標籤] 已更新「{use_title[:28]}」→ 主播：{s_txt}｜遊戲／類型：{t_txt}"))
            if on_saved is not None:
                on_saved(new_s, new_t)

        VodTagsEditDialog(
            parent or self,
            self,
            folder_name=fname,
            title=use_title,
            init_streamers=init_s,
            init_tags=init_t,
            selected_clip_count=len(sel_indices) if from_main else 0,
            total_clip_count=len(self.clips) if from_main else 0,
            on_saved=_after_save,
        )

    def _get_current_streamer_name(self, params_override: Optional[dict[str, Any]] = None) -> str:
        """自動推斷目前主畫面直播的主開台主播名稱（雙維度標籤優先 → 群組 → 頻道名 → 標題括號）"""
        p = params_override or {}
        vod_folder = str(p["vod_folder"]).strip() if "vod_folder" in p else self._current_vod_folder
        vod_title = str(p["vod_title"]).strip() if "vod_title" in p else self.vod_title_var.get().strip()
        vod_uploader = str(p["vod_uploader"]).strip() if "vod_uploader" in p else self._current_vod_uploader
        streamers, _ = self.get_vod_meta_tags(
            vod_folder,
            title=vod_title,
            uploader=vod_uploader,
        )
        if streamers:
            return streamers[0]
        grp = self.vod_group_map.get(vod_folder, "") if vod_folder else ""
        return resolve_streamer_name(
            group_name=grp,
            uploader=vod_uploader,
            vod_title=vod_title,
            generic_group_names=list(_BUILTIN_GENERIC_GROUP_NAMES),
        )

    def _learn_from_clip_trim(self, clip: HighlightClip) -> None:
        if not bool(self.streamer_memory_enabled_var.get()):
            return
        if clip.ai_orig_start is None or clip.ai_orig_end is None:
            return
        streamer = self._get_current_streamer_name()
        if not streamer:
            return
        if self.streamer_memory.record_trim_feedback(
            streamer,
            clip.ai_orig_start,
            clip.ai_orig_end,
            clip.start_time,
            clip.end_time,
        ):
            # 記錄完即更新基準，避免同一支重複按套用重複累加
            clip.ai_orig_start = float(clip.start_time)
            clip.ai_orig_end = float(clip.end_time)

    def _learn_from_clip_kept(self, clip: HighlightClip, streamer_override: str = "") -> None:
        if not streamer_override and not bool(self.streamer_memory_enabled_var.get()):
            return
        streamer = (streamer_override or self._get_current_streamer_name()).strip()
        if not streamer:
            return
        # 找最接近該片段 peak_sec 的熱點彈幕抽樣供專屬梗詞萃取
        chats: List[str] = []
        for c in self.clusters:
            if abs(c.peak_sec - clip.peak_sec) <= 45 and c.sample_chats:
                chats.extend(c.sample_chats)
                break
        self.streamer_memory.record_clip_kept(
            streamer=streamer,
            title=clip.title,
            summary=build_clip_comment(clip),
            duration_sec=max(0, int(clip.end_time - clip.start_time)),
            sample_chats=chats or None,
        )

    def _learn_from_clip_rejected(self, clip: HighlightClip, streamer_override: str = "") -> None:
        if not streamer_override and not bool(self.streamer_memory_enabled_var.get()):
            return
        streamer = (streamer_override or self._get_current_streamer_name()).strip()
        if not streamer:
            return
        self.streamer_memory.record_clip_rejected(
            streamer=streamer,
            title=clip.title,
            summary=build_clip_comment(clip),
        )

    def save_picked_clips_to_memory(self) -> None:
        """將目前候選清單中『反白選取』的 Clip 寫入主播記憶（提供「寫入正例 / 寫入負例 / 取消」三選一；自動依主播寫入並自動建檔）"""
        if not self.clips:
            messagebox.showinfo(tr_log("提示"), tr_log("目前候選精華清單沒有片段，請先分析或載入一場直播。"))
            return
        sel_indices = self._get_selected_clip_indices()
        picked = [self.clips[i] for i in sel_indices]
        if not picked:
            messagebox.showinfo(tr_log("提示"), tr_log("請先用左鍵拖曳或 Ctrl／Shift 選取要寫入主播記憶的片段！"))
            return

        default_streamers, _ = self.get_vod_meta_tags(
            self._current_vod_folder,
            title=self.vod_title_var.get().strip(),
            uploader=self._current_vod_uploader,
        )

        win = tk.Toplevel(self)
        win.title(tr_text("寫入主播記憶"))
        win.transient(self)
        win.grab_set()
        win.attributes("-topmost", True)

        preview_cast: List[str] = []
        for c in picked:
            for s in (c.streamers or default_streamers):
                ss = str(s or "").strip()
                if ss and ss not in preview_cast:
                    preview_cast.append(ss)
        cast_hint = "、".join(preview_cast) if preview_cast else "（尚未標示主播）"

        msg = (
            f"目前已選取 {len(picked)} 支精華片段。\n"
            f"對應主播：{cast_hint}\n\n"
            "請問要將這些選取的片段寫入為「正例（喜歡）」還是「負例（不要）」？\n"
            "（若主播記憶中尚無該主播，將自動新增並寫入）"
        )
        btn_row = ttk.Frame(win)
        btn_row.pack(side="bottom", fill="x", padx=16, pady=(6, 12))
        ttk.Label(win, text=msg, justify="left", wraplength=480).pack(side="top", anchor="w", padx=16, pady=(14, 8))

        def _do_write(kind: str) -> None:
            win.destroy()
            before_known = set(self.streamer_memory.list_streamers())
            stats: Dict[str, int] = {}
            unassigned_cnt = 0
            for c in picked:
                cast = [str(s).strip() for s in (c.streamers or default_streamers) if str(s or "").strip()]
                if not cast:
                    unassigned_cnt += 1
                    continue
                for name in cast:
                    if kind == "pos":
                        self._learn_from_clip_kept(c, streamer_override=name)
                    else:
                        self._learn_from_clip_rejected(c, streamer_override=name)
                    stats[name] = stats.get(name, 0) + 1

            if not stats:
                messagebox.showwarning(
                    tr_log("尚未標示主播"),
                    tr_log("這批選取的 Clip 尚未標示任何主播。\n\n"
                    "請先點「管理標籤」貼上主播，再按「寫入主播記憶」！"),
                )
                return

            kind_lbl = "正例（喜歡）" if kind == "pos" else "負例（不要）"
            lines = [
                f"• {name}{'（自動新增主播）' if name not in before_known else ''}：{cnt} 筆{kind_lbl}"
                for name, cnt in stats.items()
            ]
            if unassigned_cnt > 0:
                lines.append(f"\n（另有 {unassigned_cnt} 支未標示主播的 Clip 已略過）")
            self.log(tr_log(f"[主播記憶] 已寫入{kind_lbl}：" + "；".join(f"{n}({cnt}筆)" for n, cnt in stats.items())))
            self.status_var.set(tr_log(f"✓ 已寫入{kind_lbl}至主播記憶（共 {sum(stats.values())} 筆）"))

        ttk.Button(btn_row, text="👍 寫入正例", command=lambda: _do_write("pos")).pack(side="left", padx=(0, 8))
        ttk.Button(btn_row, text="👎 寫入負例", command=lambda: _do_write("neg")).pack(side="left", padx=(0, 8))
        ttk.Button(btn_row, text="取消", command=win.destroy).pack(side="right")
        win.protocol("WM_DELETE_WINDOW", win.destroy)
        self._fit_dialog_to_content(win, min_w=490, min_h=190)

    def open_streamer_memory_dialog(self) -> None:
        """開啟主播專屬學習記憶檢視與編輯視窗"""
        if self._memory_window and self._memory_window.winfo_exists():
            apply_i18n_to_widget_tree(self._memory_window)
            self._memory_window.lift()
            self._memory_window.focus_force()
            self._memory_window._refresh_streamer_list(select_name=self._get_current_streamer_name())
            return
        self._memory_window = StreamerMemoryDialog(self)

    def open_whisper_glossary_dialog(self) -> None:
        """開啟獨立分群組的 Whisper 專有名詞詞庫管理視窗"""
        if self._glossary_window and self._glossary_window.winfo_exists():
            apply_i18n_to_widget_tree(self._glossary_window)
            self._glossary_window.lift()
            self._glossary_window.focus_force()
            return
        self._glossary_window = WhisperGlossaryDialog(self)

    def open_settings_dialog(self) -> None:
        """開啟系統設定視窗（下載前確認檔名開關＋自動分類＋偏好設定）"""
        if self._settings_window and self._settings_window.winfo_exists():
            apply_i18n_to_widget_tree(self._settings_window)
            self._settings_window.lift()
            self._settings_window.focus_force()
            return
        self._settings_window = AppSettingsDialog(self)

    def open_advanced_mcp_dialog(self) -> None:
        """開啟進階／選用整合（MCP）獨立子視窗。"""
        if self._advanced_mcp_window and self._advanced_mcp_window.winfo_exists():
            apply_i18n_to_widget_tree(self._advanced_mcp_window)
            self._advanced_mcp_window.lift()
            self._advanced_mcp_window.focus_force()
            return
        self._advanced_mcp_window = AdvancedMcpDialog(self)

    def _update_sheet_btn_label(self, running: bool, detail: str = "") -> None:
        if hasattr(self, "sheet_batch_btn") and self.winfo_exists():
            try:
                if running:
                    txt = (
                        t("toolbar.sheet_batch_running_detail", detail=detail)
                        if detail
                        else t("toolbar.sheet_batch_running")
                    )
                else:
                    txt = t("toolbar.sheet_batch")
                self.sheet_batch_btn.configure(text=txt)
            except Exception:
                pass
        if hasattr(self, "step1_stop_btn") and self.winfo_exists():
            try:
                if running or self._step1_running:
                    self.step1_stop_btn.configure(state="normal")
                else:
                    self.step1_stop_btn.configure(state="disabled")
            except Exception:
                pass

    def open_sheet_batch_window(self) -> None:
        """開啟本機 Excel/CSV 與 Google 試算表批次下載與時間軸自動登記視窗（若藏在背景則直接叫回）"""
        if self._sheet_window and self._sheet_window.winfo_exists():
            self._sheet_window.deiconify()
            self._sheet_window.state("normal")
            self._sheet_window.refresh_i18n()
            self._sheet_window.lift()
            self._sheet_window.focus_force()
            return
        win = SheetBatchWindow(self)
        self._sheet_window = win
        self._sheet_window_running = bool(getattr(win, "_running", False))

        def _on_sheet_destroy(event: Any, target_win: Any = win) -> None:
            if getattr(event, "widget", None) is target_win:
                self._sheet_window_running = False
                if getattr(self, "_sheet_window", None) is target_win:
                    self._sheet_window = None

        try:
            win.bind("<Destroy>", _on_sheet_destroy, add="+")
        except Exception:
            pass

    def _refresh_srt_glossary_choices(self) -> None:
        cb = getattr(self, "srt_glossary_cb", None)
        if cb is None:
            return
        keys = [format_vod_group_key(g) for g in self.whisper_glossary_groups
                if g.get("enabled", True) and format_vod_group_key(g)]
        self._srt_glossary_keys = [""] + list(dict.fromkeys(keys))
        if self.srt_glossary_group_override not in self._srt_glossary_keys:
            self.srt_glossary_group_override = ""
        cb.configure(values=[tr_text("自動識別（依檔名／AI）")] + self._srt_glossary_keys[1:],
                     state="readonly" if self.srt_use_glossary_var.get() else "disabled")
        cb.current(self._srt_glossary_keys.index(self.srt_glossary_group_override))

    def _srt_glossary_selected(self, _event: Any = None) -> None:
        index = self.srt_glossary_cb.current()
        self.srt_glossary_group_override = self._srt_glossary_keys[index] if 0 <= index < len(self._srt_glossary_keys) else ""
        self._save_config()

    def _srt_glossary_toggle(self) -> None:
        self._refresh_srt_glossary_choices()
        self._save_config()

    def _select_glossary_for_context(
        self,
        *,
        title: str = "",
        uploader: str = "",
        filename: str = "",
        streamers: Sequence[str] = (),
        game_tags: Sequence[str] = (),
        sample_text: str = "",
        log: Optional[Callable[[str], None]] = None,
        params_override: Optional[dict[str, Any]] = None,
    ) -> List[dict[str, Any]]:
        """讀取詞庫前，由 AI（或本機規則）先確認本次需要載入哪些專名詞庫資料夾"""
        p = params_override or {}
        override = str(p.get("srt_glossary_group_override") or "")
        groups = self.whisper_glossary_groups
        if override and any(format_vod_group_key(g) == override and g.get("enabled", True) for g in groups):
            return [g for g in groups if g.get("enabled", True) and str(g.get("terms", "")).strip()
                    and (format_vod_group_key(g) == override or str(g.get("parent", "")).strip() == override
                         or resolve_glossary_scope(g, groups) in (GLOSSARY_SCOPE_DAILY, GLOSSARY_SCOPE_MANUAL))]
        provider = str(p["provider"] if "provider" in p else self.llm_provider_var.get()).strip() or LLM_PROVIDER_GEMINI
        model_name = str(p["model_name"] if "model_name" in p else self.model_var.get()).strip() or "gemini-3.5-flash-lite"
        base_url = str(p["base_url"] if "base_url" in p else self.llm_base_url_var.get()).strip() or DEFAULT_OPENAI_BASE_URL
        api_key = (
            get_openai_api_key()
            if provider.lower() in (LLM_PROVIDER_OPENAI, "openai", "openai_compat", "ollama")
            else get_gemini_api_key()
        )
        chosen, _summary = select_relevant_glossary_groups(
            self.whisper_glossary_groups,
            title=title,
            uploader=uploader,
            filename=filename,
            streamers=streamers,
            game_tags=game_tags,
            sample_text=sample_text,
            use_ai=bool(p["glossary_ai_select"] if "glossary_ai_select" in p else self.glossary_ai_select_var.get()),
            provider=provider,
            model_name=model_name,
            api_key=api_key,
            base_url=base_url,
            local_only=bool(p["local_only"] if "local_only" in p else self.local_only_privacy_var.get()),
            log=log or self.log,
        )
        return chosen

    def _collect_enabled_glossary_raw_tokens(
        self,
        selected_groups: Optional[Sequence[dict[str, Any]]] = None,
    ) -> List[str]:
        tokens: List[str] = []
        src_groups = self.whisper_glossary_groups if selected_groups is None else selected_groups
        for wg in src_groups:
            if not bool(wg.get("enabled", True)):
                continue
            raw_terms = str(wg.get("terms", "")).replace("\r", "\n").replace("，", ",").replace("、", ",").replace("\n", ",")
            for tok in raw_terms.split(","):
                t = tok.strip()
                if t:
                    tokens.append(t)
        return tokens

    def _get_glossary_translation_pairs(
        self,
        target_lang: str = "",
        *,
        strict_lang_only: bool = False,
        selected_groups: Optional[Sequence[dict[str, Any]]] = None,
    ) -> List[tuple[str, str]]:
        """從本次選定的專名詞庫抽出符合目標語言的『原文=指定譯文／習慣換字』對照表"""
        _asr, pairs = parse_glossary_entries(
            self._collect_enabled_glossary_raw_tokens(selected_groups=selected_groups),
            target_lang=target_lang,
            strict_lang_only=strict_lang_only,
        )
        return pairs

    def _build_whisper_initial_prompt(
        self,
        lang_code: str = "",
        selected_groups: Optional[Sequence[dict[str, Any]]] = None,
        title_override: Optional[str] = None,
        uploader_override: Optional[str] = None,
    ) -> str:
        """自動組合主播名＋直播標題＋本次選定的專有名詞詞庫資料夾（適配全語言，不誤導外語與自動偵測辨識）"""
        terms: List[str] = []
        up_val = (uploader_override if uploader_override is not None else self._current_vod_uploader).strip()
        if up_val:
            terms.append(up_val)
        vt = (title_override if title_override is not None else self.vod_title_var.get()).strip()
        if vt:
            terms.append(vt[:48])
        asr_glossary, _pairs = parse_glossary_entries(
            self._collect_enabled_glossary_raw_tokens(selected_groups=selected_groups)
        )
        terms.extend(asr_glossary)
        unique_terms = list(dict.fromkeys(terms))
        norm_lang = (lang_code or "").strip().lower()
        # 自動偵測（""）與非中文語系一律使用語言中性提示，避免強塞繁體中文造成外語語系偏置
        if norm_lang not in ("zh", "zh-tw", "zh-cn"):
            if not unique_terms:
                return ""
            return ("Glossary / proper nouns: " + ", ".join(unique_terms))[:220]
        if not unique_terms:
            return "以下為台灣繁體中文 VTuber 直播語音。"
        prompt = "以下為台灣繁體中文直播語音，專有名詞與人名參考：" + "、".join(unique_terms)
        return prompt[:220]

    def _update_asset_status_label(self) -> None:
        chat_str = self.chat_var.get().strip()
        sub_str = self.sub_var.get().strip()
        chat_part = f"彈幕：{Path(chat_str).name}" if (chat_str and Path(chat_str).is_file()) else "彈幕：無（自動啟用音軌突波備援）"
        sub_part = f"｜CC字幕：{Path(sub_str).name}" if (sub_str and Path(sub_str).is_file()) else ""
        self.asset_status_var.set(f"{chat_part}{sub_part}")

    def _pick_out_dir(self) -> None:
        p = filedialog.askdirectory()
        if p:
            self.out_dir_var.set(p)
            self._save_config()

    def _open_current_clip_dir(self) -> None:
        """一鍵開啟目前直播的切片輸出資料夾，並自動同步載入該資料夾內的既有 Clip（若清單尚空）"""
        target = self._get_target_clip_dir()
        if target.is_dir():
            if not self.clips:
                self._load_existing_clips_for_current_vod()
        else:
            base = Path(self.out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))
            base.mkdir(parents=True, exist_ok=True)
            target = base
        self._action_open_in_folder(target)

    def log(self, msg: str) -> None:
        if getattr(self, "_shutdown_started", False):
            return

        def _append() -> None:
            try:
                if getattr(self, "_shutdown_started", False) or not self.winfo_exists():
                    return
                if not hasattr(self, "log_box") or not self.log_box.winfo_exists():
                    return
                self.log_box.configure(state="normal")
                self.log_box.insert("end", tr_log(msg) + "\n")
                self.log_box.see("end")
                self.log_box.configure(state="disabled")
                if self._sheet_window and self._sheet_window.winfo_exists() and self._sheet_window._running:
                    self._sheet_window.append_live_log(msg)
            except (tk.TclError, RuntimeError):
                pass

        try:
            self.after(0, _append)
        except (tk.TclError, RuntimeError):
            pass

    def set_progress(self, percent: float, status: str) -> None:
        if getattr(self, "_shutdown_started", False):
            return
        try:
            raw_pct = float(percent)
        except (TypeError, ValueError):
            raw_pct = 0.0

        def _update() -> None:
            try:
                if getattr(self, "_shutdown_started", False) or not self.winfo_exists():
                    return
                bar = getattr(self, "progress_bar", None)
                if raw_pct < 0.0:
                    if bar is not None and not getattr(self, "_prog_indet", False):
                        bar.configure(mode="indeterminate")
                        bar.start(12)
                        self._prog_indet = True
                    self.status_var.set(status)
                else:
                    pct = max(0.0, min(100.0, raw_pct))
                    if bar is not None and getattr(self, "_prog_indet", False):
                        bar.stop()
                        bar.configure(mode="determinate")
                        self._prog_indet = False
                    self.progress_var.set(pct)
                    self.status_var.set(f"{status} ({pct:.0f}%)")
            except (tk.TclError, RuntimeError):
                pass

        try:
            self.after(0, _update)
        except (tk.TclError, RuntimeError):
            pass

    def _run_in_thread(self, target: Callable[[], None]) -> None:
        threading.Thread(target=target, daemon=True).start()

    def open_api_key_dialog(self) -> None:
        """AI 模型後端與 API Key 設定（支援 Gemini 與 OpenAI 相容端點／本機 Ollama，金鑰存入 Windows 環境變數）"""
        win = tk.Toplevel(self)
        win.title(tr_text("AI 模型後端與 API Key 設定"))
        win.transient(self)
        win.grab_set()

        prov_var = tk.StringVar(value=self.llm_provider_var.get().strip() or LLM_PROVIDER_GEMINI)
        base_url_var = tk.StringVar(value=self.llm_base_url_var.get().strip() or DEFAULT_OPENAI_BASE_URL)
        gem_key_var = tk.StringVar(value=get_gemini_api_key())
        oai_key_var = tk.StringVar(value=get_openai_api_key())
        model_var = tk.StringVar(value=self.model_var.get().strip())
        scroll_outer, content, _canvas, _scrollbar = create_scrollable_frame(win)
        dirty = [False]
        original = [None]
        model_cbs = []
        candidate_models = {
            LLM_PROVIDER_GEMINI: list(self._discovered_gemini_models),
            LLM_PROVIDER_OPENAI: list(self._discovered_openai_models),
        }

        save_btn_ref: List[Any] = []

        def _capture_ai_snapshot() -> tuple[Any, ...]:
            return (
                prov_var.get(),
                base_url_var.get(),
                gem_key_var.get(),
                oai_key_var.get(),
                model_var.get(),
                tuple(candidate_models[LLM_PROVIDER_GEMINI]),
                tuple(candidate_models[LLM_PROVIDER_OPENAI]),
            )

        def _mark_dirty(*_args: Any) -> None:
            dirty[0] = original[0] is not None and _capture_ai_snapshot() != original[0]
            if save_btn_ref and save_btn_ref[0].winfo_exists():
                save_btn_ref[0].configure(state="normal" if dirty[0] else "disabled")

        def _models_for(provider: str) -> List[str]:
            if provider == LLM_PROVIDER_OPENAI:
                return list(candidate_models[LLM_PROVIDER_OPENAI] or OPENAI_MODEL_CHOICES)
            return list(candidate_models[LLM_PROVIDER_GEMINI] or GEMINI_MODEL_CHOICES)

        def _refresh_candidate_models(*_args: Any) -> None:
            if not model_cbs:
                return
            choices = _models_for(prov_var.get())
            for combo in model_cbs:
                combo.configure(values=choices)
            if model_var.get().strip() not in choices and choices:
                model_var.set(choices[0])

        # 後端選擇
        prov_frame = ttk.LabelFrame(content, text="AI 後端引擎")
        prov_frame.pack(fill="x", padx=14, pady=(10, 6))
        ttk.Radiobutton(
            prov_frame,
            text="Gemini API（預設，支援自動備援模型）",
            variable=prov_var,
            value=LLM_PROVIDER_GEMINI,
        ).pack(anchor="w", padx=10, pady=(4, 2))
        ttk.Radiobutton(
            prov_frame,
            text="OpenAI 相容端點 / 本機模型（Ollama、LM Studio、OpenAI、DeepSeek）",
            variable=prov_var,
            value=LLM_PROVIDER_OPENAI,
        ).pack(anchor="w", padx=10, pady=(2, 6))

        # Gemini 設定區（依上方所選引擎動態單一顯示）
        gem_frame = ttk.LabelFrame(content, text=t("ai.gem_frame_title"))
        gem_row = ttk.Frame(gem_frame)
        gem_row.pack(fill="x", padx=10, pady=6)
        gem_key_entry = ttk.Entry(gem_row, textvariable=gem_key_var, show="*", width=26)
        gem_key_entry.pack(side="left", fill="x", expand=True)

        def _open_gemini_apikey_page() -> None:
            if bool(self.local_only_privacy_var.get()) or is_local_only_privacy_enabled():
                messagebox.showwarning(
                    t("ai.get_key_local_only_title"),
                    t("ai.get_key_local_only_msg"),
                    parent=win,
                )
                return
            webbrowser.open("https://aistudio.google.com/apikey")

        gem_get_key_btn = ttk.Button(
            gem_row,
            text=t("ai.get_gemini_key_btn"),
            command=_open_gemini_apikey_page,
        )
        gem_get_key_btn.pack(side="left", padx=(6, 0))
        gem_detect_btn = ttk.Button(gem_row, text="偵測可用模型")
        gem_detect_btn.pack(side="left", padx=(6, 0))
        gem_model_row = ttk.Frame(gem_frame)
        gem_model_row.pack(fill="x", padx=10, pady=(0, 6))
        ttk.Label(gem_model_row, text=t("ai.settings_model")).pack(side="left")
        gem_model_cb = ttk.Combobox(gem_model_row, textvariable=model_var, state="readonly", width=38)
        gem_model_cb.pack(side="left", fill="x", expand=True, padx=(6, 0))
        model_cbs.append(gem_model_cb)

        def _detect_gemini_models() -> None:
            if self._is_cloud_llm_blocked(LLM_PROVIDER_GEMINI):
                messagebox.showwarning(
                    tr_log("🔒 僅本機模式已攔截雲端連線"),
                    tr_log("目前已勾選「🔒 僅本機模式」，已攔截偵測雲端 Gemini 模型清單。\n"
                    "若需使用雲端 Gemini，請先取消勾選頂部的「🔒 僅本機模式」。"),
                    parent=win,
                )
                return
            key_now = gem_key_var.get().strip()
            gem_detect_btn.configure(state="disabled", text=tr_text("偵測中..."))

            def _worker() -> None:
                try:
                    models = fetch_gemini_models(key_now)

                    def _on_ok() -> None:
                        if not win.winfo_exists():
                            return
                        candidate_models[LLM_PROVIDER_GEMINI] = list(models)
                        prov_var.set(LLM_PROVIDER_GEMINI)
                        for combo in model_cbs:
                            combo.configure(values=models)
                        model_var.set(models[0])
                        _mark_dirty()
                        if not dirty[0]:
                            dirty[0] = True
                            if save_btn_ref and save_btn_ref[0].winfo_exists():
                                save_btn_ref[0].configure(state="normal")
                        self.log(tr_log(f"[AI 設定] 已從 Gemini API 篩選 {len(models)} 個高速模型（依序備援）：{', '.join(models[:6])}{'...' if len(models) > 6 else ''}"))
                        gem_detect_btn.configure(state="normal", text=tr_text("偵測可用模型"))
                        preview = "\n".join(f"{i}. {m}" for i, m in enumerate(models[:10], start=1))
                        more = f"\n…等共 {len(models)} 個模型" if len(models) > 10 else ""
                        messagebox.showinfo(
                            tr_log("偵測成功（已依速度排序並設為自動備援順序）"),
                            tr_log(f"已自動篩選高速對話模型並填入下拉選單（呼叫失敗或過慢時將依序自動切換下一個）：\n\n{preview}{more}") + "\n\n" + t("ai.models_detected_save_hint"),
                            parent=win,
                        )

                    self.after(0, _on_ok)
                except Exception as exc:
                    err_msg = str(exc)

                    def _on_err() -> None:
                        self.log(tr_log(f"[AI 設定] 偵測 Gemini 可用模型失敗：{err_msg}"))
                        if win.winfo_exists():
                            gem_detect_btn.configure(state="normal", text=tr_text("偵測可用模型"))
                            messagebox.showwarning(tr_log("偵測失敗"), err_msg, parent=win)

                    self.after(0, _on_err)

            self._run_in_thread(_worker)

        gem_detect_btn.configure(command=_detect_gemini_models)

        # OpenAI 相容設定區（依上方所選引擎動態單一顯示）
        oai_frame = ttk.LabelFrame(content, text=t("ai.oai_frame_title"))

        preset_id_to_meta = {p["id"]: p for p in OPENAI_COMPAT_PRESETS}
        preset_id_to_label = {p["id"]: t(p["label_key"]) for p in OPENAI_COMPAT_PRESETS}
        preset_id_to_label["custom"] = t("ai.preset_custom")
        preset_label_to_id = {v: k for k, v in preset_id_to_label.items()}
        preset_labels = [preset_id_to_label[p["id"]] for p in OPENAI_COMPAT_PRESETS] + [preset_id_to_label["custom"]]

        init_preset_id = detect_openai_preset_id(base_url_var.get())
        preset_var = tk.StringVar(value=preset_id_to_label.get(init_preset_id, preset_id_to_label["custom"]))
        preset_hint_var = tk.StringVar(value="")
        syncing_preset = [False]

        preset_row = ttk.Frame(oai_frame)
        preset_row.pack(fill="x", padx=10, pady=(6, 2))
        ttk.Label(preset_row, text=t("ai.preset_service_label")).pack(side="left")
        preset_cb = ttk.Combobox(
            preset_row,
            textvariable=preset_var,
            values=preset_labels,
            state="readonly",
            width=26,
        )
        setattr(preset_cb, "_vtp_i18n_skip", True)
        preset_cb.pack(side="left", fill="x", expand=True, padx=(6, 6))
        preset_action_btn = ttk.Button(preset_row, text=t("ai.preset_btn_ollama"))
        setattr(preset_action_btn, "_vtp_i18n_skip", True)
        preset_action_btn.pack(side="left")

        preset_hint_lbl = ttk.Label(
            oai_frame,
            textvariable=preset_hint_var,
            style="Muted.TLabel",
            wraplength=560,
            justify="left",
            font=("Microsoft JhengHei UI", 8),
        )
        setattr(preset_hint_lbl, "_vtp_i18n_skip", True)
        preset_hint_lbl.pack(anchor="w", padx=10, pady=(0, 4))

        def _update_preset_ui(pid: str) -> None:
            meta = preset_id_to_meta.get(pid)
            if meta is None:
                preset_hint_var.set(t("ai.preset_hint_custom"))
                preset_action_btn.configure(text=t("ai.preset_btn_custom"), state="disabled")
            else:
                preset_hint_var.set(t(meta["hint_key"]))
                preset_action_btn.configure(text=t(meta["btn_key"]), state="normal")

        def _apply_preset_by_id(pid: str) -> None:
            syncing_preset[0] = True
            try:
                preset_var.set(preset_id_to_label.get(pid, preset_id_to_label["custom"]))
                meta = preset_id_to_meta.get(pid)
                if meta is not None:
                    base_url_var.set(meta["url"])
                _update_preset_ui(pid)
            finally:
                syncing_preset[0] = False

        def _on_preset_selected(_event: Any = None) -> None:
            pid = preset_label_to_id.get(preset_var.get().strip(), "custom")
            _apply_preset_by_id(pid)

        def _on_base_url_changed(*_args: Any) -> None:
            if syncing_preset[0]:
                return
            pid = detect_openai_preset_id(base_url_var.get())
            syncing_preset[0] = True
            try:
                preset_var.set(preset_id_to_label.get(pid, preset_id_to_label["custom"]))
                _update_preset_ui(pid)
            finally:
                syncing_preset[0] = False

        def _trigger_preset_action() -> None:
            pid = preset_label_to_id.get(preset_var.get().strip(), "custom")
            meta = preset_id_to_meta.get(pid)
            if meta is None:
                return
            local_only_now = bool(self.local_only_privacy_var.get()) or is_local_only_privacy_enabled()
            if pid == "ollama":
                if is_ollama_installed_locally():
                    messagebox.showinfo(
                        t("ai.ollama_installed_title"),
                        t("ai.ollama_installed_msg"),
                        parent=win,
                    )
                    return
                if local_only_now:
                    messagebox.showwarning(
                        t("ai.get_key_local_only_title"),
                        t("ai.preset_local_only_msg"),
                        parent=win,
                    )
                    return
                if os.name == "nt" and shutil.which("winget"):
                    ans = messagebox.askyesnocancel(
                        t("ai.ollama_winget_title"),
                        t("ai.ollama_winget_msg"),
                        parent=win,
                    )
                    if ans is True:
                        cmd = [
                            "winget", "install", "--id", "Ollama.Ollama", "-e",
                            "--accept-package-agreements", "--accept-source-agreements",
                        ]
                        c_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                        try:
                            subprocess.Popen(cmd, creationflags=c_flags)
                            messagebox.showinfo(
                                t("ai.ollama_winget_started_title"),
                                t("ai.ollama_winget_started_msg"),
                                parent=win,
                            )
                        except Exception:
                            webbrowser.open(meta["action_url"])
                    elif ans is False:
                        webbrowser.open(meta["action_url"])
                    return
                webbrowser.open(meta["action_url"])
                return

            if local_only_now:
                messagebox.showwarning(
                    t("ai.get_key_local_only_title"),
                    t("ai.preset_local_only_msg"),
                    parent=win,
                )
                return
            webbrowser.open(meta["action_url"])

        preset_cb.bind("<<ComboboxSelected>>", _on_preset_selected)
        preset_action_btn.configure(command=_trigger_preset_action)
        _update_preset_ui(init_preset_id)

        url_row = ttk.Frame(oai_frame)
        url_row.pack(fill="x", padx=10, pady=(2, 3))
        ttk.Label(url_row, text="Base URL：", width=10).pack(side="left")
        oai_url_entry = ttk.Entry(url_row, textvariable=base_url_var, width=36)
        oai_url_entry.pack(side="left", fill="x", expand=True)
        detect_btn = ttk.Button(url_row, text="偵測可用模型")
        detect_btn.pack(side="left", padx=(6, 0))
        key_row = ttk.Frame(oai_frame)
        key_row.pack(fill="x", padx=10, pady=(2, 6))
        ttk.Label(key_row, text="API Key：", width=10).pack(side="left")
        oai_key_entry = ttk.Entry(key_row, textvariable=oai_key_var, show="*", width=48)
        oai_key_entry.pack(side="left", fill="x", expand=True)
        oai_model_row = ttk.Frame(oai_frame)
        oai_model_row.pack(fill="x", padx=10, pady=(0, 6))
        ttk.Label(oai_model_row, text=t("ai.settings_model")).pack(side="left")
        oai_model_cb = ttk.Combobox(oai_model_row, textvariable=model_var, state="readonly", width=38)
        oai_model_cb.pack(side="left", fill="x", expand=True, padx=(6, 0))
        model_cbs.append(oai_model_cb)

        def _detect_models() -> None:
            url_now = base_url_var.get().strip() or DEFAULT_OPENAI_BASE_URL
            if self._is_cloud_llm_blocked(LLM_PROVIDER_OPENAI, url_now):
                messagebox.showwarning(
                    tr_log("🔒 僅本機模式已攔截雲端連線"),
                    tr_log(f"目前已勾選「🔒 僅本機模式」，已攔截連線至遠端端點：{url_now}\n\n"
                    "僅允許連線本機 Ollama / LM Studio（localhost / 127.0.0.1 / [::1]），"
                    "或請先取消勾選頂部「🔒 僅本機模式」。"),
                    parent=win,
                )
                return
            key_now = oai_key_var.get().strip()
            detect_btn.configure(state="disabled", text=tr_text("偵測中..."))

            def _worker() -> None:
                try:
                    models = fetch_openai_compat_models(url_now, api_key=key_now)

                    def _on_ok() -> None:
                        if not win.winfo_exists():
                            return
                        candidate_models[LLM_PROVIDER_OPENAI] = list(models)
                        prov_var.set(LLM_PROVIDER_OPENAI)
                        base_url_var.set(url_now)
                        for combo in model_cbs:
                            combo.configure(values=models)
                        model_var.set(models[0])
                        _mark_dirty()
                        if not dirty[0]:
                            dirty[0] = True
                            if save_btn_ref and save_btn_ref[0].winfo_exists():
                                save_btn_ref[0].configure(state="normal")
                        self.log(tr_log(f"[AI 設定] 已從 {url_now} 篩選 {len(models)} 個高速模型（依序備援）：{', '.join(models[:6])}{'...' if len(models) > 6 else ''}"))
                        detect_btn.configure(state="normal", text=tr_text("偵測可用模型"))
                        preview = "\n".join(f"{i}. {m}" for i, m in enumerate(models[:8], start=1))
                        more = f"\n…等共 {len(models)} 個模型" if len(models) > 8 else ""
                        messagebox.showinfo(
                            tr_log("偵測成功（已依速度排序並設為自動備援順序）"),
                            tr_log(f"已自動篩選高速對話模型並填入下拉選單（呼叫失敗或過慢時將依序自動切換下一個）：\n\n{preview}{more}") + "\n\n" + t("ai.models_detected_save_hint"),
                            parent=win,
                        )

                    self.after(0, _on_ok)
                except Exception as exc:
                    err_msg = str(exc)

                    def _on_err() -> None:
                        self.log(tr_log(f"[AI 設定] 偵測可用模型失敗：{err_msg}"))
                        if win.winfo_exists():
                            detect_btn.configure(state="normal", text=tr_text("偵測可用模型"))
                            messagebox.showwarning(
                                tr_log("偵測失敗"),
                                tr_log(f"{err_msg}\n\n請確認：\n1. 本機 Ollama / LM Studio 已啟動\n2. Base URL 正確（例：http://localhost:11434/v1）\n3. 雲端端點已填入正確 API Key"),
                                parent=win,
                            )

                    self.after(0, _on_err)

            self._run_in_thread(_worker)

        detect_btn.configure(command=_detect_models)

        note_lbl = ttk.Label(
            content,
            text="註：所有 API Key 皆安全存於 Windows 使用者環境變數，專案資料夾與 config.json 絕不留存明文金鑰。",
            foreground="#555",
            font=("Microsoft JhengHei UI", 8),
        )
        note_lbl.pack(anchor="w", padx=14, pady=(2, 4))

        def _sync_provider_section_states(*_args: Any) -> None:
            is_gemini = (prov_var.get().strip() or LLM_PROVIDER_GEMINI) != LLM_PROVIDER_OPENAI
            if is_gemini:
                oai_frame.pack_forget()
                if not gem_frame.winfo_ismapped():
                    gem_frame.pack(before=note_lbl, fill="x", padx=14, pady=4)
            else:
                gem_frame.pack_forget()
                if not oai_frame.winfo_ismapped():
                    oai_frame.pack(before=note_lbl, fill="x", padx=14, pady=4)
            try:
                win.update_idletasks()
                _canvas.configure(scrollregion=_canvas.bbox("all"))
            except tk.TclError:
                pass

        test_status_var = tk.StringVar(value="")
        ttk.Label(
            content,
            textvariable=test_status_var,
            wraplength=560,
            justify="left",
            font=("Microsoft JhengHei UI", 8),
        ).pack(anchor="w", padx=14, pady=(0, 4))

        btn_row = ttk.Frame(win)
        btn_row.pack(side="bottom", fill="x", padx=14, pady=(6, 10))

        testing_conn = [False]
        test_conn_btn = ttk.Button(btn_row, text=t("ai.test_connection_btn"))
        test_conn_btn.pack(side="left")

        def _test_connection() -> None:
            if testing_conn[0]:
                return
            testing_conn[0] = True
            cur_prov = prov_var.get().strip() or LLM_PROVIDER_GEMINI
            cur_url = base_url_var.get().strip() or DEFAULT_OPENAI_BASE_URL
            cur_key = (
                oai_key_var.get().strip()
                if cur_prov == LLM_PROVIDER_OPENAI
                else gem_key_var.get().strip()
            )
            cur_model = model_var.get().strip()
            local_only_now = bool(self.local_only_privacy_var.get()) or is_local_only_privacy_enabled()
            test_conn_btn.configure(state="disabled", text=t("ai.test_connection_running"))
            test_status_var.set(t("ai.test_connection_running"))

            def _worker() -> None:
                res = test_llm_connection(
                    cur_prov,
                    api_key=cur_key,
                    base_url=cur_url,
                    model_name=cur_model,
                    local_only=local_only_now,
                    timeout_sec=10.0,
                )

                def _done() -> None:
                    testing_conn[0] = False
                    if not win.winfo_exists():
                        return
                    test_conn_btn.configure(state="normal", text=t("ai.test_connection_btn"))
                    msg = str(res.get("message") or "")
                    test_status_var.set(msg)
                    if res.get("ok"):
                        self.log(tr_log(f"[AI 設定] 連線測試成功：{msg}"))
                        messagebox.showinfo(t("ai.test_connection_ok_title"), msg, parent=win)
                    else:
                        self.log(tr_log(f"[AI 設定] 連線測試失敗（{res.get('category', '')}）：{msg}"))
                        messagebox.showwarning(t("ai.test_connection_fail_title"), msg, parent=win)

                try:
                    self.after(0, _done)
                except (tk.TclError, RuntimeError):
                    pass

            self._run_in_thread(_worker)

        test_conn_btn.configure(command=_test_connection)

        def _close() -> None:
            if win.winfo_exists():
                win.destroy()

        def _save() -> None:
            new_prov = prov_var.get().strip() or LLM_PROVIDER_GEMINI
            new_url = base_url_var.get().strip() or DEFAULT_OPENAI_BASE_URL
            old_prov = self.llm_provider_var.get().strip() or LLM_PROVIDER_GEMINI
            try:
                loc_gem = save_gemini_api_key(gem_key_var.get().strip())
                save_openai_api_key(oai_key_var.get().strip())
                self._discovered_gemini_models = list(candidate_models[LLM_PROVIDER_GEMINI])
                self._discovered_openai_models = list(candidate_models[LLM_PROVIDER_OPENAI])
                self.llm_provider_var.set(new_prov)
                self.llm_base_url_var.set(new_url)
                self._refresh_model_choices()
                if new_prov != old_prov:
                    # 切換引擎時，若目前模型不在該引擎建議清單中則帶入預設模型
                    oai_list = self._discovered_openai_models if self._discovered_openai_models else OPENAI_MODEL_CHOICES
                    gem_list = self._discovered_gemini_models if self._discovered_gemini_models else GEMINI_MODEL_CHOICES
                    if new_prov == LLM_PROVIDER_OPENAI and self.model_var.get().strip() in gem_list:
                        self.model_var.set(oai_list[0])
                    elif new_prov == LLM_PROVIDER_GEMINI and self.model_var.get().strip() not in gem_list:
                        self.model_var.set(gem_list[0])
                self.model_var.set(model_var.get().strip())
                self._save_config()
                engine_label = f"OpenAI 相容 ({new_url})" if new_prov == LLM_PROVIDER_OPENAI else f"Gemini ({loc_gem})"
                self.log(tr_log(f"[AI 設定] 已更新後端為：{engine_label}，金鑰已同步存入 Windows 使用者環境變數。"))
                if hasattr(self, "status_var"):
                    self.status_var.set(tr_log(f"✓ AI 後端設定已生效：{engine_label}"))
                dirty[0] = False
                _close()
                return True
            except Exception as exc:
                messagebox.showerror(tr_log("儲存失敗"), tr_log(f"儲存設定失敗：{exc}"), parent=win)
                return False

        def _request_close() -> None:
            if not dirty[0]:
                _close()
                return
            from ui_theme import ask_unsaved_changes_three_way

            answer = ask_unsaved_changes_three_way(
                win,
                title=t("ai.settings_unsaved_title"),
                message=t("ai.settings_unsaved_message"),
            )
            if answer is True:
                _save()
            elif answer is False:
                _close()

        save_btn = ttk.Button(btn_row, text=t("ai.settings_save_apply_btn"), command=_save, style="Primary.TButton", state="disabled")
        save_btn_ref.append(save_btn)
        save_btn.pack(side="right", padx=(6, 0))
        ttk.Button(btn_row, text="取消", command=_request_close).pack(side="right")
        scroll_outer.pack(fill="both", expand=True)
        prov_var.trace_add("write", _mark_dirty)
        base_url_var.trace_add("write", _mark_dirty)
        gem_key_var.trace_add("write", _mark_dirty)
        oai_key_var.trace_add("write", _mark_dirty)
        model_var.trace_add("write", _mark_dirty)
        original[0] = _capture_ai_snapshot()
        _mark_dirty()
        for combo in model_cbs:
            combo.configure(values=_models_for(prov_var.get()))
        prov_var.trace_add("write", _refresh_candidate_models)
        prov_var.trace_add("write", _sync_provider_section_states)
        base_url_var.trace_add("write", _on_base_url_changed)
        _sync_provider_section_states()
        win._ai_dialog_refs = {
            "prov_var": prov_var,
            "base_url_var": base_url_var,
            "gem_key_var": gem_key_var,
            "oai_key_var": oai_key_var,
            "gem_frame": gem_frame,
            "oai_frame": oai_frame,
            "preset_var": preset_var,
            "preset_action_btn": preset_action_btn,
            "apply_preset": _apply_preset_by_id,
            "trigger_preset_action": _trigger_preset_action,
            "dirty": dirty,
            "save_btn": save_btn,
        }
        win.protocol("WM_DELETE_WINDOW", _request_close)
        win.bind("<Escape>", lambda _e: _request_close())
        win.update_idletasks()
        _canvas.configure(width=690, height=min(420, max(260, content.winfo_reqheight() + 8)))
        self._fit_dialog_to_content(win, min_w=500, max_w=720, min_h=300, max_h=760)

    def _get_selected_browser(self, params_override: Optional[dict[str, Any]] = None) -> str:
        """取得目前選擇的瀏覽器登入模式（cdp_chrome / cdp_edge / firefox / 空字串）"""
        if params_override is not None and "browser" in params_override:
            return str(params_override["browser"] or "").strip()
        label = to_canonical_zh(self.cookies_browser_var.get().strip())
        return YT_LOGIN_LABEL_TO_BROWSER.get(label, "")

    def _update_cdp_login_btn_state(self) -> None:
        if hasattr(self, "cdp_login_btn"):
            state = "normal" if is_cdp_browser_mode(self._get_selected_browser()) else "disabled"
            self.cdp_login_btn.configure(state=state)

    def _on_browser_mode_changed(self, _event: object = None) -> None:
        self._update_cdp_login_btn_state()
        self._save_config()

    def run_open_cdp_login(self) -> None:
        """開啟專屬 Chrome / Edge 獨立登入視窗（不影響主瀏覽器、免裝 Firefox）"""
        browser = self._get_selected_browser()
        if not is_cdp_browser_mode(browser):
            messagebox.showinfo(tr_log("提示"), tr_log("目前選擇的瀏覽器模式不需要獨立登入視窗，請直接在該瀏覽器登入即可。"))
            return
        prefer = "edge" if "edge" in browser else "chrome"
        try:
            label, profile_dir = launch_cdp_login_browser(prefer=prefer)
            self.log(tr_log(f"[{label} 專屬登入] 已開啟獨立登入視窗（設定檔位於 {profile_dir}，不留存於專案資料夾）。"))

            # 使用置頂提示視窗並延遲再次抬升，確保不會被剛跳出來的 Chrome / Edge 視窗蓋住
            tip = tk.Toplevel(self)
            tip.title(tr_text(f"已開啟 {label} 專屬登入視窗"))
            tip.transient(self)
            tip.attributes("-topmost", True)
            msg = (
                f"已在獨立視窗開啟 {label}！\n\n"
                "請在該視窗中登入需要下載權限的平台：\n"
                "• YouTube（會限／私人影片／頻道）\n"
                "• B 站 Bilibili / 圖奇 Twitch\n"
                "• FB / X / IG / Threads / 微博 / 抖音\n\n"
                "登入一次就會自動記住（下次不需重登），\n"
                "登入完成後可直接按「測試登入」確認，視窗可關閉或保留皆可。"
            )
            ttk.Button(tip, text="我知道了", width=12, command=tip.destroy).pack(side="bottom", pady=(4, 12))
            ttk.Label(tip, text=msg, justify="left", wraplength=435).pack(side="top", anchor="w", padx=16, pady=(14, 8))
            self._fit_dialog_to_content(tip, min_w=470, min_h=220)

            def _keep_on_top() -> None:
                if tip.winfo_exists():
                    tip.attributes("-topmost", True)
                    tip.lift()
                    tip.focus_force()

            _keep_on_top()
            self.after(700, _keep_on_top)
        except Exception as exc:
            self.log(tr_log(f"[錯誤] 無法開啟專屬瀏覽器登入視窗：{exc}"))
            messagebox.showerror(tr_log("開啟失敗"), str(exc))

    def run_test_yt_login(self) -> None:
        """在背景測試目前選擇的瀏覽器三平台登入狀態（YouTube / B站 / 圖奇）"""
        browser = self._get_selected_browser()
        if not browser:
            messagebox.showinfo(
                tr_log("瀏覽器登入狀態"),
                tr_log("目前設定為「不使用登入」，僅能下載公開或不公開影片。\n"
                "若要下載 YT 會限、B站高畫質或 Twitch 訂閱 VOD，請先選擇瀏覽器（推薦 Firefox）。"),
            )
            return

        def _worker() -> None:
            self.log(tr_log(f"[瀏覽器登入] 正在檢查 {browser} 的三平台登入狀態..."))
            ok, msg = test_browser_yt_login(browser)
            self.log(tr_log(f"[瀏覽器登入] {'檢測完成' if ok else '未偵測到登入'}：\n{msg}"))
            if ok:
                self.after(0, lambda: messagebox.showinfo(tr_log("瀏覽器登入狀態"), msg))
            else:
                self.after(0, lambda: messagebox.showwarning(tr_log("瀏覽器登入測試"), msg))

        self._run_in_thread(_worker)

    def _ensure_disk_space(
        self,
        target_dir: Path,
        required_bytes: int,
        action_label: str,
        parent: Optional[tk.Misc] = None,
        show_dialog: bool = True,
    ) -> bool:
        """在下載或寫入／更改 Clip 前檢查目標磁碟剩餘空間，不足時跳出警示並中止動作"""
        try:
            ok, free_bytes, needed_bytes = check_disk_space(target_dir, required_bytes)
        except Exception as exc:
            self.log(tr_log(f"[警告] 檢查目標磁碟空間失敗（{target_dir}）：{exc}，將略過空間檢查繼續執行。"))
            return True
        if ok:
            return True

        drive_label = str(target_dir.resolve().drive or target_dir.resolve())
        msg = (
            f"儲存位置磁碟空間不足，已中止「{action_label}」！\n\n"
            f"目標位置：{target_dir}\n"
            f"磁碟機：{drive_label}\n"
            f"預估需要空間：{format_bytes_human(needed_bytes)}（含安全緩衝）\n"
            f"目前剩餘空間：{format_bytes_human(free_bytes)}\n\n"
            "請先清理磁碟空間或更換「儲存位置」後再重試。"
        )
        self.log(tr_log(f"[空間不足] {action_label} 已中止：需要 {format_bytes_human(needed_bytes)}，目前僅剩 {format_bytes_human(free_bytes)}（{target_dir}）。"))
        self.set_progress(0.0, tr_log("磁碟空間不足，已中止"))

        if not show_dialog:
            return False

        if threading.current_thread() is threading.main_thread():
            messagebox.showerror(tr_log("磁碟空間不足"), msg, parent=parent or self)
        else:
            done_evt = threading.Event()
            def _alert() -> None:
                messagebox.showerror(tr_log("磁碟空間不足"), msg, parent=parent or self)
                done_evt.set()
            self.after(0, _alert)
            done_evt.wait()
        return False

    def _ask_confirm_new_download(
        self,
        meta: dict[str, Any],
        target_dir: Path,
        allow_video_only: bool = True,
        allow_rename: bool = False,
        is_media: bool = False,
        allow_back: bool = False,
        split_preview_lines: Optional[List[str]] = None,
    ) -> tuple[str, str]:
        """下載前顯示來源資訊、預估大小與剩餘空間（可選直接修改存檔檔名），回傳 (action, custom_stem)"""
        if self.skip_download_confirm_var.get():
            return "full", ""
        result_holder: List[str] = ["cancel", ""]
        done_evt = threading.Event()
        title = str(meta.get("title") or "未命名檔案")
        uploader = str(meta.get("uploader") or "（未知）")
        dur_sec = int(meta.get("duration_sec") or 0)
        fs_bytes = int(meta.get("filesize_bytes") or 0)
        dur_str = format_seconds(dur_sec) if dur_sec > 0 else "（未知）"
        exp_folder = str(meta.get("expected_folder") or "")
        exp_file = str(meta.get("expected_filename") or "")
        default_stem = sanitize_download_title(exp_folder or title)[:60]
        unknown_size = (not is_media) and dur_sec <= 0 and fs_bytes <= 0
        est_bytes = (
            max(5 * 1024 * 1024, fs_bytes)
            if is_media
            else (0 if unknown_size else estimate_vod_download_bytes(duration_sec=dur_sec, filesize_bytes=fs_bytes, video_only=False))
        )
        try:
            _, free_bytes, _ = check_disk_space(target_dir, est_bytes)
            if is_media:
                space_line = f"磁碟剩餘：{format_bytes_human(free_bytes)}"
            elif unknown_size:
                space_line = f"預估大小：依實際來源而定　｜　磁碟剩餘：{format_bytes_human(free_bytes)}"
            else:
                space_line = f"預估大小：約 {format_bytes_human(est_bytes)}　｜　磁碟剩餘：{format_bytes_human(free_bytes)}"
        except Exception:
            space_line = "" if (is_media or unknown_size) else f"預估大小：約 {format_bytes_human(est_bytes)}"

        def _show() -> tk.Toplevel:
            win = tk.Toplevel(self)
            win.title(tr_text("確認下載來源與檔名" if allow_rename else "確認下載直播檔名"))
            win.transient(self)
            win.grab_set()
            win.attributes("-topmost", True)

            def _short(s: str, n: int = 96) -> str:
                return s if len(s) <= n else (s[:38] + " ... " + s[-(n - 43):])

            if split_preview_lines:
                preview_txt = "\n".join(_short(ln, 92) for ln in split_preview_lines[:6])
                if len(split_preview_lines) > 6:
                    preview_txt += f"\n  ...（共 {len(split_preview_lines)} 段）"
                msg = (
                    f"即將依規則分開下載 {len(split_preview_lines)} 個分段至 {_short(str(target_dir), 72)}：\n\n"
                    f"{preview_txt}\n\n"
                    "如需修改基準檔名請於下方調整，不改則直接按確認下載："
                )
            elif is_media:
                msg = (
                    "即將下載以下圖片 / GIF 至目標資料夾，請確認來源：\n\n"
                    f"來源網址：{_short(str(title), 92)}\n"
                    f"來源網站：{uploader}\n"
                    f"儲存資料夾：{_short(str(target_dir), 86)}\n"
                    f"{space_line}"
                )
            else:
                raw_path = str(target_dir) if allow_rename else f"downloads/{exp_folder}/{exp_file}"
                path_line = f"儲存資料夾：{_short(raw_path, 86)}" if allow_rename else f"預計存檔：{_short(raw_path, 92)}"
                msg = (
                    "即將下載以下素材，請確認是否為正確來源：\n\n"
                    f"標題：{_short(str(title), 88)}\n"
                    f"頻道：{uploader}　｜　長度：{dur_str}\n"
                    f"{path_line}\n"
                    f"{space_line}"
                )

            btn_row = ttk.Frame(win)
            btn_row.pack(side="bottom", fill="x", padx=16, pady=(6, 12))

            dont_ask_var = tk.BooleanVar(value=False)
            ttk.Checkbutton(
                win,
                text="以後不顯示此視窗",
                variable=dont_ask_var,
            ).pack(side="bottom", anchor="w", padx=16, pady=(0, 4))

            name_var = tk.StringVar(value=default_stem)
            if allow_rename:
                name_row = ttk.Frame(win)
                name_row.pack(side="bottom", fill="x", padx=16, pady=(2, 8))
                ttk.Label(name_row, text="存檔檔名（可改）：").pack(side="left")
                name_ent = ttk.Entry(name_row, textvariable=name_var, width=44)
                name_ent.pack(side="left", fill="x", expand=True, padx=(4, 6))
                ttk.Label(name_row, text="（不改則照原檔名）", foreground="#555").pack(side="left")
                name_ent.focus_set()

            ttk.Label(win, text=msg, justify="left", wraplength=565).pack(side="top", anchor="w", padx=16, pady=(14, 8))

            def _choose(val: str) -> None:
                result_holder[0] = val
                entered = name_var.get().strip()
                result_holder[1] = entered if (allow_rename and entered and entered != default_stem) else ""
                if val in ("full", "video_only") and dont_ask_var.get():
                    self.skip_download_confirm_var.set(True)
                    self._save_config()
                    self.log(tr_log("[系統設定] 已勾選略過下載前確認檔名（隨時可於右上「⚙ 系統設定」恢復顯示）。"))
                win.destroy()
                done_evt.set()

            win.protocol("WM_DELETE_WINDOW", lambda: _choose("cancel"))
            ok_txt = "✓ 確認下載" if allow_rename else "✓ 確認下載（影片＋彈幕）"
            ttk.Button(btn_row, text=ok_txt, command=lambda: _choose("full")).pack(side="left", padx=(0, 8))
            if allow_video_only:
                ttk.Button(btn_row, text="僅下載影片", command=lambda: _choose("video_only")).pack(side="left", padx=(0, 8))
            if allow_back:
                ttk.Button(btn_row, text="← 返回上一步", command=lambda: _choose("back")).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="取消", command=lambda: _choose("cancel")).pack(side="right")
            self._fit_dialog_to_content(win, min_w=590, max_w=720, min_h=260, max_h=540)
            return win

        if threading.current_thread() is threading.main_thread():
            dlg = _show()
            self.wait_window(dlg)
        else:
            self.after(0, _show)
            done_evt.wait()
        return result_holder[0], result_holder[1]

    def _ask_existing_download_mode(
        self,
        existing: dict[str, Any],
        patched_note: str = "",
        missing_labels: Sequence[str] = (),
    ) -> str:
        """下載前偵測到本機已有同網址檔案時跳出詢問：'reuse' | 'cancel'（先問再補載，長檔名不擠壓按鈕）"""
        result_holder = ["cancel"]
        done_evt = threading.Event()
        folder_name = str(existing.get("folder_name") or "")
        video_path = existing.get("video")
        has_chat = bool(existing.get("chat"))
        miss_list = [str(x) for x in missing_labels if str(x).strip()]

        def _short_path(val: Any, max_len: int = 90) -> str:
            s = str(val or "").strip()
            if not s:
                return "（無）"
            if len(s) <= max_len:
                return s
            return s[:38] + " ... " + s[-(max_len - 43):]

        # 即時檢查目標切片資料夾目前實際存在的實體 .mp4 數量（刪掉就顯示 0，不再誤提示有舊切片）
        existing_clip_cnt = 0
        if folder_name:
            try:
                base_out = Path(self.out_dir_var.get().strip() or (Path(__file__).resolve().parent / "clips"))
                c_mp4s, _, _ = scan_existing_clips(base_out / folder_name)
                existing_clip_cnt = len(c_mp4s)
            except Exception:
                existing_clip_cnt = 0

        def _show() -> tk.Toplevel:
            win = tk.Toplevel(self)
            win.title(tr_text("偵測到已下載過的影片"))
            win.minsize(520, 210)
            win.transient(self)
            win.grab_set()

            batch_hint = "\n（批次排程中：本次選擇將自動套用於後續所有重複下載的網址）" if self._batch_running else ""
            if miss_list:
                status_line = f"\n⚠️ 目前缺少：{'、'.join(miss_list)}（點選載入後才會自動補下載）\n"
                ok_btn_txt = f"載入並補齊{'、'.join(miss_list)}"
            elif patched_note:
                status_line = f"\n✅ {patched_note}\n"
                ok_btn_txt = "載入本機檔案"
            else:
                status_line = "\n"
                ok_btn_txt = "載入本機檔案"

            if existing_clip_cnt > 0:
                clip_line = f"已切精華：{existing_clip_cnt} 支（載入時將一併匯入清單）\n\n"
                ask_line = f"請問要直接載入本機原片與這 {existing_clip_cnt} 支既有切片，還是取消？{batch_hint}"
            else:
                clip_line = "已切精華：無（資料夾中目前無既有切片）\n\n"
                ask_line = f"請問要直接載入本機原片重新分析，還是取消？{batch_hint}"

            msg = (
                f"這支網址先前已經下載過了！{status_line}"
                f"資料夾：{_short_path(folder_name, 72)}\n"
                f"影片：{_short_path(video_path, 96)}\n"
                f"彈幕：{'已存在' if has_chat else '無（將自動使用音軌突波備援）'}\n"
                f"{clip_line}"
                f"{ask_line}"
            )

            # 按鈕列固定在視窗最底部，絕不被上方長檔名擠出畫面
            btn_row = ttk.Frame(win)
            btn_row.pack(side="bottom", fill="x", padx=16, pady=(6, 12))

            body = ttk.Frame(win)
            body.pack(side="top", fill="both", expand=True, padx=16, pady=(12, 6))
            ttk.Label(body, text=msg, justify="left", wraplength=500).pack(anchor="w", fill="x")

            def _choose(val: str) -> None:
                result_holder[0] = val
                win.destroy()
                done_evt.set()

            win.protocol("WM_DELETE_WINDOW", lambda: _choose("cancel"))
            ttk.Button(btn_row, text=ok_btn_txt, command=lambda: _choose("reuse")).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="取消", command=lambda: _choose("cancel")).pack(side="right")

            self._fit_dialog_to_content(win, min_w=500, max_w=700, min_h=220, max_h=680)
            return win

        if threading.current_thread() is threading.main_thread():
            dlg = _show()
            self.wait_window(dlg)
        else:
            self.after(0, _show)
            done_evt.wait()
        return result_holder[0]

    def _open_local_file(self, fpath: Path) -> None:
        """以系統預設應用程式開啟本機已存在的檔案（支援從背景執行緒呼叫）"""
        def _do() -> None:
            try:
                if os.name == "nt":
                    os.startfile(str(fpath.resolve()))  # type: ignore[attr-defined]
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(fpath.resolve())])
                else:
                    subprocess.Popen(["xdg-open", str(fpath.resolve())])
            except Exception as exc:
                messagebox.showerror(tr_log("開啟失敗"), str(exc))

        if threading.current_thread() is threading.main_thread():
            _do()
        else:
            self.after(0, _do)

    def _rename_existing_file(
        self,
        existing_path: Path,
        new_stem: str,
        tab: str,
        log_fn: Optional[Callable[[str], None]] = None,
    ) -> Optional[Path]:
        """直接將本機已存在檔案重新命名（免重新下載），並同步更新歷史紀錄與網址對照"""
        new_path = existing_path.with_name(f"{new_stem}{existing_path.suffix}")
        try:
            old_norm = str(existing_path.resolve()).lower()
            existing_path.rename(new_path)
            new_norm = str(new_path.resolve()).lower()
            saved_url = self._url_map_by_path.pop(old_norm, "")
            if saved_url:
                self._url_map_by_path[new_norm] = saved_url
            self.after(0, lambda: (self._sync_folder_history(tab, force=True), self._save_download_history()))
            if log_fn:
                log_fn(tr_log(f"[已修改檔名（免重下）] {existing_path.name} → {new_path.name}"))
            return new_path
        except PermissionError as exc:
            msg = f"檔案可能正被播放器或其他程式開啟中，請先關閉該視窗後再試。\n({exc})"
            if log_fn:
                log_fn(tr_log(f"[改名失敗（檔案使用中）] {existing_path.name}：{exc}"))
            self.after(0, lambda m=msg: messagebox.showerror(tr_log("修改檔名失敗（檔案使用中）"), m))
            return None
        except Exception as exc:
            if log_fn:
                log_fn(tr_log(f"[改名失敗] {existing_path.name}：{exc}"))
            self.after(0, lambda e=str(exc): messagebox.showerror(tr_log("修改檔名失敗"), e))
            return None

    def _handle_existing_file_action(
        self,
        existing_path: Path,
        out_dir: Path,
        ext_lbl: str,
        tab: str,
        log_fn: Callable[[str], None],
    ) -> str:
        """統一處理重複檔案的四種動作（open / rename / skip / cancel），回傳實際執行的動作名稱"""
        dup_act, new_stem = self._ask_existing_file_mode(existing_path, out_dir, ext_lbl)
        if dup_act == "open":
            self._open_local_file(existing_path)
            log_fn(tr_log(f"[已下載過] 已直接打開既有檔案：{existing_path}"))
            return "open"
        if dup_act == "rename" and new_stem:
            self._rename_existing_file(existing_path, new_stem, tab=tab, log_fn=log_fn)
            return "rename"
        if dup_act == "skip":
            log_fn(tr_log(f"[已跳過] 檔案已存在，略過此項：{existing_path.name}"))
            return "skip"
        log_fn(tr_log(f"[取消] 檔案已存在，使用者取消操作：{existing_path.name}"))
        return "cancel"

    def _ask_existing_file_mode(
        self,
        existing_path: Path,
        target_dir: Path,
        ext_lbl: str = "",
    ) -> tuple[str, str]:
        """
        偵測到目標資料夾已有相同檔名與格式的檔案時跳出詢問（風格同直播已下載提示）：
        回傳 ('open', '') | ('rename', new_stem) | ('cancel', '')
        """
        result_holder: List[str] = ["cancel", ""]
        done_evt = threading.Event()
        eff_ext = ext_lbl or existing_path.suffix
        suggested = suggest_non_colliding_stem(target_dir, existing_path.stem, eff_ext)
        try:
            size_str = format_bytes_human(existing_path.stat().st_size)
        except Exception:
            size_str = "（未知）"

        def _show() -> tk.Toplevel:
            win = tk.Toplevel(self)
            win.title(tr_text("偵測到已下載過的檔案"))
            win.minsize(560, 240)
            win.transient(self)
            win.grab_set()
            win.attributes("-topmost", True)

            def _short(s: str, n: int) -> str:
                return s if len(s) <= n else (s[:34] + " ... " + s[-(n - 39):])

            msg = (
                "這個檔案先前已經下載過了！\n\n"
                f"檔案名稱：{_short(existing_path.name, 78)}\n"
                f"檔案位置：{_short(str(existing_path), 96)}\n"
                f"檔案大小：{size_str}\n\n"
                "請問要直接打開檔案，還是直接修改既有檔名（不需重新下載）？"
            )

            btn_row = ttk.Frame(win)
            btn_row.pack(side="bottom", fill="x", padx=16, pady=(6, 12))

            rename_row = ttk.Frame(win)
            rename_row.pack(side="bottom", fill="x", padx=16, pady=(2, 8))
            ttk.Label(rename_row, text="修改新檔名：").pack(side="left")
            new_name_var = tk.StringVar(value=suggested)
            ent = ttk.Entry(rename_row, textvariable=new_name_var, width=40)
            ent.pack(side="left", fill="x", expand=True, padx=(4, 6))
            if eff_ext:
                ttk.Label(rename_row, text=f"({eff_ext})", foreground="#555").pack(side="left")
            ent.focus_set()

            body = ttk.Frame(win)
            body.pack(side="top", fill="both", expand=True, padx=16, pady=(12, 6))
            ttk.Label(body, text=msg, justify="left", wraplength=525).pack(anchor="w", fill="x")

            def _choose_open() -> None:
                result_holder[0] = "open"
                result_holder[1] = ""
                win.destroy()
                done_evt.set()

            def _choose_rename() -> None:
                raw_new = sanitize_download_title(new_name_var.get().strip())[:76]
                if not raw_new:
                    messagebox.showwarning(tr_log("檔名不可為空"), tr_log("請輸入有效的新檔名！"), parent=win)
                    return
                if eff_ext and find_existing_generic_file(target_dir, raw_new, eff_ext) is not None:
                    messagebox.showwarning(
                        tr_log("檔名仍重複"),
                        tr_log(f"資料夾中已存在同名同格式檔案「{raw_new}{eff_ext}」，請改用其他檔名！"),
                        parent=win,
                    )
                    return
                result_holder[0] = "rename"
                result_holder[1] = raw_new
                win.destroy()
                done_evt.set()

            def _choose_skip() -> None:
                result_holder[0] = "skip"
                result_holder[1] = ""
                win.destroy()
                done_evt.set()

            def _choose_cancel() -> None:
                result_holder[0] = "cancel"
                result_holder[1] = ""
                win.destroy()
                done_evt.set()

            win.protocol("WM_DELETE_WINDOW", _choose_cancel)
            ttk.Button(btn_row, text="📂 打開檔案", command=_choose_open).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="✏️ 修改檔名（免重下）", command=_choose_rename).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="⏭️ 跳過", command=_choose_skip).pack(side="left", padx=(0, 8))
            ttk.Button(btn_row, text="取消", command=_choose_cancel).pack(side="right")
            self._fit_dialog_to_content(win, min_w=520, max_w=720, min_h=250, max_h=680)
            return win

        if threading.current_thread() is threading.main_thread():
            dlg = _show()
            self.wait_window(dlg)
        else:
            self.after(0, _show)
            done_evt.wait()
        return result_holder[0], result_holder[1]

    # --- Step 0: 網址下載並自動載入 ---
    def _snapshot_pipeline_params(self) -> dict[str, Any]:
        """於主執行緒一次快照三大核心管線所需的所有 Tkinter 變數為純 Python 字典，防止背景執行緒偷讀 Tk 變數。"""
        return {
            "chat_path": self.chat_var.get().strip(),
            "video_path": self.video_var.get().strip(),
            "subtitle_path": self.sub_var.get().strip(),
            "vod_title": self.vod_title_var.get().strip(),
            "vod_url": str(getattr(self, "_current_vod_url", "") or self.url_var.get().strip()).strip(),
            "vod_folder": str(getattr(self, "_current_vod_folder", "") or "").strip(),
            "vod_uploader": str(getattr(self, "_current_vod_uploader", "") or "").strip(),
            "clips_base_dir": self.out_dir_var.get().strip() or str(Path(__file__).resolve().parent / "clips"),
            "multiplier": _safe_get_tk_float(self.multiplier_var, 2.5, min_val=0.1),
            "top_k": _safe_get_tk_int(self.top_k_var, 8, min_val=1),
            "merge_gap": _safe_get_tk_int(self.merge_gap_var, 90, min_val=0),
            "before_sec": _safe_get_tk_int(self.before_sec_var, 210, min_val=0),
            "after_sec": _safe_get_tk_int(self.after_sec_var, 45, min_val=0),
            "offset": _safe_get_tk_float(self.offset_var, 0.0),
            "padding": _safe_get_tk_float(self.padding_var, 3.0, min_val=0.0),
            "model_name": self.model_var.get().strip() or "gemini-3.5-flash-lite",
            "provider": self.llm_provider_var.get().strip() or LLM_PROVIDER_GEMINI,
            "base_url": self.llm_base_url_var.get().strip() or DEFAULT_OPENAI_BASE_URL,
            "asr_engine_label": self.tab1_asr_engine_lbl_var.get(),
            "whisper_device": getattr(self, "whisper_device_var", None).get() if getattr(self, "whisper_device_var", None) is not None else "auto",
            "srt_model": self.srt_model_var.get().strip() or "large-v3-turbo",
            "srt_lang_label": self.srt_lang_lbl_var.get(),
            "srt_ggml_cli": self.srt_ggml_cli_var.get().strip(),
            "srt_ggml_model": self.srt_ggml_model_var.get().strip(),
            "streamer_memory_enabled": bool(self.streamer_memory_enabled_var.get()),
            "ai_chunk_size": _safe_get_tk_int(self.ai_chunk_size_var, 5, min_val=1, max_val=30),
            "ai_timeout_sec": _safe_get_tk_int(self.ai_timeout_sec_var, 90, min_val=20, max_val=300),
            "glossary_ai_select": bool(self.glossary_ai_select_var.get()),
            "song_lyrics_fallback": bool(self.song_lyrics_fallback_var.get()),
            "local_only": bool(self.local_only_privacy_var.get()),
            "accurate_cut": bool(self.accurate_cut_var.get()) if hasattr(self, "accurate_cut_var") else False,
            "song_split_mode": to_canonical_zh(self.song_split_mode_var.get().strip()) if hasattr(self, "song_split_mode_var") else "",
            "browser": self._get_selected_browser(),
            "cloud_cut_mode": bool(self.cloud_cut_mode_var.get()),
            "live_from_start": bool(self.live_from_start_var.get()) if hasattr(self, "live_from_start_var") else False,
            "prefer_streamlink_twitch": bool(self.prefer_streamlink_twitch_var.get()) if hasattr(self, "prefer_streamlink_twitch_var") else True,
            "youtube_sponsorblock": bool(self.youtube_sponsorblock_var.get()) if hasattr(self, "youtube_sponsorblock_var") else False,
            "ui_language": get_language(),
        }

    def _refresh_pipeline_params_from_last_download(self, base_params: Mapping[str, Any]) -> dict[str, Any]:
        """下載完成後僅以純 Python 實例屬性更新快照中的素材路徑與中繼資料（不觸碰任何 Tk 變數）。"""
        updated = dict(base_params)
        updated["video_path"] = str(getattr(self, "_last_downloaded_video_path", "") or "").strip()
        updated["chat_path"] = str(getattr(self, "_last_downloaded_chat_path", "") or "").strip()
        updated["subtitle_path"] = str(getattr(self, "_last_downloaded_subtitle_path", "") or "").strip()
        updated["vod_title"] = str(getattr(self, "_last_downloaded_title", "") or "").strip()
        updated["vod_url"] = str(getattr(self, "_current_vod_url", "") or updated.get("vod_url") or "").strip()
        updated["vod_folder"] = str(getattr(self, "_current_vod_folder", "") or "").strip()
        updated["vod_uploader"] = str(getattr(self, "_current_vod_uploader", "") or "").strip()
        return updated

    def _get_current_vod_asset_dir(self, params_override: Optional[dict[str, Any]] = None) -> Path:
        """取得目前直播的素材資料夾，避免補抓音訊落在 downloads/ 根目錄。"""
        p = params_override or {}
        downloads_dir = Path(__file__).resolve().parent / "downloads"
        folder_name = (
            str(p["vod_folder"] or "").strip()
            if "vod_folder" in p
            else str(getattr(self, "_current_vod_folder", "") or "").strip()
        )
        if folder_name:
            asset_dir = downloads_dir / folder_name
        else:
            chat_val = str(p["chat_path"] or "").strip() if "chat_path" in p else self.chat_var.get().strip()
            video_val = str(p["video_path"] or "").strip() if "video_path" in p else self.video_var.get().strip()
            for value in (chat_val, video_val):
                if value:
                    candidate = Path(value)
                    if candidate.is_file():
                        return candidate.parent
            title = str(p["vod_title"] or "").strip() if "vod_title" in p else self.vod_title_var.get().strip()
            url = (
                str(p["vod_url"] or "").strip()
                if "vod_url" in p
                else str(getattr(self, "_current_vod_url", "") or self.url_var.get().strip())
            )
            folder_name = sanitize_download_title(title) or extract_video_id(url) or "vod"
            asset_dir = downloads_dir / folder_name
        asset_dir.mkdir(parents=True, exist_ok=True)
        return asset_dir

    def _download_assets_for_url(
        self,
        url: str,
        download_dir: Optional[Path] = None,
        use_progress: bool = True,
        tag: str = "",
        video_only: bool = False,
        allow_video_only_prompt: bool = True,
        start_sec: Optional[int] = None,
        end_sec: Optional[int] = None,
        skip_filename_confirm: bool = False,
        background: bool = False,
        browser_override: Optional[str] = None,
        cloud_cut_mode_override: Optional[bool] = None,
        live_from_start_override: Optional[bool] = None,
        prefer_streamlink_twitch_override: Optional[bool] = None,
        youtube_sponsorblock_override: Optional[bool] = None,
        progress_cb_override: Optional[Callable[[float, str], None]] = None,
    ) -> dict[str, Any]:
        """下載前先檢查是否已有同網址檔案（缺檔會先檢查空間再自動補齊）；新網址則確認檔名與磁碟空間後再下載"""
        eff_prog_cb = progress_cb_override if progress_cb_override is not None else (self.set_progress if use_progress else None)
        base_dir = download_dir or (Path(__file__).resolve().parent / "downloads")
        prefix_msg = f"[{tag}] " if tag else ""
        browser = browser_override if browser_override is not None else self._get_selected_browser()
        eff_video_only = bool(video_only)
        has_custom_range = (start_sec is not None) or (end_sec is not None)

        configured_cloud_cut = bool(self.cloud_cut_mode_var.get()) if cloud_cut_mode_override is None else bool(cloud_cut_mode_override)
        is_cloud_cut = configured_cloud_cut and (not eff_video_only)

        # 若使用者指定了「局部下載範圍」（如只抓中間 2 小時），直接下載該範圍新檔，不誤用整場原片
        existing = None if has_custom_range else find_existing_downloaded_vod(base_dir, url)
        if existing is not None:
            # 先判斷缺少哪些素材（免載完整直播檔模式下不補下載完整原始影片）
            need_patch_video = bool(existing.get("missing_video")) and (not is_cloud_cut)
            need_patch_chat = bool(existing.get("missing_chat")) and (not eff_video_only)
            miss_labels: List[str] = []
            if need_patch_video:
                miss_labels.append("原始影片")
            if need_patch_chat:
                miss_labels.append("彈幕檔")

            # 先通知並詢問使用者（互動模式下），確認要載入後才執行補下載，避免還沒問就白下載！
            if use_progress and background:
                choice = "reuse"
                self.log(tr_log(f"{prefix_msg}[背景自動套用] 偵測到既有下載素材，直接沿用並依設定補齊缺少檔案：{existing.get('folder_name')}"))
            elif use_progress:
                if self._batch_running and self._batch_dup_download_choice is not None:
                    choice = self._batch_dup_download_choice
                    self.log(tr_log(f"{prefix_msg}[批次自動套用] 沿用首次重複下載選擇：{choice}"))
                else:
                    choice = self._ask_existing_download_mode(existing, missing_labels=miss_labels)
                    if self._batch_running:
                        self._batch_dup_download_choice = choice
                if choice != "reuse":
                    self.log(tr_log(f"{prefix_msg}[取消] 偵測到已下載過的影片，使用者取消載入。"))
                    self.set_progress(0.0, tr_log("已取消"))
                    return {"_cancelled": True}

            # 使用者確認載入（或背景自動模式）後，若仍有缺檔才進行補齊
            if need_patch_video or need_patch_chat:
                est_patch = estimate_vod_download_bytes(video_only=not need_patch_chat) if need_patch_video else (100 * 1024 * 1024)
                if not self._ensure_disk_space(base_dir, est_patch, f"自動補齊{'與'.join(miss_labels)}", show_dialog=not background):
                    return {"_cancelled": True, "_low_disk": True}

                self.log(
                    tr_log(f"{prefix_msg}[缺檔自動補齊] 偵測到「{existing.get('folder_name')}」已下載過但缺少{'與'.join(miss_labels)}，自動補下載中...")
                )
                patch_target = dict(existing)
                patch_target["missing_video"] = need_patch_video
                patch_target["missing_chat"] = need_patch_chat
                existing = download_missing_vod_assets(
                    url=url,
                    existing=patch_target,
                    cookies_from_browser=browser or None,
                    log=self.log,
                    progress_cb=eff_prog_cb,
                )

            if not is_cloud_cut and existing.get("video"):
                existing_folder = Path(existing.get("folder_path") or Path(existing["video"]).parent)
                cleanup_vod_audio_fallback(
                    existing_folder,
                    str(existing.get("folder_name") or existing_folder.name),
                    log=self.log,
                )

            if not use_progress:
                self.log(tr_log(f"{prefix_msg}[已下載] 偵測到本機已有同網址素材，直接沿用：{existing.get('folder_name')}"))
                existing["_video_only"] = eff_video_only
                return existing

            self.log(tr_log(f"{prefix_msg}[已下載] 直接載入本機既有檔案（免重下）：{existing.get('folder_name')}"))
            self.set_progress(100.0, tr_log("已載入本機既有檔案！"))
            existing["_video_only"] = eff_video_only
            return existing

        # 全新網址：僅在「下載完整影片」時先探測檔名與大小供確認；免載整片模式直接抓取彈幕與字幕，免去多餘彈窗
        probe_dur = 0
        probe_size = 0
        probe_is_live: Optional[bool] = None
        if (not is_cloud_cut) and use_progress and not self._batch_running and not background and not skip_filename_confirm:
            self.set_progress(5.0, tr_log("正在取得直播檔名以供確認..."))
            self.log(tr_log(f"{prefix_msg}正在探測直播資訊與預計存檔名稱..."))
            try:
                meta = probe_vod_metadata(
                    url=url,
                    download_dir=base_dir,
                    cookies_from_browser=browser or None,
                )
                probe_dur = int(meta.get("duration_sec") or 0)
                probe_size = int(meta.get("filesize_bytes") or 0)
                probe_is_live = bool(meta.get("is_live"))
                if has_custom_range:
                    if end_sec is not None:
                        probe_dur = max(1, int(end_sec) - max(0, int(start_sec or 0)))
                        probe_size = 0
                    elif start_sec is not None and probe_dur > start_sec:
                        probe_dur = max(1, probe_dur - start_sec)
                        probe_size = 0
                    meta["duration_sec"] = probe_dur
                    meta["filesize_bytes"] = probe_size
                    rng_disp = f"{format_seconds(start_sec or 0)} ~ {format_seconds(end_sec) if end_sec is not None else t('range.tail')}"
                    meta["title"] = f"{meta.get('title')}（僅下載範圍 {rng_disp}）"
                confirm, _ = self._ask_confirm_new_download(
                    meta,
                    target_dir=base_dir,
                    allow_video_only=False,
                )
                if confirm == "cancel":
                    self.log(tr_log(f"{prefix_msg}[取消] 使用者取消下載「{meta.get('title')}」。"))
                    self.set_progress(0.0, tr_log("已取消下載"))
                    return {"_cancelled": True}
            except Exception as exc:
                self.log(tr_log(f"{prefix_msg}[警告] 無法預先取得直播檔名（{exc}），將直接進入下載流程..."))

        # 下載前強制檢查目標磁碟剩餘空間是否足夠
        est_bytes = (
            250 * 1024 * 1024
            if is_cloud_cut
            else estimate_vod_download_bytes(
                duration_sec=probe_dur,
                filesize_bytes=probe_size,
                video_only=eff_video_only,
            )
        )
        if not self._ensure_disk_space(
            base_dir, est_bytes,
            "免載完整直播檔素材" if is_cloud_cut else ("下載直播影片" if eff_video_only else "下載直播素材"),
            show_dialog=not background,
        ):
            return {"_cancelled": True, "_low_disk": True}

        temp_prefix = f"_dl_{uuid.uuid4().hex[:8]}"

        auth_note = f"使用瀏覽器 {browser} 登入狀態" if browser else "未啟用登入（僅公開／不公開）"
        mode_note = (
            "⚡ 免載完整直播檔（僅抓彈幕＋字幕＋熱力圖，Step 2 雲端直切）"
            if is_cloud_cut
            else ("僅下載直播影片" if eff_video_only else "完整下載（影片＋彈幕＋字幕）")
        )
        rng_note = (
            f"｜範圍 {format_seconds(start_sec or 0)}~{format_seconds(end_sec) if end_sec is not None else t('range.tail')}"
            if has_custom_range
            else ""
        )
        self.log(tr_log(f"{prefix_msg}=== 開始透過 yt-dlp 下載（{mode_note}{rng_note}｜{auth_note}，存至 {base_dir}）==="))
        res = download_vod_assets(
            url=url,
            output_dir=base_dir,
            prefix=temp_prefix,
            cookies_path=None,
            cookies_from_browser=browser or None,
            download_video=not is_cloud_cut,
            download_chat=not eff_video_only,
            start_sec=start_sec,
            end_sec=end_sec,
            is_live_hint=probe_is_live,
            live_from_start=(
                bool(live_from_start_override)
                if live_from_start_override is not None
                else (bool(self.live_from_start_var.get()) if hasattr(self, "live_from_start_var") else False)
            ),
            prefer_streamlink_twitch=(
                bool(prefer_streamlink_twitch_override)
                if prefer_streamlink_twitch_override is not None
                else (bool(self.prefer_streamlink_twitch_var.get()) if hasattr(self, "prefer_streamlink_twitch_var") else True)
            ),
            youtube_sponsorblock=(
                bool(youtube_sponsorblock_override)
                if youtube_sponsorblock_override is not None
                else (bool(self.youtube_sponsorblock_var.get()) if hasattr(self, "youtube_sponsorblock_var") else False)
            ),
            cancel_token=self._vod_cancel_token if not self._batch_running else None,
            log=self.log,
            progress_cb=eff_prog_cb,
        )
        # 若為免載整片模式，且「無 CC 字幕（Whisper 需要音訊）」或「無彈幕又無熱力圖」，自動補抓輕量純音訊
        if is_cloud_cut and not res.get("video"):
            folder_p = Path(res["folder_path"]) if res.get("folder_path") else base_dir
            need_for_sub = not res.get("subtitle")
            need_for_scan = (not res.get("chat")) and (not load_youtube_heatmap(folder_p))
            if need_for_sub or need_for_scan:
                reason_txt = t("log.cloud_audio_reason_nocc") if need_for_sub else t("log.cloud_audio_reason_nochat")
                self.log(t("log.cloud_audio_fallback_start", prefix=tr_log(prefix_msg), reason=reason_txt))
                aud_file = download_vod_audio_only(
                    url=url,
                    output_dir=folder_p,
                    prefix=str(res.get("folder_name") or temp_prefix),
                    cookies_from_browser=browser or None,
                    start_sec=start_sec,
                    end_sec=end_sec,
                    cancel_token=self._vod_cancel_token if not self._batch_running else None,
                    log=self.log,
                    progress_cb=eff_prog_cb,
                )
                if aud_file is not None:
                    res["video"] = aud_file
        res["_video_only"] = eff_video_only
        res["_cloud_cut"] = is_cloud_cut
        return res

    def _apply_downloaded_assets_to_ui(
        self,
        url: str,
        assets: dict[str, Any],
        update_url: bool = False,
        background: bool = False,
    ) -> None:
        done_evt = threading.Event()

        def _update_fields() -> None:
            if update_url:
                self.url_var.set(url)
            # 每次新下載都完整刷新欄位，避免上一支直播的字幕／標題／主播殘留
            self._current_vod_url = url.strip()
            self._cloud_cut_active = bool(assets.get("_cloud_cut"))
            self.video_var.set(str(assets["video"]) if assets.get("video") else "")
            self.chat_var.set(str(assets["chat"]) if assets.get("chat") else "")
            self.sub_var.set(str(assets["subtitle"]) if assets.get("subtitle") else "")
            new_title = str(assets["title"]) if assets.get("title") else ""
            self.vod_title_var.set(new_title)
            self._last_downloaded_video_path = str(assets.get("video") or "").strip()
            self._last_downloaded_chat_path = str(assets.get("chat") or "").strip()
            self._last_downloaded_subtitle_path = str(assets.get("subtitle") or "").strip()
            self._last_downloaded_title = new_title
            self._current_vod_folder = str(assets.get("folder_name") or "").strip()
            self._current_vod_mmdd = str(assets.get("upload_mmdd") or "").strip()

            # 同步更新（或清空）目前直播主播名稱，避免殘留上一支影片的主播名
            new_uploader = str(assets.get("uploader") or "").strip()
            if not new_uploader:
                info_p = Path(assets["info_json"]) if assets.get("info_json") else None
                if not (info_p and info_p.is_file()):
                    ref_asset = assets.get("video") or assets.get("chat") or assets.get("subtitle")
                    if ref_asset:
                        ref_p = Path(ref_asset)
                        cand = ref_p.parent / f"{ref_p.stem}.info.json"
                        if cand.is_file():
                            info_p = cand
                        else:
                            cands = list(ref_p.parent.glob("*.info.json"))
                            info_p = cands[0] if cands else None
                if info_p and info_p.is_file():
                    try:
                        info_obj = json.loads(info_p.read_text(encoding="utf-8", errors="ignore"))
                        if isinstance(info_obj, dict):
                            new_uploader = str(info_obj.get("uploader") or info_obj.get("channel") or "").strip()
                    except Exception:
                        new_uploader = ""
            self._current_vod_uploader = new_uploader

            # 同步刷新 YouTube 熱力圖或彈幕密度預覽曲線，避免沿用上一支直播的熱力圖曲線
            _dl_vid_p = Path(assets["video"]) if assets.get("video") else None
            _dl_chat_p = Path(assets["chat"]) if assets.get("chat") else None
            _dl_info_p = Path(assets["info_json"]) if assets.get("info_json") else None
            self._load_overview_preview_curve_async(
                video_path=_dl_vid_p if (_dl_vid_p and _dl_vid_p.is_file()) else None,
                chat_path=_dl_chat_p if (_dl_chat_p and _dl_chat_p.is_file()) else None,
                info_path=_dl_info_p if (_dl_info_p and _dl_info_p.is_file()) else None,
            )

            self._update_asset_status_label()
            self._sync_ui_button_states()
            if assets.get("video"):
                vid_p = Path(assets["video"])
                self._ensure_video_duration_async(vid_p)
                if vid_p.suffix.lower() == ".mkv" or bool(assets.get("_is_live_recording")):
                    self._register_stream_file_to_library(
                        vid_p,
                        url,
                        title=new_title,
                        uploader=new_uploader,
                        kind="live_record",
                    )
            if not self._batch_running:
                self._maybe_auto_apply_preset_for_title(new_title)
                self._auto_assign_vod_group(self._current_vod_folder, new_title, new_uploader)
                self._load_existing_clips_for_current_vod()
                if not background:
                    self._maybe_offer_bridge_markers(url)
            done_evt.set()

        self.after(0, _update_fields)
        done_evt.wait(timeout=5.0)
        self.log(
            tr_log(f"=== 下載完成並已自動填入路徑 ===\n"
            f"  標題：{assets.get('title') or '（無）'}\n"
            f"  影片：{assets.get('video')}\n"
            f"  彈幕：{assets.get('chat')}\n"
            f"  字幕：{assets.get('subtitle')}")
        )

    def _get_vod_download_range(self) -> tuple[Optional[int], Optional[int]]:
        """解析分頁 1 直播下載範圍（支援 30、0100、HH:MM:SS、MM:SS；開始留空則預設 000000）"""
        s_sec = parse_time_to_sec(self.vod_range_start_var.get())
        e_sec = parse_time_to_sec(self.vod_range_end_var.get())
        if s_sec is None and e_sec is not None:
            s_sec = 0
        if s_sec is not None and e_sec is not None and e_sec <= s_sec:
            raise ValueError(tr_log("結束時間必須大於開始時間。"))
        return s_sec, e_sec

    def _sync_vod_ranges_button(self) -> None:
        if hasattr(self, "vod_ranges_btn") and self.vod_ranges_btn.winfo_exists():
            cnt = len(getattr(self, "_vod_ranges", []))
            self.vod_ranges_btn.configure(
                text=tr_text(f"📋 多段區間 ({cnt})"),
                style="Primary.TButton" if cnt > 0 else "TButton",
            )

    def _clear_vod_ranges(self) -> None:
        self.vod_range_start_var.set("")
        self.vod_range_end_var.set("")
        self._vod_ranges = []
        self._sync_vod_ranges_button()

    def open_vod_ranges_dialog(self) -> None:
        """主程式多段 IN / OUT 區間檢視與右鍵／雙擊編輯視窗。"""
        # 若目前單段輸入框有合法起訖但 _vod_ranges 為空，先帶入方便一起編輯
        if not self._vod_ranges:
            try:
                s0, e0 = self._get_vod_download_range()
                if s0 is not None and e0 is not None and e0 > s0:
                    self._vod_ranges = [(int(s0), int(e0))]
                    self.vod_range_start_var.set("")
                    self.vod_range_end_var.set("")
                    self._sync_vod_ranges_button()
            except ValueError:
                pass

        dlg = tk.Toplevel(self)
        dlg.title(tr_text("✂️ 多段 IN / OUT 時間區間管理（右鍵或雙擊修改 IN / OUT）"))
        dlg.transient(self)
        dlg.grab_set()

        wrap = ttk.Frame(dlg, padding=12)
        wrap.pack(fill="both", expand=True)

        btn_bar = ttk.Frame(wrap)
        btn_bar.pack(side="bottom", fill="x", pady=(8, 0))

        ttk.Label(
            wrap,
            text="可檢視、新增或對任一列按右鍵／雙擊修改 IN 與 OUT 時間（自動排序並合併重疊區間）：",
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(0, 8))

        add_row = ttk.Frame(wrap)
        add_row.pack(fill="x", pady=(0, 8))
        new_in_var = tk.StringVar()
        new_out_var = tk.StringVar()
        ttk.Label(add_row, text="IN：").pack(side="left")
        in_ent = ttk.Entry(add_row, textvariable=new_in_var, width=12)
        in_ent.pack(side="left", padx=(2, 8))
        ttk.Label(add_row, text="OUT：").pack(side="left")
        out_ent = ttk.Entry(add_row, textvariable=new_out_var, width=12)
        out_ent.pack(side="left", padx=(2, 8))

        cols = ("idx", "start", "end", "dur")
        tree_wrap = ttk.Frame(wrap)
        tree_wrap.pack(fill="both", expand=True, pady=(0, 8))
        tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", height=7, selectmode="extended")
        enable_drag_multi_select(tree)
        tree.heading("idx", text="#")
        tree.heading("start", text="起點 (IN)")
        tree.heading("end", text="終點 (OUT)")
        tree.heading("dur", text="區間片長")
        tree.column("idx", width=44, anchor="center", stretch=False)
        tree.column("start", width=130, anchor="center")
        tree.column("end", width=130, anchor="center")
        tree.column("dur", width=110, anchor="center")
        vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=vsb.set)
        tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")

        def _refresh_tree() -> None:
            for item in tree.get_children():
                tree.delete(item)
            self._vod_ranges = merge_overlapping_segments(self._vod_ranges)
            for idx, (s_sec, e_sec) in enumerate(self._vod_ranges, start=1):
                dur = max(0, e_sec - s_sec)
                tree.insert(
                    "",
                    "end",
                    iid=str(idx - 1),
                    values=(f"#{idx}", format_seconds(s_sec), format_seconds(e_sec), format_seconds(dur)),
                )
            self._sync_vod_ranges_button()

        def _add_range() -> None:
            s_v = parse_time_to_sec(new_in_var.get())
            e_v = parse_time_to_sec(new_out_var.get())
            if s_v is None or e_v is None:
                messagebox.showwarning(tr_log("格式錯誤"), tr_log("請輸入有效的 IN 與 OUT 時間碼（如 00:15:00 或 900）。"), parent=dlg)
                return
            if e_v <= s_v:
                messagebox.showwarning(tr_log("時間錯誤"), tr_log("結束時間（OUT）必須大於開始時間（IN），不可反著設定。"), parent=dlg)
                return
            self._vod_ranges.append((int(s_v), int(e_v)))
            new_in_var.set("")
            new_out_var.set("")
            _refresh_tree()

        def _edit_selected() -> None:
            sel = tree.selection()
            if not sel:
                messagebox.showinfo(tr_log("提示"), tr_log("請先選取要修改的區間列。"), parent=dlg)
                return
            idx = int(sel[0])
            if not (0 <= idx < len(self._vod_ranges)):
                return
            cur_s, cur_e = self._vod_ranges[idx]

            ed = tk.Toplevel(dlg)
            ed.title(tr_text(f"✏️ 修改區間 #{idx + 1}（IN / OUT）"))
            ed.transient(dlg)
            ed.grab_set()
            eb = ttk.Frame(ed, padding=12)
            eb.pack(fill="both", expand=True)
            v_in = tk.StringVar(value=format_seconds(cur_s))
            v_out = tk.StringVar(value=format_seconds(cur_e))
            ttk.Label(eb, text="起點 (IN)：").grid(row=0, column=0, sticky="e", padx=(0, 6), pady=4)
            e1 = ttk.Entry(eb, textvariable=v_in, width=18)
            e1.grid(row=0, column=1, sticky="ew", pady=4)
            ttk.Label(eb, text="終點 (OUT)：").grid(row=1, column=0, sticky="e", padx=(0, 6), pady=4)
            e2 = ttk.Entry(eb, textvariable=v_out, width=18)
            e2.grid(row=1, column=1, sticky="ew", pady=4)
            eb.columnconfigure(1, weight=1)

            init_in = v_in.get().strip()
            init_out = v_out.get().strip()

            def _is_dirty() -> bool:
                return v_in.get().strip() != init_in or v_out.get().strip() != init_out

            def _commit(_ev: object = None) -> None:
                if not _is_dirty():
                    return
                ns = parse_time_to_sec(v_in.get())
                ne = parse_time_to_sec(v_out.get())
                if ns is None or ne is None:
                    messagebox.showwarning(tr_log("格式錯誤"), tr_log("請輸入有效的 IN 與 OUT 時間碼。"), parent=ed)
                    return
                if ne <= ns:
                    messagebox.showwarning(tr_log("時間錯誤"), tr_log("結束時間（OUT）必須大於開始時間（IN），不可反著設定。"), parent=ed)
                    return
                if idx >= len(self._vod_ranges) or self._vod_ranges[idx] != (cur_s, cur_e):
                    ed.destroy()
                    _refresh_tree()
                    return
                self._vod_ranges[idx] = (int(ns), int(ne))
                ed.destroy()
                _refresh_tree()

            def _request_close(_ev: object = None) -> None:
                if _is_dirty():
                    from ui_theme import ask_unsaved_changes_three_way

                    ans = ask_unsaved_changes_three_way(ed)
                    if ans is None:
                        return
                    if ans is True:
                        _commit()
                        return
                ed.destroy()

            bf = ttk.Frame(eb)
            bf.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(10, 0))
            save_btn = ttk.Button(bf, text="✓ 儲存修改", command=_commit, style="Primary.TButton", state="disabled")
            save_btn.pack(side="left")
            ttk.Button(bf, text="取消", command=_request_close).pack(side="right")

            def _sync_dirty(*_args: object) -> None:
                if save_btn.winfo_exists():
                    save_btn.configure(state="normal" if _is_dirty() else "disabled")

            v_in.trace_add("write", _sync_dirty)
            v_out.trace_add("write", _sync_dirty)
            ed._vtp_save_btn = save_btn  # type: ignore[attr-defined]
            ed._vtp_is_dirty = _is_dirty  # type: ignore[attr-defined]
            e1.bind("<Return>", _commit)
            e2.bind("<Return>", _commit)
            ed.protocol("WM_DELETE_WINDOW", _request_close)
            ed.bind("<Escape>", _request_close)
            self._fit_dialog_to_content(ed, min_w=320, max_w=460, min_h=145, max_h=240)
            e1.focus_set()
            e1.selection_range(0, "end")

        def _delete_selected(_ev: object = None) -> str:
            sel = tree.selection()
            if not sel:
                return "break"
            drop = {int(i) for i in sel}
            self._vod_ranges = [r for i, r in enumerate(self._vod_ranges) if i not in drop]
            _refresh_tree()
            return "break"

        def _on_right_click(event: tk.Event) -> None:
            row_id = tree.identify_row(event.y)
            if row_id:
                if row_id not in tree.selection():
                    tree.selection_set(row_id)
                menu = tk.Menu(dlg, tearoff=0)
                menu.add_command(label=tr_text("✏️ 修改 IN / OUT 時間"), command=_edit_selected)
                menu.add_command(label=tr_text("移除此區間"), command=_delete_selected)
                menu.tk_popup(event.x_root, event.y_root)

        ttk.Button(add_row, text="＋ 加入區間", command=_add_range).pack(side="left")
        in_ent.bind("<Return>", lambda _e: _add_range())
        out_ent.bind("<Return>", lambda _e: _add_range())

        tree.bind("<Double-1>", lambda _e: _edit_selected())
        tree.bind("<Button-3>", _on_right_click)
        tree.bind("<Delete>", _delete_selected)
        tree.bind("<BackSpace>", _delete_selected)
        tree.bind("<Control-a>", lambda _e: (tree.selection_set(tree.get_children()), "break")[1])
        tree.bind("<Control-A>", lambda _e: (tree.selection_set(tree.get_children()), "break")[1])

        ttk.Button(btn_bar, text="✏️ 修改選取", command=_edit_selected).pack(side="left", padx=(0, 6))
        ttk.Button(btn_bar, text="移除選取", command=_delete_selected).pack(side="left", padx=(0, 6))
        ttk.Button(btn_bar, text="🧹 清空全部", command=lambda: (self._clear_vod_ranges(), _refresh_tree())).pack(side="left", padx=(0, 6))

        def _apply_and_load_cloud() -> None:
            dlg.destroy()
            # 「載入直播」對應免載完整原片模式（僅抓素材／音訊＋彈幕字幕）
            if not bool(self.cloud_cut_mode_var.get()):
                self.cloud_cut_mode_var.set(True)
                self._on_toggle_cloud_cut_mode()
            self.run_download_and_load()

        def _apply_and_pipeline() -> None:
            dlg.destroy()
            self.run_full_pipeline()

        # 視覺由左至右順序：[⚡ 載入直播（免載原片）] [★ 套用並一條龍]
        ttk.Button(btn_bar, text="★ 套用並一條龍", command=_apply_and_pipeline, style="Primary.TButton").pack(side="right")
        ttk.Button(btn_bar, text=t("tab1.load_stream_cloud"), command=_apply_and_load_cloud).pack(side="right", padx=(0, 6))

        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        _refresh_tree()
        self._fit_dialog_to_content(dlg, min_w=520, max_w=680, min_h=300, max_h=480)

    def _get_vod_download_ranges(self) -> List[tuple[Optional[int], Optional[int]]]:
        """解析分頁 1 單段或多段時間範圍（優先讀取 _vod_ranges 清單，亦支援逗號／換行分隔）。"""
        if getattr(self, "_vod_ranges", None):
            merged = merge_overlapping_segments(self._vod_ranges)
            return [(int(a) if a is not None else None, int(b) if b is not None else None) for a, b in merged]
        raw_s = self.vod_range_start_var.get().strip()
        if raw_s and any(ch in raw_s for ch in ("-", "~", "～", ",", "，", ";", "；", "\n")):
            parsed_multi = parse_multi_time_ranges(raw_s)
            if not parsed_multi:
                raise ValueError(tr_log("多段時間範圍格式無效，請使用如 00:15:00-00:35:00, 01:40:00-02:05:00。"))
            merged_multi = merge_overlapping_segments(parsed_multi)
            return [(int(a) if a is not None else None, int(b) if b is not None else None) for a, b in merged_multi]
        s_sec, e_sec = self._get_vod_download_range()
        return [(s_sec, e_sec)]

    def _do_download(
        self,
        url_override: Optional[str] = None,
        download_dir_override: Optional[Path] = None,
        allow_video_only_prompt: bool = True,
        start_sec: Optional[int] = None,
        end_sec: Optional[int] = None,
        skip_filename_confirm: bool = False,
        background: bool = False,
        browser_override: Optional[str] = None,
        cloud_cut_mode_override: Optional[bool] = None,
        live_from_start_override: Optional[bool] = None,
        prefer_streamlink_twitch_override: Optional[bool] = None,
        youtube_sponsorblock_override: Optional[bool] = None,
        title_override: str = "",
    ) -> bool:
        self._last_download_video_only = False
        self._last_download_cancelled = False
        raw_url = (url_override if url_override is not None else self.url_var.get()).strip()
        url = extract_first_url(raw_url) or raw_url
        if not url:
            return False
        token = DownloadCancelToken()
        self._vod_cancel_token = token
        self._active_vod_task_url = url
        self._active_vod_task_title = str(title_override or "").strip() or url
        def _set_dl_state(running: bool) -> None:
            if not self.winfo_exists():
                return
            if hasattr(self, "vod_dl_btn"):
                self.vod_dl_btn.configure(state="disabled" if running else "normal")
            if hasattr(self, "vod_stop_dl_btn"):
                self.vod_stop_dl_btn.configure(state="normal" if running else "disabled")
        try:
            self.after(0, lambda: _set_dl_state(True))
        except (tk.TclError, RuntimeError):
            pass
        dl_start_ts = time.time()
        try:
            assets = self._download_assets_for_url(
                url=url,
                download_dir=download_dir_override,
                use_progress=True,
                allow_video_only_prompt=allow_video_only_prompt,
                start_sec=start_sec,
                end_sec=end_sec,
                skip_filename_confirm=skip_filename_confirm,
                background=background,
                browser_override=browser_override,
                cloud_cut_mode_override=cloud_cut_mode_override,
                live_from_start_override=live_from_start_override,
                prefer_streamlink_twitch_override=prefer_streamlink_twitch_override,
                youtube_sponsorblock_override=youtube_sponsorblock_override,
            )
            if assets.get("_cancelled"):
                self._last_download_cancelled = True
                return False
            self._last_download_video_only = bool(assets.get("_video_only"))
            self._apply_downloaded_assets_to_ui(url, assets, update_url=background, background=background)
            saved_vid = assets.get("video")
            if saved_vid and Path(saved_vid).is_file():
                if assets.get("is_live") or assets.get("live_stopped_saved"):
                    self._register_stream_file_to_library(
                        Path(saved_vid),
                        url,
                        title=str(assets.get("title") or "").strip(),
                        uploader=str(assets.get("uploader") or "").strip(),
                        kind="live_record",
                        recorded_at=dl_start_ts,
                    )
                    if assets.get("live_stopped_saved"):
                        self.log(tr_log("⏹ 已手動停止直播側錄，影片已安全存檔並自動歸入本機直播庫"))
                elif self._has_matching_stream_library_record(url, recorded_at=dl_start_ts):
                    # 若同一場直播先前已有側錄／歸庫紀錄，自動將新下載的完整 VOD 歸併至同一張直播庫卡片（不覆蓋既有 .mkv 分段）
                    self._register_stream_file_to_library(
                        Path(saved_vid),
                        url,
                        title=str(assets.get("title") or "").strip(),
                        uploader=str(assets.get("uploader") or "").strip(),
                        kind="vod_download",
                        recorded_at=dl_start_ts,
                    )
            return bool(assets.get("chat") or assets.get("video"))
        except LiveRangeBlockedError as exc:
            self._last_download_cancelled = True
            self.log(str(exc))
            self.set_progress(0.0, tr_log("待命"))
            return False
        except DownloadCancelledError as exc:
            self._last_download_cancelled = True
            msg = str(exc) if str(exc).startswith("⏹") else f"⏹ {exc}"
            self.log(msg)
            self.set_progress(0.0, tr_log("待命"))
            return False
        except Exception as exc:
            self.log(tr_log(f"[錯誤] 下載失敗：{exc}"))
            return False
        finally:
            self._vod_cancel_token = None
            self._active_vod_task_url = ""
            self._active_vod_task_title = ""
            self.after(0, lambda: _set_dl_state(False))

    def run_download_and_load(self) -> None:
        if self._vod_cancel_token is not None:
            messagebox.showinfo(tr_log("提示"), tr_log("目前已有直播下載正在執行中，請先等待完成或按「停止下載」。"))
            return
        raw_url = self.url_var.get().strip()
        url_val = extract_first_url(raw_url) or raw_url
        if not url_val:
            messagebox.showwarning(tr_log("提示"), tr_log("請先輸入直播網址（支援 YouTube / B站 / Twitch）！"))
            return
        parsed_u = urllib.parse.urlsplit(url_val)
        if parsed_u.scheme not in ("http", "https") or not parsed_u.netloc:
            messagebox.showwarning(
                tr_log("網址格式無效"),
                tr_log("請貼上有效的 http:// 或 https:// 直播網址（例如 YouTube、Bilibili 或 Twitch 連結）。"),
            )
            return
        try:
            dl_ranges = self._get_vod_download_ranges()
        except ValueError as exc:
            messagebox.showwarning(tr_log("下載範圍格式錯誤"), str(exc))
            return

        base_params = self._snapshot_pipeline_params()

        def _work() -> None:
            is_multi = len(dl_ranges) > 1
            any_ok = False
            for seg_i, (seg_s, seg_e) in enumerate(dl_ranges, start=1):
                dl_start_ts = time.time()
                if is_multi:
                    self.log(
                        tr_log(f"--- [多段載入 {seg_i}/{len(dl_ranges)}] 下載區間："
                        f"{format_seconds(int(seg_s or 0))} - {format_seconds(int(seg_e or 0))} ---")
                    )
                if self._do_download(
                    url_override=url_val,
                    allow_video_only_prompt=not is_multi,
                    start_sec=seg_s,
                    end_sec=seg_e,
                    skip_filename_confirm=is_multi,
                    browser_override=base_params["browser"],
                    cloud_cut_mode_override=base_params["cloud_cut_mode"],
                    live_from_start_override=base_params["live_from_start"],
                    prefer_streamlink_twitch_override=base_params["prefer_streamlink_twitch"],
                    youtube_sponsorblock_override=base_params["youtube_sponsorblock"],
                ):
                    any_ok = True
                    cur_vid_str = str(getattr(self, "_last_downloaded_video_path", "") or "").strip()
                    if cur_vid_str and (seg_s is not None or seg_e is not None):
                        self._register_stream_file_to_library(
                            Path(cur_vid_str),
                            url_val,
                            title=str(getattr(self, "_last_downloaded_title", "") or "").strip(),
                            uploader=str(getattr(self, "_current_vod_uploader", "") or "").strip(),
                            kind="range_clip",
                            recorded_at=dl_start_ts,
                            start_sec=float(seg_s) if seg_s is not None else None,
                            end_sec=float(seg_e) if seg_e is not None else None,
                        )
            if any_ok:
                # 確認下載成功後才清空網址與下載範圍欄位（取消或失敗時保留，方便切換公開模式重試）
                self.after(
                    0,
                    lambda: (
                        self.url_var.set(""),
                        self._clear_vod_ranges(),
                    ),
                )
                if self._last_download_video_only:
                    self.log(tr_log("[僅下載影片] 已完成影片下載並自動載入，未執行熱點預篩。"))
                else:
                    scan_params = self._refresh_pipeline_params_from_last_download(base_params)
                    self._do_rust_scan(params_override=scan_params)

        self._run_in_thread(_work)

    def _identify_detected_song_titles(
        self,
        song_clips: List[HighlightClip],
        media_path: Optional[Path],
        sub_path: Optional[Path],
        params_override: Optional[dict[str, Any]] = None,
        device_state: Optional[dict[str, str]] = None,
    ) -> None:
        """
        為音軌偵測到的未命名歌曲自動辨識歌名：
        - 1 為主：抽取每首歌進行中的 1 張畫面截圖（讀歌名字卡／歌單跑馬燈）
        - 3 為輔：取得開唱前 20 秒～開唱後 5 秒的局部逐字稿（讀主播口頭報歌名）
        未設定 AI API Key 時優雅略過並保留編號命名。
        """
        from song_detector import (
            format_default_song_title,
            is_default_song_placeholder_title,
        )
        if device_state is None:
            device_state = {"device": str((params_override or {}).get("whisper_device", "auto") or "auto")}
        unnamed = [(i, c) for i, c in enumerate(song_clips, start=1) if is_default_song_placeholder_title(str(c.title or ""))]
        if not unnamed:
            return

        p = params_override or {}
        eff_ui_lang = str(p.get("ui_language") or "").strip() or get_language()
        provider = str(p["provider"] if "provider" in p else self.llm_provider_var.get()).strip() or LLM_PROVIDER_GEMINI
        base_url = str(p["base_url"] if "base_url" in p else self.llm_base_url_var.get()).strip() or DEFAULT_OPENAI_BASE_URL
        model_name = str(p["model_name"] if "model_name" in p else (self.model_var.get() if hasattr(self, "model_var") else "")).strip()
        local_only = bool(p["local_only"]) if "local_only" in p else bool(self.local_only_privacy_var.get())

        if self._is_cloud_llm_blocked(provider, base_url, model_name, params_override=p):
            self.log(tr_log("[🔒 僅本機模式] 已阻擋將歌回截圖與逐字稿送往雲端 AI，保留本機音軌編號命名（可改用本機 Ollama／LM Studio）。"))
            return
        if provider == LLM_PROVIDER_OPENAI:
            api_key = get_openai_api_key()
            is_local = is_strict_loopback_url(base_url)
            if not api_key and not is_local:
                self.log(tr_log("[歌名辨識] 尚未設定 OpenAI 相容 API Key，略過自動辨識歌名（保留編號命名）。"))
                return
            model_order = _build_model_order(
                model_name,
                self._discovered_openai_models,
                [],
            )
            if local_only or is_local_only_privacy_enabled():
                model_order = [m for m in model_order if not is_cloud_proxy_model_name(m)]
                if not model_order:
                    self.log(tr_log("[🔒 僅本機模式] 無可用的純本機模型（所有候選模型均為雲端代理），保留本機音軌編號命名。"))
                    return
        else:
            api_key = get_gemini_api_key()
            if not api_key:
                self.log(tr_log("[歌名辨識] 尚未設定 Gemini API Key，略過自動辨識歌名（保留編號命名）。"))
                return
            model_order = _build_model_order(
                model_name or "gemini-3.5-flash-lite",
                self._discovered_gemini_models,
                FALLBACK_MODELS,
            )

        asr_engine_lbl = str(p["asr_engine_label"] if "asr_engine_label" in p else self.tab1_asr_engine_lbl_var.get())
        srt_model_val = str(p["srt_model"] if "srt_model" in p else self.srt_model_var.get()).strip() or "large-v3-turbo"
        srt_lang_lbl = str(p["srt_lang_label"] if "srt_lang_label" in p else self.srt_lang_lbl_var.get())
        srt_ggml_cli = str(p["srt_ggml_cli"] if "srt_ggml_cli" in p else self.srt_ggml_cli_var.get()).strip()
        srt_ggml_model = str(p["srt_ggml_model"] if "srt_ggml_model" in p else self.srt_ggml_model_var.get()).strip()
        vod_title = str(p["vod_title"] if "vod_title" in p else self.vod_title_var.get()).strip()
        vod_folder = str(p["vod_folder"] if "vod_folder" in p else self._current_vod_folder).strip()
        vod_uploader = str(p["vod_uploader"] if "vod_uploader" in p else self._current_vod_uploader).strip()
        streamer_mem_enabled = bool(p["streamer_memory_enabled"]) if "streamer_memory_enabled" in p else bool(self.streamer_memory_enabled_var.get())
        ai_timeout_sec = max(25, _safe_parse_int(p["ai_timeout_sec"], 90, min_val=25) if "ai_timeout_sec" in p else _safe_get_tk_int(self.ai_timeout_sec_var, 90, min_val=25))
        song_lyrics_fallback = bool(p["song_lyrics_fallback"]) if "song_lyrics_fallback" in p else bool(self.song_lyrics_fallback_var.get())

        from song_detector import (
            grab_song_frame_jpeg,
            identify_song_titles_batch,
            identify_song_titles_by_lyrics_batch,
        )

        self.set_progress(26.0, tr_log(f"Step 1: 準備 {len(unnamed)} 首歌曲雙截圖與前後報歌名..."))
        self.log(tr_log(f"[歌名辨識] 開始為 {len(unnamed)} 首音軌偵測歌曲辨識歌名（1 唱中＋唱完雙截圖為主 ＋ 3 前後報歌名為輔）..."))

        ff_bin = get_ffmpeg_bin()
        media_dur = get_video_duration(media_path) if (media_path and media_path.is_file()) else (self._cached_video_duration or 0.0)
        req_items: List[dict[str, Any]] = []
        cache_dirty = False
        frame_ok_cnt = 0

        def _fetch_short_transcript(ws: int, we: int) -> str:
            nonlocal cache_dirty
            if we <= ws or not ((media_path and media_path.is_file()) or (sub_path and sub_path.is_file())):
                return ""
            try:
                eng_k = _resolve_asr_engine_key(asr_engine_lbl)
                mdl_k = srt_model_val
                lang_k = _resolve_asr_lang_code(srt_lang_lbl)
                ck = make_transcript_cache_key(
                    media_path or sub_path,
                    ws,
                    we,
                    engine=eng_k,
                    model_size=mdl_k,
                    language=lang_k,
                )
                if ck in self.transcript_cache:
                    _s, txt = self.transcript_cache[ck]
                    return str(txt or "")
                src, txt = get_transcript_for_window(
                    video_path=media_path,
                    subtitle_path=sub_path,
                    win_start=ws,
                    win_end=we,
                    whisper_model=mdl_k,
                    log=None,
                    engine=eng_k,
                    language=lang_k,
                    device=str(p.get("whisper_device", "auto") or "auto"),
                    device_state=device_state,
                    ggml_cli_path=srt_ggml_cli,
                    ggml_model_path=srt_ggml_model,
                )
                self.transcript_cache[ck] = [src, txt]
                cache_dirty = True
                return str(txt or "")
            except Exception:
                return ""

        for pos, (idx, clip) in enumerate(unnamed):
            if self._step1_cancel_event.is_set():
                self.log(tr_log("[已停止] 歌名辨識已中止。"))
                if cache_dirty:
                    self._save_transcript_cache()
                return
            dur = max(10.0, float(clip.end_time) - float(clip.start_time))
            # 圖 A：歌曲進行中（約 38% 處），避開前奏剛切畫面時字卡還沒更新
            snap_mid = float(clip.start_time) + min(dur * 0.38, 75.0)
            jpg_mid = grab_song_frame_jpeg(media_path, snap_mid, width=1280, ffmpeg_bin=ff_bin)

            # 圖 B：唱完後約 10 秒（防超出影片總長或跨入下一首歌），抓唱完才補打的歌單
            next_start = float(song_clips[idx].start_time) if idx < len(song_clips) else (media_dur if media_dur > 0 else float(clip.end_time) + 30.0)
            post_limit = max(float(clip.end_time) + 2.0, min(next_start - 2.0, (media_dur - 1.0) if media_dur > 0 else float(clip.end_time) + 15.0))
            snap_post = min(float(clip.end_time) + 10.0, post_limit)
            jpg_post = grab_song_frame_jpeg(media_path, snap_post, width=1280, ffmpeg_bin=ff_bin) if snap_post > float(clip.end_time) + 1.0 else None
            if jpg_mid or jpg_post:
                frame_ok_cnt += 1

            # 輔助：開唱前 20 秒～開唱後 5 秒 ＋ 唱完前 3 秒～唱完後 15 秒的口頭報歌名逐字稿
            pre_txt = _fetch_short_transcript(max(0, int(clip.start_time) - 20), int(clip.start_time) + 5)
            post_end = int(min(float(clip.end_time) + 15.0, next_start))
            post_txt = _fetch_short_transcript(max(0, int(clip.end_time) - 3), post_end)

            req_items.append({
                "index": idx,
                "start_label": format_seconds(int(clip.start_time)),
                "end_label": format_seconds(int(clip.end_time)),
                "jpeg": jpg_mid,
                "post_jpeg": jpg_post,
                "pre_transcript": pre_txt,
                "post_transcript": post_txt,
            })

        if cache_dirty:
            self._save_transcript_cache()

        song_mem_prompt = ""
        if streamer_mem_enabled:
            s_st, s_gt = self.get_vod_meta_tags(
                vod_folder,
                title=vod_title,
                uploader=vod_uploader,
            )
            if s_st or s_gt:
                song_mem_prompt = self.streamer_memory.build_multi_streamer_guidance_prompt(s_st, game_tags=s_gt)

        self.set_progress(34.0, tr_log(f"Step 1: AI 批次辨識 {len(req_items)} 首歌曲名稱中..."))
        self.log(tr_log(f"[歌名辨識] 已抽取 {frame_ok_cnt}/{len(req_items)} 首歌曲的唱中＋唱完雙截圖，送交 AI 批次辨識歌名..."))
        named_map = identify_song_titles_batch(
            req_items,
            vod_title=vod_title,
            streamer_memory_prompt=song_mem_prompt,
            provider=provider,
            api_key=api_key,
            base_url=base_url,
            model_order=model_order,
            timeout_sec=ai_timeout_sec,
            batch_size=4,
            log=self.log,
        )

        hit_cnt = 0
        removed_ids: set[int] = set()
        for idx, clip in unnamed:
            if idx in named_map:
                is_song, new_title, src_lbl = named_map[idx]
                if not is_song:
                    removed_ids.add(id(clip))
                    self.log(
                        tr_log(f"  -> [已剔除] {format_seconds(int(clip.start_time))} ~ {format_seconds(int(clip.end_time))}"
                        f"（非歌曲／待機：{src_lbl}）")
                    )
                    continue
                if new_title:
                    clip.title = new_title
                    clip.punchline = new_title
                    if src_lbl and src_lbl not in clip.reason:
                        clip.reason = f"{clip.reason}｜歌名來源：{src_lbl}" if clip.reason else f"歌名來源：{src_lbl}"
                    hit_cnt += 1
                    self.log(tr_log(f"  -> [歌{idx:02d}] 辨識歌名：{new_title}（{src_lbl}）"))

        # 第二輪按需補救：
        # (1) 第一輪畫面＋報歌名仍沒抓到的少數歌曲
        # (2) 同一場出現重複歌名且非相鄰拆段的歌曲（常見於累計歌單誤抄上方舊歌，例如多首皆被抄成「言って。」）
        def _norm_song_key(t: str) -> str:
            return re.sub(r"[\s。．.！!？?、,・\-–—「」『』【】\(\)（）]+", "", str(t or "")).lower()

        # 讀取同目錄 .info.json 的章節與資訊欄文字，供兩字歌名判斷是否已在官方／主播歌單內
        known_setlist_norm = ""
        if media_path and media_path.is_file():
            try:
                info_candidates = [
                    media_path.with_suffix(".info.json"),
                    *media_path.parent.glob("*.info.json"),
                ]
                for ip in info_candidates:
                    if ip.is_file():
                        idata = json.loads(ip.read_text(encoding="utf-8", errors="ignore"))
                        if isinstance(idata, dict):
                            parts: List[str] = [str(idata.get("description") or "")]
                            for ch in idata.get("chapters") or []:
                                if isinstance(ch, dict):
                                    parts.append(str(ch.get("title") or ""))
                            known_setlist_norm = _norm_song_key("\n".join(parts))
                        break
            except Exception:
                known_setlist_norm = ""

        req_by_idx = {int(it["index"]): it for it in req_items}
        seen_title_first: dict[str, tuple[int, float]] = {}
        dup_suspect_ids: set[int] = set()
        for idx, clip in unnamed:
            if id(clip) in removed_ids:
                continue
            cur_t = str(clip.title or "").strip()
            if not cur_t or is_default_song_placeholder_title(cur_t):
                continue
            nk = _norm_song_key(cur_t)
            if not nk:
                continue
            reason_txt = str(clip.reason or "")
            is_low_conf = "[低信心]" in reason_txt
            is_frames_inconsistent = "[雙圖不一致]" in reason_txt
            in_known_setlist = bool(known_setlist_norm and nk in known_setlist_norm)
            # (a) 低信心一律覆核；兩字短歌名僅在「不在章節／資訊欄歌單」且「雙圖讀到的不一致」時才送覆核
            is_short_suspect = (len(nk) <= 2) and (not in_known_setlist) and is_frames_inconsistent
            if is_low_conf or is_short_suspect:
                dup_suspect_ids.add(id(clip))
            if nk in seen_title_first:
                first_id, first_end = seen_title_first[nk]
                # 間隔 > 45 秒的重複歌名：把前後兩首都送副歌歌詞覆核（確保不論哪一首看錯都能糾正，若真重唱則兩首皆保留）
                if (float(clip.start_time) - first_end) > 45.0:
                    dup_suspect_ids.add(first_id)
                    dup_suspect_ids.add(id(clip))
            else:
                seen_title_first[nk] = (id(clip), float(clip.end_time))

        still_unnamed = [
            (idx, clip)
            for idx, clip in unnamed
            if id(clip) not in removed_ids
            and (is_default_song_placeholder_title(str(clip.title or "")) or id(clip) in dup_suspect_ids)
        ]
        if still_unnamed and song_lyrics_fallback:
            dup_cnt = sum(1 for _i, c in still_unnamed if id(c) in dup_suspect_ids)
            miss_cnt = len(still_unnamed) - dup_cnt
            self.set_progress(38.0, tr_log(f"Step 1: 副歌歌詞補救／覆核 {len(still_unnamed)} 首歌曲..."))
            self.log(
                tr_log(f"[歌詞補救] 第一輪有 {miss_cnt} 首未命中"
                + (f"、{dup_cnt} 首疑似誤抄重複歌名" if dup_cnt else "")
                + "，按需補轉中段 25 秒副歌歌詞進行二次確認...")
            )
            lyrics_reqs: List[dict[str, Any]] = []
            lyrics_engine_key = _resolve_asr_engine_key(asr_engine_lbl)
            for idx, clip in still_unnamed:
                dur = max(10.0, float(clip.end_time) - float(clip.start_time))
                l_start = int(float(clip.start_time) + dur * 0.32)
                l_dur = min(25, max(8, int(clip.end_time) - l_start))
                lyrics_txt = ""
                if media_path and media_path.is_file():
                    try:
                        # 唱歌含伴奏時必須關閉 VAD（否則 Silero VAD 會把歌聲誤濾為音樂）並自動偵測原唱語言（日／中／英／韓）
                        l_segs = transcribe_media_to_segments(
                            media_path,
                            engine=lyrics_engine_key,
                            model_size=srt_model_val,
                            ggml_cli_path=srt_ggml_cli,
                            ggml_model_path=srt_ggml_model,
                            language="",
                            initial_prompt="",
                            vad_filter=False,
                            start_sec=float(l_start),
                            duration_sec=float(l_dur),
                            cancel_event=self._step1_cancel_event,
                            log=None,
                            device=str(p.get("whisper_device", "auto") or "auto"),
                            device_state=device_state,
                        )
                        lyrics_txt = " / ".join(s.text.strip() for s in l_segs if s.text.strip())
                    except Exception:
                        lyrics_txt = ""
                if not lyrics_txt.strip():
                    lyrics_txt = _fetch_short_transcript(l_start, l_start + l_dur)
                if not lyrics_txt.strip():
                    continue
                orig_req = req_by_idx.get(idx, {})
                cur_t_str = str(clip.title or "").strip()
                lyrics_reqs.append({
                    "index": idx,
                    "start_label": format_seconds(int(clip.start_time)),
                    "end_label": format_seconds(int(clip.end_time)),
                    "first_round_title": "" if is_default_song_placeholder_title(cur_t_str) else cur_t_str,
                    "lyrics_transcript": lyrics_txt,
                    "pre_transcript": orig_req.get("pre_transcript", ""),
                    "post_transcript": orig_req.get("post_transcript", ""),
                })
            if cache_dirty:
                self._save_transcript_cache()
            if lyrics_reqs:
                rescue_map = identify_song_titles_by_lyrics_batch(
                    lyrics_reqs,
                    vod_title=vod_title,
                    streamer_memory_prompt=song_mem_prompt,
                    provider=provider,
                    api_key=api_key,
                    base_url=base_url,
                    model_order=model_order,
                    timeout_sec=ai_timeout_sec,
                    log=self.log,
                )

                rescue_hit = 0
                for idx, clip in still_unnamed:
                    if idx in rescue_map:
                        is_song, new_title, src_lbl = rescue_map[idx]
                        # 第二輪僅負責補救／覆核歌名，不因純音軌轉錄偶發幻覺（如「字幕感謝」）誤刪已確認歌曲
                        if not is_song:
                            continue
                        if new_title:
                            old_t = str(clip.title or "")
                            was_dup = id(clip) in dup_suspect_ids
                            clip.title = new_title
                            clip.punchline = new_title
                            tag = src_lbl or ("副歌歌詞覆核" if was_dup else "副歌歌詞補救")
                            if tag not in clip.reason:
                                clip.reason = f"{clip.reason}｜歌名來源：{tag}" if clip.reason else f"歌名來源：{tag}"
                            if not was_dup:
                                hit_cnt += 1
                            rescue_hit += 1
                            if was_dup and _norm_song_key(old_t) != _norm_song_key(new_title):
                                self.log(tr_log(f"  -> [歌詞覆核 歌{idx:02d}] 已將重複歌名「{old_t}」修正為：{new_title}（{tag}）"))
                            else:
                                self.log(tr_log(f"  -> [歌詞補救 歌{idx:02d}] 辨識歌名：{new_title}（{tag}）"))
                self.log(tr_log(f"[歌詞補救] 完成：成功處理 {rescue_hit}/{len(lyrics_reqs)} 首。"))
            else:
                self.log(tr_log("[歌詞補救] 無法從音軌擷取到有效副歌歌詞文字，保留原命名。"))

        if removed_ids:
            song_clips[:] = [c for c in song_clips if id(c) not in removed_ids]
            self._song_exclude_intervals = [(int(c.start_time), int(c.end_time)) for c in song_clips]
            # 重新整理剩餘未命名歌曲的編號，避免出現跳號
            seq_no = 1
            for c in song_clips:
                if is_default_song_placeholder_title(str(c.title or "")):
                    c.title = format_default_song_title(seq_no, ui_language=eff_ui_lang)
                seq_no += 1
            self.log(tr_log(f"[歌名辨識] 已自動剔除 {len(removed_ids)} 段待機／非歌曲畫面，剩餘 {len(song_clips)} 首歌曲。"))
        # 第二層保險：若相鄰兩段辨識出完全相同的歌名（且間隔 <= 45 秒、合併後 <= 9 分鐘），自動合併為完整單曲
        merged_same = 0
        if len(song_clips) >= 2:
            deduped: List[HighlightClip] = [song_clips[0]]
            for cur_c in song_clips[1:]:
                prev_c = deduped[-1]
                t1 = re.sub(r"\s+", "", str(prev_c.title or "")).lower()
                t2 = re.sub(r"\s+", "", str(cur_c.title or "")).lower()
                gap_s = float(cur_c.start_time) - float(prev_c.end_time)
                prev_dur = float(prev_c.end_time) - float(prev_c.start_time)
                cur_dur = float(cur_c.end_time) - float(cur_c.start_time)
                combined_dur = float(cur_c.end_time) - float(prev_c.start_time)
                # 僅在「至少其中一段像被腰斬（< 165s）且合併後不超過單曲長度（<= 360s）」時才合併；
                # 若兩段各自都已是完整歌曲長度（>= 165s），代表主播重唱不同版本／安可，保留兩支獨立切片！
                looks_like_split = (prev_dur < 165.0 or cur_dur < 165.0) and combined_dur <= 360.0
                if (
                    t1
                    and t1 == t2
                    and not is_default_song_placeholder_title(str(prev_c.title or ""))
                    and -5.0 <= gap_s <= 45.0
                    and looks_like_split
                ):
                    prev_c.end_time = max(prev_c.end_time, cur_c.end_time)
                    merged_same += 1
                    self.log(
                        tr_log(f"[歌回拆歌] 偵測到相鄰兩段同為「{prev_c.title}」（間隔 {max(0, int(gap_s))} 秒），"
                        f"已自動合併為完整單曲（{format_seconds(int(prev_c.start_time))} ~ {format_seconds(int(prev_c.end_time))}）。")
                    )
                else:
                    deduped.append(cur_c)
            if merged_same > 0:
                song_clips[:] = deduped
                self._song_exclude_intervals = [(int(c.start_time), int(c.end_time)) for c in song_clips]

        self.log(tr_log(f"[歌名辨識] 完成：成功辨識 {hit_cnt}/{max(0, len(unnamed) - len(removed_ids))} 首歌曲名稱。"))

    # --- Step 1 (1/2): Rust 熱點預篩（含音量峰值驗證 ＋ 小台／無彈幕自動音軌突波備援） ---
    def _do_rust_scan(self, params_override: Optional[dict[str, Any]] = None) -> bool:
        try:
            p = params_override or {}
            prog_cb = p.get("_progress_cb") or self.set_progress
            whisper_device_state = {"device": str(p.get("whisper_device", "auto") or "auto")}
            self.after(0, self._save_config)
            prog_cb(10.0, tr_log("Step 1: 分析彈幕與音軌熱點中..."))
            chat_str = str(p["chat_path"] if "chat_path" in p else self.chat_var.get()).strip()
            chat_path = Path(chat_str) if chat_str else Path()
            has_chat = chat_path.is_file()

            if not params_override and not self._batch_running:
                self._maybe_auto_apply_preset_for_title(self.vod_title_var.get().strip())
            mult = float(p["multiplier"] if "multiplier" in p else self.multiplier_var.get())
            top_k = int(p["top_k"] if "top_k" in p else self.top_k_var.get())
            merge_gap = int(p["merge_gap"] if "merge_gap" in p else self.merge_gap_var.get())
            use_audio = True
            video_str = str(p["video_path"] if "video_path" in p else self.video_var.get()).strip()
            video_path = Path(video_str) if video_str else None
            has_video = bool(video_path and video_path.is_file())
            if has_video and video_path is not None:
                self._register_external_vod_file(video_path)

            if not has_chat and not has_video and not self._current_heatmap:
                self.log(tr_log("[錯誤] 找不到彈幕檔案，且未載入有效的直播影片，無法執行熱點預篩。"))
                self.set_progress(0.0, tr_log("Step 1 熱點預篩失敗"))
                return False

            chat_lines = count_chat_lines(chat_path, limit=120) if has_chat else 0
            raw: List[tuple[int, int, List[str]]] = []
            self.clusters = []
            self._detected_song_clips = []
            self._song_exclude_intervals = []

            # 若模式為「歌曲 ＋ 雜談精華」或「僅拆歌曲」，先偵測歌曲區間並鎖定為排斥區間（避免重複計算）
            split_songs, songs_only = self._get_song_split_flags(p)
            if split_songs:
                self.set_progress(16.0, tr_log("Step 1: 偵測歌回歌曲區間中..."))
                song_media: Optional[Path] = video_path if (has_video and video_path is not None) else None
                probe_dir = chat_path.parent if has_chat else (video_path.parent if video_path else None)
                if song_media is None and probe_dir is not None and probe_dir.is_dir():
                    for ext in ("*.m4a", "*.webm", "*.opus", "*.mp3", "*.wav", "*.mp4"):
                        found_m = next(probe_dir.glob(ext), None)
                        if found_m and found_m.is_file():
                            song_media = found_m
                            break
                eff_vod_url_s = str(p["vod_url"] if "vod_url" in p else self._current_vod_url).strip()
                eff_vod_folder_s = str(p["vod_folder"] if "vod_folder" in p else self._current_vod_folder).strip()
                if song_media is None and eff_vod_url_s:
                    self.log(tr_log("[歌回拆歌] 免載模式尚未下載音訊，正在自動補抓輕量純音訊供歌曲偵測..."))
                    try:
                        dl_dir = probe_dir if (probe_dir and probe_dir.is_dir()) else self._get_current_vod_asset_dir(params_override=p)
                        aud_file = download_vod_audio_only(
                            url=eff_vod_url_s,
                            output_dir=dl_dir,
                            prefix=eff_vod_folder_s or dl_dir.name,
                            cookies_from_browser=self._get_selected_browser(params_override=p) or None,
                            log=self.log,
                        )
                        if aud_file and aud_file.is_file():
                            song_media = aud_file
                            self.after(0, lambda p=aud_file: self._set_preview_media_source(p))
                    except Exception as exc:
                        self.log(tr_log(f"[歌回拆歌] 補抓輕量純音訊失敗：{exc}"))

                try:
                    from song_detector import detect_song_segments
                    from song_detector import format_song_source_note
                    eff_ui_lang_scan = str(p.get("ui_language") or "").strip() or get_language()
                    song_dur = get_video_duration(song_media) if (song_media and song_media.is_file()) else (self._cached_video_duration or None)
                    detected_songs = detect_song_segments(
                        media_path=song_media,
                        info_probe_path=video_path or (chat_path if has_chat else song_media),
                        video_duration=song_dur,
                        ffmpeg_bin=get_ffmpeg_bin(),
                        log=self.log,
                        ui_language=eff_ui_lang_scan,
                        progress_cb=lambda pct, msg: prog_cb(16.0 + max(0.0, min(100.0, pct)) * 0.24, msg),
                    )
                except Exception as exc:
                    detected_songs = []
                    self.log(tr_log(f"[歌回拆歌] 歌曲偵測失敗（改以一般流程繼續）：{exc}"))

                if detected_songs:
                    skipped_old_songs = 0
                    eff_ui_lang_scan = str(p.get("ui_language") or "").strip() or get_language()
                    song_setup_lbl = {
                        "en": "Karaoke Song",
                        "ja": "歌枠ソング",
                        "ko": "노래방 곡",
                    }.get(eff_ui_lang_scan, "歌回歌曲")
                    for s_seg in detected_songs:
                        self._song_exclude_intervals.append((int(s_seg.start_sec), int(s_seg.end_sec)))
                        song_clip = HighlightClip(
                            is_highlight=True,
                            start_time=float(s_seg.start_sec),
                            end_time=float(s_seg.end_sec),
                            title=s_seg.title,
                            reason=s_seg.note or format_song_source_note("default", ui_language=eff_ui_lang_scan),
                            peak_sec=int((s_seg.start_sec + s_seg.end_sec) // 2),
                            setup=song_setup_lbl,
                            punchline=s_seg.title,
                            selected=True,
                            clip_type="song",
                        )
                        if self._existing_clip_intervals and is_clip_overlapping_existing(song_clip, self._existing_clip_intervals):
                            skipped_old_songs += 1
                            continue
                        self._detected_song_clips.append(song_clip)
                    self.log(
                        tr_log(f"[歌回拆歌] 已鎖定 {len(self._song_exclude_intervals)} 個歌曲區間"
                        f"（本次新增 {len(self._detected_song_clips)} 首"
                        + (f"，略過既有 {skipped_old_songs} 首" if skipped_old_songs else "")
                        + "），後續雜談熱點將自動避開歌曲區間不重複計算。")
                    )
                    for si, sc in enumerate(self._detected_song_clips, start=1):
                        self.log(
                            tr_log(f"  [歌{si:02d}] {sc.title} | "
                            f"{format_seconds(int(sc.start_time))} ~ {format_seconds(int(sc.end_time))} "
                            f"({int(sc.end_time - sc.start_time)}s)")
                        )
                    # 自動辨識未命名歌曲的歌名（1 為主：畫面截圖；3 為輔：開唱前 20 秒報歌名逐字稿）
                    sub_str_s = str(p["subtitle_path"] if "subtitle_path" in p else self.sub_var.get()).strip()
                    sub_p_s = Path(sub_str_s) if sub_str_s else None
                    self._identify_detected_song_titles(
                        self._detected_song_clips,
                        media_path=video_path if (has_video and video_path is not None) else song_media,
                        sub_path=sub_p_s if (sub_p_s and sub_p_s.is_file()) else None,
                        params_override=p,
                        device_state=whisper_device_state,
                    )

                if songs_only:
                    self.after(0, self._redraw_overview_timeline)
                    if self._detected_song_clips:
                        self.clips = sorted(self._detected_song_clips, key=lambda c: (c.start_time, c.end_time))
                        self._selected_clip_idx = 0
                        self.after(0, lambda: self._refresh_clip_tree(sync_sheet=False))
                        self.after(0, self._sync_ui_button_states)
                        self.set_progress(100.0, tr_log(f"Step 1 僅拆歌曲完成（已載入 {len(self.clips)} 首歌曲，可直接 Step 2 切片）"))
                        self.log(
                            tr_log(f"=== Step 1 僅拆歌曲模式完成：已直接載入 {len(self.clips)} 首歌曲至清單，"
                            f"可直接點「Step 2: 開始無損切片」（無需再按 Step 1） ===")
                        )
                        return True
                    self.set_progress(100.0, tr_log("Step 1 僅拆歌曲完成（未偵測到新歌曲）"))
                    self.log(tr_log("=== Step 1 僅拆歌曲模式完成：未偵測到符合條件的新歌曲區間 ==="))
                    return False

            if has_chat and chat_lines > 0:
                raw = scan_hotspots_dynamic(chat_path, multiplier=mult, top_k=max(40, top_k * 5))
                self.set_progress(45.0, tr_log("Step 1: 合併相鄰彈幕熱點中..."))
                if use_audio and has_video and video_path is not None:
                    candidates = merge_hotspots(raw, merge_gap_sec=merge_gap, top_k=max(top_k * 2, 16))
                    if self._song_exclude_intervals:
                        candidates, _ = filter_new_hotspots(candidates, self._song_exclude_intervals, margin_sec=8)
                    if candidates:
                        self.set_progress(65.0, tr_log(f"Step 1: FFmpeg 主播音量峰值驗證 ({len(candidates)} 個候選)..."))
                        self.clusters = rerank_clusters_with_audio(candidates, video_path=video_path, top_k=top_k, log=self.log)
                    else:
                        self.clusters = []
                else:
                    self.clusters = merge_hotspots(raw, merge_gap_sec=merge_gap, top_k=top_k)

            # 若影片附帶 YouTube「最多人重播」熱力圖，融合加權既有熱點並補入高重播片段
            hm_probe_src = video_path if (has_video and video_path is not None) else (chat_path.parent if has_chat else None)
            if hm_probe_src is not None:
                loaded_hm = load_youtube_heatmap(hm_probe_src)
                if loaded_hm:
                    self._current_heatmap = loaded_hm
            if self._current_heatmap:
                self.set_progress(74.0, tr_log("Step 1: 融合 YouTube 重播熱力圖中..."))
                self.clusters, hm_added = fuse_heatmap_into_clusters(
                    self.clusters,
                    self._current_heatmap,
                    top_k=top_k,
                    merge_gap_sec=merge_gap,
                )
                self.log(
                    tr_log(f"[YouTube 熱力圖] 已融合 {len(self._current_heatmap)} 段重播熱力曲線，"
                    f"補入 {hm_added} 個高重播候選熱點（合計 {len(self.clusters)} 個）。")
                )

            # 排除落在歌回歌曲區間內的熱點（避免歌曲與雜談重複計算）
            if self._song_exclude_intervals and self.clusters:
                self.clusters, song_masked = filter_new_hotspots(self.clusters, self._song_exclude_intervals, margin_sec=8)
                if song_masked:
                    self.log(
                        tr_log(f"[歌回互斥] 已自動排除 {len(song_masked)} 個落在歌曲區間內的彈幕／熱力圖熱點"
                        f"（剩餘 {len(self.clusters)} 個純雜談候選熱點）。")
                    )

            # 小台彈幕稀少或完全無彈幕時，自動啟動全片音軌突波備援
            min_expected = max(2, top_k // 3)
            need_audio_fallback = has_video and (
                not has_chat
                or chat_lines < 80
                or (len(self.clusters) < min_expected and not self._song_exclude_intervals)
            )
            if need_audio_fallback and video_path is not None:
                reason_msg = (
                    "未偵測到彈幕檔"
                    if not has_chat
                    else f"彈幕稀少（有效行數 < 80 或僅 {len(self.clusters)} 個熱點）"
                )
                self.log(tr_log(f"[自動備援] {reason_msg}，啟動全片 FFmpeg 音軌音量突波掃描..."))
                prog_cb(80.0, tr_log("Step 1: 全片音軌突波備援掃描中..."))
                audio_raw = scan_audio_hotspots(
                    video_path,
                    bucket_sec=5,
                    top_k=max(30, top_k * 4),
                    log=self.log,
                    progress_cb=lambda pct, msg: prog_cb(80.0 + max(0.0, min(100.0, pct)) * 0.18, msg),
                )
                audio_clusters = merge_hotspots(audio_raw, merge_gap_sec=merge_gap, top_k=top_k)
                if self._song_exclude_intervals and audio_clusters:
                    audio_clusters, _ = filter_new_hotspots(audio_clusters, self._song_exclude_intervals, margin_sec=8)
                before_cnt = len(self.clusters)
                self.clusters = merge_audio_fallback_clusters(
                    self.clusters,
                    audio_clusters,
                    merge_gap_sec=merge_gap,
                    top_k=top_k,
                )
                added_cnt = len(self.clusters) - before_cnt
                self.log(tr_log(f"[自動備援] 已透過音軌突波補入 {added_cnt} 個候選熱點（合計 {len(self.clusters)} 個）。"))

            self.after(0, self._redraw_overview_timeline)
            song_suffix = f" ＋ {len(self._detected_song_clips)} 首歌曲" if self._detected_song_clips else ""
            prog_cb(100.0, tr_log(f"Step 1 熱點預篩完成（Top-{len(self.clusters)} 熱點{song_suffix}）"))
            self.log(tr_log(f"=== Step 1 熱點預篩完成（倍數 {mult}x）：彈幕原始 {len(raw)} 區間 -> 精選 Top-{len(self.clusters)} 雜談熱點{song_suffix} ==="))
            for i, c in enumerate(self.clusters, start=1):
                vol_info = (
                    f" | 音量 均{c.audio_mean_db:.1f}/峰{c.audio_peak_db:.1f}dB"
                    if (c.audio_mean_db is not None and c.audio_peak_db is not None)
                    else ""
                )
                hm_info = (
                    f" | 重播熱度 {int(round(c.heatmap_score * 100))}%"
                    if c.heatmap_score is not None and c.heatmap_score > 0
                    else ""
                )
                self.log(
                    tr_log(f"  [{i:02d}] 峰值 {format_seconds(c.peak_sec)} (綜合分 {c.peak_count}) | "
                    f"區間 {format_seconds(c.start_sec)} ~ {format_seconds(c.end_sec)}{vol_info}{hm_info}")
                )
            return bool(self.clusters or self._detected_song_clips)
        except Exception as exc:
            self.set_progress(0.0, tr_log("Step 1 熱點預篩發生錯誤"))
            self.log(tr_log(f"[錯誤] Rust 預篩失敗：{exc}"))
            return False

    def _get_target_clip_dir(
        self,
        out_dir_override: Optional[Path] = None,
        params_override: Optional[dict[str, Any]] = None,
    ) -> Path:
        if out_dir_override is not None:
            return out_dir_override
        p = params_override or {}
        if "clips_base_dir" in p:
            base_out_dir = Path(str(p["clips_base_dir"] or "").strip() or "clips")
        else:
            base_out_dir = Path(self.out_dir_var.get().strip() or "clips")
        video_str = str(p["video_path"] if "video_path" in p else self.video_var.get()).strip()
        video_path = Path(video_str) if video_str else None
        vod_folder = str(p["vod_folder"] if "vod_folder" in p else self._current_vod_folder).strip()
        vod_title = str(p["vod_title"] if "vod_title" in p else self.vod_title_var.get()).strip()
        return resolve_clip_subfolder(
            base_output_dir=base_out_dir,
            vod_folder_name=vod_folder,
            video_path=video_path,
            vod_title=vod_title,
        )

    def _ask_duplicate_clip_mode(
        self,
        clip_dir: Path,
        existing_count: int,
        skipped_hist_count: int = 0,
    ) -> tuple[str, bool]:
        """執行緒安全地跳出重複直播警告視窗，回傳 (mode, skip_prev_ignored)"""
        result_holder: List[Any] = ["cancel", True]
        done_evt = threading.Event()

        def _show_dialog() -> tk.Toplevel:
            win = tk.Toplevel(self)
            win.title(tr_text("偵測到已處理過的直播"))
            win.transient(self)
            win.grab_set()

            dir_str = str(clip_dir)
            if len(dir_str) > 92:
                dir_str = dir_str[:38] + " ... " + dir_str[-49:]
            batch_hint = "\n（批次排程中：本次選擇將自動套用於後續所有重複的直播）" if self._batch_running else ""
            msg = (
                f"警告：這場直播已經有 {existing_count} 支拆好的精華片段！\n"
                f"位置：{dir_str}\n\n"
                "請選擇處理方式：\n"
                "• 保留舊片，僅補抓新片段：跳過已切過的時間段，讓 AI 專心處理新熱點\n"
                f"• 刪除舊 Clip 全部重跑：清空舊片段與略過紀錄，完整重新分析與切片{batch_hint}"
            )

            btn_row = ttk.Frame(win)
            btn_row.pack(side="bottom", fill="x", padx=16, pady=(6, 12))

            skip_hist_var = tk.BooleanVar(value=True)
            if skipped_hist_count > 0:
                ttk.Checkbutton(
                    win,
                    text=f"同時跳過上次 AI 已略過的 {skipped_hist_count} 個片段（如打招呼／降落；想重審請取消勾選）",
                    variable=skip_hist_var,
                ).pack(side="bottom", anchor="w", padx=16, pady=(0, 6))

            ttk.Label(win, text=msg, justify="left", wraplength=510).pack(side="top", anchor="w", padx=16, pady=(14, 8))

            def _choose(val: str) -> None:
                result_holder[0] = val
                result_holder[1] = bool(skip_hist_var.get())
                win.destroy()
                done_evt.set()

            win.protocol("WM_DELETE_WINDOW", lambda: _choose("cancel"))
            ttk.Button(btn_row, text="保留舊片，只補新片段（推薦）", command=lambda: _choose("incremental")).pack(side="left", padx=(0, 6))
            ttk.Button(btn_row, text="刪除舊 Clip 全部重跑", command=lambda: _choose("overwrite")).pack(side="left", padx=6)
            ttk.Button(btn_row, text="取消", command=lambda: _choose("cancel")).pack(side="right")
            self._fit_dialog_to_content(win, min_w=540, min_h=225)
            return win

        if threading.current_thread() is threading.main_thread():
            dlg = _show_dialog()
            self.wait_window(dlg)
        else:
            self.after(0, _show_dialog)
            done_evt.wait()
        return str(result_holder[0]), bool(result_holder[1])

    def _prepare_duplicate_clip_policy(
        self,
        out_dir_override: Optional[Path] = None,
        background: bool = False,
        params_override: Optional[dict[str, Any]] = None,
    ) -> bool:
        """檢查目標精華資料夾是否已有既有 clip，依使用者選擇決定增量補抓、全刪覆蓋或取消"""
        clip_dir = self._get_target_clip_dir(out_dir_override, params_override=params_override)
        existing_mp4s, intervals, next_idx = scan_existing_clips(clip_dir)
        if not existing_mp4s:
            self._existing_clip_intervals = []
            self._clip_start_index = 1
            return True

        skipped_hist = load_skipped_history(clip_dir)
        if background:
            choice, skip_prev_ignored = "incremental", True
            self.log(tr_log(f"[背景自動套用] 偵測到既有精華，採用增量補抓並略過先前已略過區間：{clip_dir}"))
        elif self._batch_running and self._batch_dup_clip_choice is not None:
            choice, skip_prev_ignored = self._batch_dup_clip_choice
            self.log(tr_log(f"[批次自動套用] 沿用首次重複直播選擇（模式：{choice}，跳過舊略過：{'是' if skip_prev_ignored else '否'}）"))
        else:
            choice, skip_prev_ignored = self._ask_duplicate_clip_mode(clip_dir, len(existing_mp4s), len(skipped_hist))
            if self._batch_running:
                self._batch_dup_clip_choice = (choice, skip_prev_ignored)
        if choice == "cancel":
            self.log(tr_log(f"[取消] 偵測到 {clip_dir.name} 已有 {len(existing_mp4s)} 支精華，已取消重複處理。"))
            return False
        if choice == "overwrite":
            deleted = delete_existing_clips(existing_mp4s)
            clear_skipped_history(clip_dir)
            self._existing_clip_intervals = []
            self._clip_start_index = 1
            self.log(tr_log(f"[覆蓋重跑] 已刪除 {deleted} 支舊精華片段並清除舊略過紀錄（{clip_dir}），將重新完整處理。"))
            return True

        # incremental：保留舊片，僅補抓新熱點（可選擇是否同時跳過上次 AI 已略過區間）
        combined_intervals = list(intervals)
        if skip_prev_ignored and skipped_hist:
            combined_intervals.extend(skipped_hist)
            hist_note = f"，並同步跳過上次 AI 已略過的 {len(skipped_hist)} 個區間"
        elif skipped_hist:
            hist_note = f"（未勾選跳過略過紀錄，上次被略過的 {len(skipped_hist)} 個區間將重新送審）"
        else:
            hist_note = ""

        self._existing_clip_intervals = combined_intervals
        self._clip_start_index = next_idx
        self.log(
            tr_log(f"[增量補抓] 保留 {len(existing_mp4s)} 支既有片段（已涵蓋 {len(intervals)} 個區間）{hist_note}，"
            f"新片自第 {next_idx:02d} 支起編號。")
        )
        return True

    # --- Step 1 (2/2): 局部轉錄與 AI 精華分析 ---
    def _do_gemini_analysis(
        self,
        params_override: Optional[dict[str, Any]] = None,
        clip_dir_override: Optional[Path] = None,
        allow_hotspot_fallback: bool = False,
    ) -> bool:
        p = params_override or {}
        whisper_device_state = {"device": str(p.get("whisper_device", "auto") or "auto")}
        song_clips = list(self._detected_song_clips or [])
        if not self.clusters and not song_clips:
            self.log(tr_log("[提示] 沒有可用的熱點或歌曲清單，請先完成 Step 1 熱點預篩。"))
            return False

        video_str = str(p["video_path"] if "video_path" in p else self.video_var.get()).strip()
        sub_str = str(p["subtitle_path"] if "subtitle_path" in p else self.sub_var.get()).strip()
        video_path = Path(video_str) if video_str else None
        sub_path = Path(sub_str) if sub_str else None
        model_name = str(p["model_name"] if "model_name" in p else self.model_var.get()).strip() or "gemini-3.5-flash-lite"

        # 增量補抓模式：在跑 Whisper 與 Gemini 之前，先濾掉已切過的時間熱點，省時又省 API 額度
        target_clusters = list(self.clusters)
        if self._existing_clip_intervals and target_clusters:
            target_clusters, covered_clusters = filter_new_hotspots(target_clusters, self._existing_clip_intervals)
            if covered_clusters:
                self.log(
                    tr_log(f"[增量補抓] 已跳過 {len(covered_clusters)} 個與既有片段重疊的熱點，"
                    f"剩餘 {len(target_clusters)} 個新熱點交由 Whisper 與 Gemini 處理。")
                )

        if not target_clusters:
            if song_clips:
                self.clips = sorted(song_clips, key=lambda c: (c.start_time, c.end_time))
                self.after(0, lambda: self._refresh_clip_tree(sync_sheet=False))
                self.set_progress(100.0, tr_log(f"Step 1 完成（共 {len(self.clips)} 首歌曲，無額外雜談熱點）"))
                self.log(tr_log(f"=== Step 1 完成：已直接載入 {len(self.clips)} 首偵測歌曲（無需重複呼叫 AI） ==="))
                return True
            self.set_progress(100.0, tr_log("Step 1 完成（無新增熱點）"))
            self.log(tr_log("=== 本次所有熱點皆已存在於既有精華中，無需重複呼叫 AI！ ==="))
            return False

        cur_prov = str(p["provider"] if "provider" in p else self.llm_provider_var.get()).strip() or LLM_PROVIDER_GEMINI
        cur_burl = str(p["base_url"] if "base_url" in p else self.llm_base_url_var.get()).strip() or DEFAULT_OPENAI_BASE_URL
        llm_ready, llm_unavail_reason = ClipperApp._check_llm_availability(self, params_override=p)
        use_hotspot_only = bool(p.get("hotspot_only_mode")) or (allow_hotspot_fallback and not llm_ready)
        if use_hotspot_only:
            eff_ui_lang = str(p.get("ui_language") or "").strip() or get_language()
            reason_code = str(p.get("hotspot_only_reason") or llm_unavail_reason or "missing_gemini_key")
            if reason_code == "local_only_blocked":
                self.log(t_for_lang("log.hotspot_only_local_only", eff_ui_lang))
            else:
                self.log(t_for_lang("log.hotspot_only_no_key", eff_ui_lang))
            before_sec = max(0, int(p["before_sec"] if "before_sec" in p else self.before_sec_var.get()))
            after_sec = max(0, int(p["after_sec"] if "after_sec" in p else self.after_sec_var.get()))
            merge_gap = max(0, int(p["merge_gap"] if "merge_gap" in p else self.merge_gap_var.get()))
            eff_dur: Optional[float] = None
            if video_path is not None and video_path.is_file():
                eff_dur = get_video_duration(video_path)
            if not eff_dur or eff_dur <= 0:
                eff_dur = self._cached_video_duration or (
                    self._get_overview_total_sec() if hasattr(self, "_get_overview_total_sec") else 0.0
                ) or None
            hotspot_clips = build_hotspot_only_clips(
                target_clusters,
                before_sec=before_sec,
                after_sec=after_sec,
                merge_gap_sec=merge_gap,
                video_duration=eff_dur,
                existing_intervals=self._existing_clip_intervals,
                song_exclude_intervals=self._song_exclude_intervals,
                ui_language=eff_ui_lang,
            )
            combined_clips = list(song_clips) + list(hotspot_clips)
            combined_clips.sort(key=lambda c: (c.start_time, c.end_time))
            self.clips = combined_clips
            self._selected_clip_idx = 0 if combined_clips else None
            self.after(0, lambda: self._refresh_clip_tree(sync_sheet=False))
            if hasattr(self, "_redraw_overview_timeline"):
                self.after(0, self._redraw_overview_timeline)
            if hasattr(self, "_sync_ui_button_states"):
                self.after(0, self._sync_ui_button_states)
            if song_clips:
                summary_lbl = t_for_lang(
                    "hotspot_only.summary_songs_and_clips",
                    eff_ui_lang,
                    songs=len(song_clips),
                    clips=len(hotspot_clips),
                )
            else:
                summary_lbl = t_for_lang(
                    "hotspot_only.summary_clips_only",
                    eff_ui_lang,
                    clips=len(hotspot_clips),
                )
            self.set_progress(100.0, t_for_lang("progress.hotspot_only_done", eff_ui_lang, summary=summary_lbl))
            self.log(t_for_lang("log.hotspot_only_done", eff_ui_lang, summary=summary_lbl))
            return bool(combined_clips)

        if ClipperApp._is_cloud_llm_blocked(self, cur_prov, cur_burl, model_name, params_override=p):
            self.log(
                tr_log("[🔒 僅本機模式] 已阻擋將直播逐字稿送往雲端 AI（會限內容保護）。\n"
                "請至「AI 設定」切換為本機 Ollama / LM Studio（localhost），或取消勾選頂部「🔒 僅本機模式」。")
            )
            self.set_progress(0.0, tr_log("🔒 僅本機模式已攔截雲端 AI"))
            return False

        total = len(target_clusters)

        self.set_progress(0.0, tr_log(f"Step 1: 準備逐字稿 0/{total}"))
        self.log(tr_log(f"=== 開始 Gemini AI 批次分析（共 {total} 個熱點，首選模型：{model_name}）==="))

        before_sec = max(0, int(p["before_sec"] if "before_sec" in p else self.before_sec_var.get()))
        after_sec = max(0, int(p["after_sec"] if "after_sec" in p else self.after_sec_var.get()))

        # 保底：免載整片模式下若無可用 CC 字幕且尚無本機音訊／影片檔，先自動補抓輕量純音訊供 Whisper 轉錄
        if (sub_path is None or not sub_path.is_file()) and (video_path is None or not video_path.is_file()):
            chat_str = str(p["chat_path"] if "chat_path" in p else self.chat_var.get()).strip()
            chat_p = Path(chat_str) if chat_str else None
            chat_parent = chat_p.parent if (chat_p and chat_p.is_file()) else self._get_current_vod_asset_dir(params_override=p)
            eff_vod_url_g = str(p["vod_url"] if "vod_url" in p else self._current_vod_url).strip()
            eff_vod_folder_g = str(p["vod_folder"] if "vod_folder" in p else self._current_vod_folder).strip()
            # 先找同資料夾是否已有先抓好的輕量純音訊檔
            found_aud = find_vod_audio_fallback(
                chat_parent, eff_vod_folder_g or chat_parent.name
            )
            if found_aud is not None:
                video_path = found_aud
                self.log(t("log.cloud_audio_fallback_reuse", name=found_aud.name))
            if (video_path is None or not video_path.is_file()) and eff_vod_url_g:
                self.set_progress(5.0, tr_log("Step 1: 無字幕，正在補抓輕量純音訊供 Whisper..."))
                self.log(t("log.cloud_audio_fallback_nocc"))
                try:
                    aud_file = download_vod_audio_only(
                        url=eff_vod_url_g,
                        output_dir=chat_parent,
                        prefix=eff_vod_folder_g or chat_parent.name,
                        cookies_from_browser=(self._get_selected_browser(params_override=p) or None),
                        log=self.log,
                    )
                    if aud_file and aud_file.is_file():
                        video_path = aud_file
                        self.after(0, lambda p=aud_file: self._set_preview_media_source(p))
                except Exception as exc:
                    self.log(tr_log(f"[警告] 補抓輕量純音訊失敗：{exc}"))

        batch_items: List[tuple[int, HotspotCluster, str]] = []
        cache_dirty = False
        for idx, cluster in enumerate(target_clusters, start=1):
            if self._step1_cancel_event.is_set():
                if cache_dirty:
                    self._save_transcript_cache()
                self.set_progress(0.0, tr_log("Step 1 已停止"))
                self.log(tr_log("=== Step 1 局部轉錄與 AI 分析已由使用者停止 ==="))
                return False
            try:
                _gem_prog_cb = p.get("_progress_cb") or self.set_progress
                _gem_prog_cb(((idx - 1) / total) * 70.0, tr_log(f"Step 1: 取得逐字稿 {idx}/{total}"))
                win_start = max(0, cluster.start_sec - before_sec)
                win_end = cluster.end_sec + after_sec
                _step_b_engine = _resolve_asr_engine_key(p["asr_engine_label"] if "asr_engine_label" in p else self.tab1_asr_engine_lbl_var.get())
                _step_b_model = str(p["srt_model"] if "srt_model" in p else self.srt_model_var.get()).strip() or "large-v3-turbo"
                _step_b_lang = _resolve_asr_lang_code(p["srt_lang_label"] if "srt_lang_label" in p else self.srt_lang_lbl_var.get())
                _step_b_ggml_cli = str(p["srt_ggml_cli"] if "srt_ggml_cli" in p else self.srt_ggml_cli_var.get()).strip()
                _step_b_ggml_model = str(p["srt_ggml_model"] if "srt_ggml_model" in p else self.srt_ggml_model_var.get()).strip()
                _step_b_ai_sel = bool(p["glossary_ai_select"] if "glossary_ai_select" in p else self.glossary_ai_select_var.get())
                _step_b_meta_st, _step_b_meta_gt = self.get_vod_meta_tags(
                    str(p["vod_folder"] if "vod_folder" in p else self._current_vod_folder),
                    title=str(p["vod_title"] if "vod_title" in p else self.vod_title_var.get()).strip(),
                    uploader=str(p["vod_uploader"] if "vod_uploader" in p else self._current_vod_uploader),
                )
                _step_b_gloss_sig = json.dumps(
                    {
                        "groups": self.whisper_glossary_groups or [],
                        "ai_select": _step_b_ai_sel,
                        "streamers": list(_step_b_meta_st),
                        "game_tags": list(_step_b_meta_gt),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
                cache_key = make_transcript_cache_key(
                    video_path or sub_path,
                    win_start,
                    win_end,
                    engine=_step_b_engine,
                    model_size=_step_b_model,
                    language=_step_b_lang,
                    glossary_sig=_step_b_gloss_sig,
                )
                if cache_key in self.transcript_cache:
                    source, transcript = self.transcript_cache[cache_key]
                    self.log(tr_log(f"[{idx:02d}] 命中本機快取逐字稿（{win_start}s~{win_end}s，來源：{source}，{len(transcript)} 字元）"))
                else:
                    if "_step_b_init_prompt" not in locals():
                        vod_st, vod_gt = self.get_vod_meta_tags(
                            str(p["vod_folder"] if "vod_folder" in p else self._current_vod_folder),
                            title=str(p["vod_title"] if "vod_title" in p else self.vod_title_var.get()).strip(),
                            uploader=str(p["vod_uploader"] if "vod_uploader" in p else self._current_vod_uploader),
                        )
                        _step_b_groups = self._select_glossary_for_context(
                            title=str(p["vod_title"] if "vod_title" in p else self.vod_title_var.get()).strip(),
                            uploader=str(p["vod_uploader"] if "vod_uploader" in p else self._current_vod_uploader),
                            filename=video_path.name if video_path else "",
                            streamers=vod_st,
                            game_tags=vod_gt,
                            log=self.log,
                            params_override=p,
                        )
                        _step_b_init_prompt = self._build_whisper_initial_prompt(
                            lang_code=_step_b_lang,
                            selected_groups=_step_b_groups,
                            title_override=str(p["vod_title"] or "") if "vod_title" in p else None,
                            uploader_override=str(p["vod_uploader"] if "vod_uploader" in p else self._current_vod_uploader),
                        )
                    _step_b_engine = _resolve_asr_engine_key(p["asr_engine_label"] if "asr_engine_label" in p else self.tab1_asr_engine_lbl_var.get())
                    _step_b_pairs = self._get_glossary_translation_pairs(
                        target_lang=_step_b_lang if _step_b_lang in ("ja", "en", "ko", "yue", "id", "de", "fr", "zh-CN") else "zh-TW",
                        strict_lang_only=True,
                        selected_groups=_step_b_groups,
                    )
                    source, transcript = get_transcript_for_window(
                        video_path=video_path,
                        subtitle_path=sub_path,
                        win_start=win_start,
                        win_end=win_end,
                        whisper_model=_step_b_model,
                        log=self.log,
                        initial_prompt=_step_b_init_prompt,
                        engine=_step_b_engine,
                        language=_step_b_lang,
                        glossary_pairs=_step_b_pairs,
                        device=str(p.get("whisper_device", "auto") or "auto"),
                        device_state=whisper_device_state,
                        ggml_cli_path=_step_b_ggml_cli,
                        ggml_model_path=_step_b_ggml_model,
                    )
                    self.transcript_cache[cache_key] = [source, transcript]
                    cache_dirty = True
                    self.log(tr_log(f"[{idx:02d}] 取得逐字稿（{win_start}s~{win_end}s，來源：{source}，{len(transcript)} 字元）"))
                batch_items.append((idx, cluster, transcript))
            except Exception as exc:
                self.log(tr_log(f"[{idx:02d}] 取得逐字稿失敗：{exc}"))
        if cache_dirty:
            self._save_transcript_cache()

        if self._step1_cancel_event.is_set():
            self.set_progress(0.0, tr_log("Step 1 已停止"))
            self.log(tr_log("=== Step 1 已在送交 AI 前停止 ==="))
            return False

        if not batch_items:
            if song_clips:
                self.clips = sorted(song_clips, key=lambda c: (c.start_time, c.end_time))
                self.after(0, lambda: self._refresh_clip_tree(sync_sheet=False))
                self.set_progress(100.0, tr_log(f"Step 1 完成（共 {len(self.clips)} 首歌曲，雜談無可用逐字稿）"))
                self.log(tr_log(f"=== Step 1 完成：雜談熱點無可用逐字稿，已保留 {len(self.clips)} 首偵測歌曲 ==="))
                return True
            self.set_progress(0.0, tr_log("Step 1 失敗（無可用逐字稿）"))
            self.log(tr_log("=== 沒有任何可用逐字稿，無法送交 Gemini ==="))
            return False

        try:
            provider = str(p["provider"] if "provider" in p else self.llm_provider_var.get()).strip() or LLM_PROVIDER_GEMINI
            base_url = str(p["base_url"] if "base_url" in p else self.llm_base_url_var.get()).strip() or DEFAULT_OPENAI_BASE_URL
            fb_models = self._discovered_openai_models if provider == LLM_PROVIDER_OPENAI else self._discovered_gemini_models
            cur_streamers, cur_game_tags = self.get_vod_meta_tags(
                str(p["vod_folder"] if "vod_folder" in p else self._current_vod_folder),
                title=str(p["vod_title"] if "vod_title" in p else self.vod_title_var.get()).strip(),
                uploader=str(p["vod_uploader"] if "vod_uploader" in p else self._current_vod_uploader),
            )
            streamer_name = cur_streamers[0] if cur_streamers else self._get_current_streamer_name(params_override=p)
            eff_ui_lang = str(p.get("ui_language") or "").strip() or get_language()
            eff_ui_lang_low = eff_ui_lang.lower()
            mem_prompt = ""
            streamer_memory_enabled = bool(p["streamer_memory_enabled"] if "streamer_memory_enabled" in p else self.streamer_memory_enabled_var.get())
            if streamer_memory_enabled and (cur_streamers or cur_game_tags):
                mem_prompt = self.streamer_memory.build_multi_streamer_guidance_prompt(
                    cur_streamers,
                    game_tags=cur_game_tags,
                    ui_language=eff_ui_lang,
                )
                if mem_prompt:
                    who_txt = "、".join(cur_streamers) if cur_streamers else "本場直播"
                    tag_txt = f"｜標籤：{'、'.join(cur_game_tags)}" if cur_game_tags else ""
                    self.log(tr_log(f"[主播記憶] 已注入「{who_txt}」的專屬記憶與直播脈絡{tag_txt}。"))
            elif cur_game_tags or len(cur_streamers) >= 2:
                # 即使停用長期記憶，仍提供僅含名稱的出演名單與遊戲類型，幫助 AI 正確辨識多人與遊戲語境
                ctx_lines: List[str] = []
                if len(cur_streamers) >= 2:
                    if eff_ui_lang_low.startswith("en"):
                        ctx_lines.append(f"[Collab Cast]: {', '.join(cur_streamers)} (identify and spell each streamer's name accurately)")
                    elif eff_ui_lang_low.startswith("ja"):
                        ctx_lines.append(f"【コラボ出演者】：{'、'.join(cur_streamers)}（各配信者名を正確に区別・表記してください）")
                    elif eff_ui_lang_low.startswith("ko"):
                        ctx_lines.append(f"【합방 출연진】: {', '.join(cur_streamers)} (각 스트리머 이름을 정확히 구분해 표기하세요)")
                    else:
                        ctx_lines.append(f"【本場聯動出演名單】：{'、'.join(cur_streamers)}（請正確區分與拼寫各位主播名稱）")
                if cur_game_tags:
                    if eff_ui_lang_low.startswith("en"):
                        ctx_lines.append(f"[Game / Category Tags]: {', '.join(cur_game_tags)}")
                    elif eff_ui_lang_low.startswith("ja"):
                        ctx_lines.append(f"【ゲーム／配信タグ】：{'、'.join(cur_game_tags)}")
                    elif eff_ui_lang_low.startswith("ko"):
                        ctx_lines.append(f"【게임/방송 태그】: {', '.join(cur_game_tags)}")
                    else:
                        ctx_lines.append(f"【本場遊戲／類型標籤】：{'、'.join(cur_game_tags)}")
                mem_prompt = "\n".join(ctx_lines)

            # 專名詞庫注入 Step 2 AI 精華分析 Prompt（確保標題與摘要正確拼寫專有名詞與人名，且依目標語系格式化避免語言漂移）
            step2_glossary_prompt = ""
            if "_step_b_groups" not in locals():
                _step_b_groups = self._select_glossary_for_context(
                    title=str(p["vod_title"] if "vod_title" in p else self.vod_title_var.get()).strip(),
                    uploader=str(p["vod_uploader"] if "vod_uploader" in p else self._current_vod_uploader),
                    filename=video_path.name if video_path else "",
                    streamers=cur_streamers,
                    game_tags=cur_game_tags,
                    log=self.log,
                    params_override=p,
                )
            _g_asr, _g_pairs = parse_glossary_entries(
                self._collect_enabled_glossary_raw_tokens(selected_groups=_step_b_groups),
                target_lang=eff_ui_lang,
            )
            _g_lines: List[str] = []
            if _g_pairs:
                if eff_ui_lang_low.startswith("en"):
                    _pair_txt = "; ".join(f'"{s}" -> "{d}"' for s, d in _g_pairs[:40])
                    _g_lines.append(f"[Glossary Term Mapping]: {_pair_txt}")
                elif eff_ui_lang_low.startswith("ja"):
                    _pair_txt = "；".join(f"「{s}」→「{d}」" for s, d in _g_pairs[:40])
                    _g_lines.append(f"【固有名詞の表記対照】：{_pair_txt}")
                elif eff_ui_lang_low.startswith("ko"):
                    _pair_txt = "; ".join(f'"{s}" -> "{d}"' for s, d in _g_pairs[:40])
                    _g_lines.append(f"【고유명사 표기 대조】: {_pair_txt}")
                else:
                    _pair_txt = "；".join(f"「{s}」→「{d}」" for s, d in _g_pairs[:40])
                    _g_lines.append(f"【專有名詞強制對照】：{_pair_txt}")
            if _g_asr:
                if eff_ui_lang_low.startswith("en"):
                    _g_lines.append(f"[Proper Noun Spelling Reference]: {', '.join(_g_asr[:60])}")
                elif eff_ui_lang_low.startswith("ja"):
                    _g_lines.append(f"【固有名詞・人名の表記参考】：{'、'.join(_g_asr[:60])}")
                elif eff_ui_lang_low.startswith("ko"):
                    _g_lines.append(f"【고유명사/인명 표기 참고】: {', '.join(_g_asr[:60])}")
                else:
                    _g_lines.append(f"【專有名詞與人名拼寫參考】：{'、'.join(_g_asr[:60])}")
            if _g_lines:
                step2_glossary_prompt = "\n".join(_g_lines)

            _gem_prog_cb = p.get("_progress_cb") or self.set_progress
            _gem_prog_cb(80.0, tr_log("Step 1: 送交 AI 模型分批分析中..."))
            analyzed = analyze_batch_with_gemini(
                batch_items,
                model_name=model_name,
                vod_title=str(p["vod_title"] if "vod_title" in p else self.vod_title_var.get()).strip(),
                before_sec=before_sec,
                after_sec=after_sec,
                log=self.log,
                chunk_size=max(1, int(p["ai_chunk_size"] if "ai_chunk_size" in p else self.ai_chunk_size_var.get())),
                provider=provider,
                base_url=base_url,
                fallback_models=fb_models,
                model_timeout_sec=max(20, int(p["ai_timeout_sec"] if "ai_timeout_sec" in p else self.ai_timeout_sec_var.get())),
                streamer_memory_prompt=mem_prompt,
                glossary_prompt=step2_glossary_prompt,
                ui_language=eff_ui_lang,
                progress_cb=_gem_prog_cb,
            )
            trim_cal = (
                self.streamer_memory.get_trim_calibration(streamer_name)
                if (streamer_memory_enabled and streamer_name)
                else None
            )
            if trim_cal:
                cal_ds, cal_de, cal_n = trim_cal
                self.log(
                    tr_log(f"[主播記憶] 已套用「{streamer_name}」剪裁手感校準"
                    f"（依過去 {cal_n} 次微調：起點 {cal_ds:+.1f}s、終點 {cal_de:+.1f}s）。")
                )
            kept_clips: List[HighlightClip] = []
            skipped_clips: List[HighlightClip] = []
            for clip in analyzed:
                clip.ai_orig_start = float(clip.start_time)
                clip.ai_orig_end = float(clip.end_time)
                if clip.is_highlight:
                    if trim_cal:
                        cal_ds, cal_de, _cal_n = trim_cal
                        new_s = max(0.0, round(clip.start_time + cal_ds, 2))
                        new_e = max(new_s + 5.0, round(clip.end_time + cal_de, 2))
                        clip.start_time = new_s
                        clip.end_time = new_e
                    clip.selected = True
                    kept_clips.append(clip)
                    self.log(
                        tr_log(f"  -> [真精華] {clip.title} | "
                        f"{format_seconds(int(clip.start_time))} ~ {format_seconds(int(clip.end_time))}\n"
                        f"     前因：{clip.setup}\n"
                        f"     爆點：{clip.punchline}\n"
                        f"     理由：{clip.reason}")
                    )
                else:
                    clip.selected = False
                    skip_tag = localized_ai_skipped_tag(eff_ui_lang)
                    if not clip.title.startswith(("[AI略過]", "[AI Skipped]", "[AI除外]", "[AI 제외]")):
                        clip.title = f"{skip_tag} {clip.title}"
                    skipped_clips.append(clip)
                    self.log(tr_log(f"  -> [AI略過] {clip.title}（{format_seconds(int(clip.start_time))} ~ {format_seconds(int(clip.end_time))}）| {clip.reason}"))

            # 自動合併重疊的真精華片段，避免重複切片
            before_merge = len(kept_clips)
            kept_clips = merge_overlapping_clips(kept_clips, log=self.log)
            if len(kept_clips) < before_merge:
                self.log(tr_log(f"  -> [去重統計] 已自動合併 {before_merge - len(kept_clips)} 支重疊精華（剩餘 {len(kept_clips)} 支不重複精華）。"))

            # 增量補抓二次把關：若 AI 切出的時間仍與既有 clip 高度重疊，自動過濾
            if self._existing_clip_intervals and kept_clips:
                fresh_clips: List[HighlightClip] = []
                for c in kept_clips:
                    if is_clip_overlapping_existing(c, self._existing_clip_intervals):
                        self.log(
                            tr_log(f"  -> [增量略過] 「{c.title}」({format_seconds(int(c.start_time))}~{format_seconds(int(c.end_time))}) 與既有片段重疊，略過不重複切片。")
                        )
                    else:
                        fresh_clips.append(c)
                kept_clips = fresh_clips

            # 歌回互斥二次把關：避免 AI 自行拉長的雜談片段與歌曲區間重疊
            if self._song_exclude_intervals and kept_clips:
                non_song_clips: List[HighlightClip] = []
                for c in kept_clips:
                    if is_clip_overlapping_existing(c, self._song_exclude_intervals, min_overlap_sec=20.0, min_overlap_ratio=0.35):
                        self.log(
                            tr_log(f"  -> [歌回互斥略過] 「{c.title}」({format_seconds(int(c.start_time))}~{format_seconds(int(c.end_time))}) 與歌曲區間重疊，不重複切片。")
                        )
                    else:
                        non_song_clips.append(c)
                kept_clips = non_song_clips

            # 門檻自動降級保底（Graceful Fallback）：若 AI 全數略過導致 0 筆（且無歌曲），依彈幕熱度自動保底前 3 支
            used_fallback = False
            if not kept_clips and not song_clips and not self._existing_clip_intervals:
                kept_clips, skipped_clips, used_fallback = apply_graceful_fallback(
                    kept_clips=kept_clips,
                    skipped_clips=skipped_clips,
                    target_clusters=target_clusters,
                    max_fallback=3,
                    log=self.log,
                    ui_language=eff_ui_lang,
                )

            # 記錄本次 AI 略過區間，供下次增量補抓選擇性跳過
            if skipped_clips:
                save_skipped_history(self._get_target_clip_dir(clip_dir_override, params_override=p), skipped_clips, merge_existing=True)

            # 合併歌曲與雜談精華並依時間軸排序，所見即所得（不要的片段可直接按 Delete/BackSpace 移掉）
            combined_clips = list(song_clips) + list(kept_clips)
            combined_clips.sort(key=lambda c: (c.start_time, c.end_time))
            self.clips = combined_clips
            self.after(0, lambda: self._refresh_clip_tree(sync_sheet=False))
            tag_label = "保底候選" if used_fallback else "精華"
            if song_clips:
                summary_lbl = f"{len(song_clips)} 首歌曲 ＋ {len(kept_clips)} 支雜談{tag_label}"
            else:
                summary_lbl = f"{len(kept_clips)} 支{tag_label}"
            self.set_progress(100.0, tr_log(f"Step 1 完成（選出 {summary_lbl}，略過 {len(skipped_clips)} 支）"))
            self.log(tr_log(f"=== AI 分析完成：選出 {summary_lbl}（已略過 {len(skipped_clips)} 支低價值片段） ==="))
            return bool(combined_clips)
        except Exception as exc:
            self.set_progress(0.0, tr_log("Step 1 AI 分析失敗"))
            self.log(tr_log(f"[錯誤] Gemini 批次分析失敗：{exc}"))
            return False

    def _on_toggle_local_only_privacy(self) -> None:
        _enabled = bool(self.local_only_privacy_var.get())
        os.environ["VTCLIP_LOCAL_ONLY_PRIVACY"] = "1" if _enabled else "0"
        self._save_config()
        if _enabled:
            self.log(
                tr_log("[🔒 僅本機模式] 已啟用：攔截本程式對 Gemini、遠端 OpenAI API 與 Google 試算表／Webhook 的傳輸"
                "（注意：無法控管本機 Ollama 代理之雲端模型，或自訂外部指令／trust_remote_code 自行連網）。")
            )
        else:
            self.log(tr_log("[🔒 僅本機模式] 已關閉：恢復允許使用已設定的雲端或本機 AI 與試算表同步。"))

    def _show_local_privacy_tooltip(self, widget: tk.Widget) -> None:
        self._hide_local_privacy_tooltip()
        tip = tk.Toplevel(self)
        tip.wm_overrideredirect(True)
        tip.attributes("-topmost", True)
        self._local_privacy_tooltip = tip
        width = max(240, min(500, self.winfo_screenwidth() - 24))
        text = (
            "🔒 僅本機模式：確保逐字稿、截圖與標題不外送雲端\n\n"
            "• 攔截：Gemini API、遠端 OpenAI 端點、Ollama 雲端代理模型（:cloud）、Google 試算表與 Webhook 同步。\n"
            "• 放行：純本機 Ollama／LM Studio（localhost）、本機 Whisper／Cohere 轉錄、FFmpeg 切片與本機 CSV。\n"
            "• 例外：主動下載影片（yt-dlp）、下載模型權重，以及自訂外部指令／遠端 MCP 連線不受此限。"
        )
        label = tk.Label(
            tip, text=text, justify="left", anchor="w", wraplength=width - 24,
            bg="#fffbe6", fg="#202020", relief="solid", borderwidth=1,
            padx=10, pady=8, font=("Microsoft JhengHei UI", 9),
        )
        label.pack()
        tip.update_idletasks()
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        tip_w = min(tip.winfo_reqwidth(), screen_w - 8)
        tip_h = min(tip.winfo_reqheight(), screen_h - 8)
        x = widget.winfo_rootx() + widget.winfo_width() + 8
        y = widget.winfo_rooty() + widget.winfo_height() + 8
        if x + tip_w > screen_w - 4:
            x = widget.winfo_rootx() - tip_w - 8
        if x < 4:
            x = max(4, screen_w - tip_w - 4)
        if y + tip_h > screen_h - 4:
            y = max(4, widget.winfo_rooty() - tip_h - 8)
        tip.geometry(f"{tip_w}x{tip_h}+{x}+{y}")

    def _hide_local_privacy_tooltip(self) -> None:
        tip = getattr(self, "_local_privacy_tooltip", None)
        self._local_privacy_tooltip = None
        if tip is not None:
            try:
                tip.destroy()
            except tk.TclError:
                pass

    def _is_cloud_llm_blocked(
        self,
        provider: str,
        base_url: str = "",
        model_name: str = "",
        params_override: Optional[dict[str, Any]] = None,
    ) -> bool:
        """
        若啟用「僅本機模式」，阻擋：
        1. 非 OpenAI 相容端點（例如 Gemini）
        2. 非嚴格本機回環位址（僅允許 localhost / 127.0.0.1 / ::1，防 SSRF 與域名偽裝）
        3. 本機 Ollama 上明確標記為雲端代理的模型名稱（如 :cloud / -cloud / cloud/）
        """
        p = params_override or {}
        local_only = bool(p["local_only"]) if "local_only" in p else bool(self.local_only_privacy_var.get())
        if not local_only:
            return False
        if (provider or LLM_PROVIDER_GEMINI).strip() != LLM_PROVIDER_OPENAI:
            return True
        from llm_client import is_strict_loopback_url
        if not is_strict_loopback_url(base_url or DEFAULT_OPENAI_BASE_URL):
            return True
        if model_name:
            mdl_raw = model_name
        elif "model_name" in p:
            mdl_raw = str(p["model_name"] or "")
        else:
            mdl_raw = self.model_var.get() if hasattr(self, "model_var") else ""
        mdl = mdl_raw.strip().lower()
        if mdl and (mdl.endswith(":cloud") or mdl.endswith("-cloud") or ":cloud-" in mdl or "-cloud:" in mdl or mdl.startswith("cloud/") or "/cloud" in mdl):
            return True
        return False

    def _check_llm_availability(
        self,
        params_override: Optional[dict[str, Any]] = None,
    ) -> tuple[bool, str]:
        """檢查目前是否有可用 LLM；回傳 (is_ready, reason_code)，不彈出任何互動視窗。"""
        p = params_override or {}
        provider = str(p["provider"] if "provider" in p else self.llm_provider_var.get()).strip() or LLM_PROVIDER_GEMINI
        base_url = str(p["base_url"] if "base_url" in p else self.llm_base_url_var.get()).strip() or DEFAULT_OPENAI_BASE_URL
        model_name = str(
            p["model_name"]
            if "model_name" in p
            else (self.model_var.get() if hasattr(self, "model_var") else "")
        ).strip()
        if ClipperApp._is_cloud_llm_blocked(self, provider, base_url, model_name, params_override=p):
            return False, "local_only_blocked"
        if provider == LLM_PROVIDER_GEMINI:
            if get_gemini_api_key():
                return True, ""
            return False, "missing_gemini_key"
        from llm_client import is_strict_loopback_url
        if is_strict_loopback_url(base_url) or get_openai_api_key():
            return True, ""
        return False, "missing_openai_key"

    def _ensure_llm_api_key_ready(self, action_name: str = "AI 分析", parent: Optional[tk.Misc] = None) -> bool:
        """在耗時的下載／掃描／Whisper 轉錄開始前先預檢 AI API Key 與本機隱私鎖，避免跑完白工才報錯"""
        provider = self.llm_provider_var.get().strip() or LLM_PROVIDER_GEMINI
        base_url_raw = self.llm_base_url_var.get().strip() or DEFAULT_OPENAI_BASE_URL
        if self._is_cloud_llm_blocked(provider, base_url_raw):
            messagebox.showwarning(
                tr_log("🔒 僅本機模式已攔截雲端 AI"),
                tr_log(f"目前頂部已勾選「🔒 僅本機模式」，已攔截「{action_name}」對 Gemini 或遠端 OpenAI API 的雲端傳輸。\n\n"
                "（保護範圍：攔截本程式對雲端 LLM 與 Google 試算表／Webhook 的發送；無法控管本機 Ollama 代理之雲端模型或自訂外部指令自行連網。）\n\n"
                "請選擇：\n"
                "1. 至「AI 設定」切換為純本機 Ollama / LM Studio（localhost）；或\n"
                "2. 取消勾選頂部「🔒 僅本機模式」後再執行。"),
                parent=parent or self,
            )
            return False
        if provider == LLM_PROVIDER_GEMINI:
            if get_gemini_api_key():
                return True
            if messagebox.askyesno(
                tr_log("尚未設定 Gemini API Key"),
                tr_log(f"執行「{action_name}」需要 Gemini API Key。\n\n"
                "為了避免先花時間下載／轉錄才失敗，請先設定 API Key。\n"
                "要現在開啟 API Key 設定視窗嗎？"),
                parent=parent or self,
            ):
                self.open_api_key_dialog()
            return False

        from llm_client import is_strict_loopback_url
        is_local = is_strict_loopback_url(self.llm_base_url_var.get().strip() or DEFAULT_OPENAI_BASE_URL)
        if is_local or get_openai_api_key():
            return True
        if messagebox.askyesno(
            tr_log("尚未設定 OpenAI 相容 API Key"),
            tr_log(f"執行「{action_name}」需要 OpenAI 相容端點的 API Key（本機 Ollama 則免填）。\n\n"
            "要現在開啟 API Key 設定視窗嗎？"),
            parent=parent or self,
        ):
            self.open_api_key_dialog()
        return False

    def stop_step1_analysis(self) -> None:
        """中途停止正在執行的 Step 1 掃描／歌曲偵測／Whisper 轉錄、AI 分析或背景表格批次"""
        sheet_win = getattr(self, "_sheet_window", None)
        sheet_running = bool(sheet_win is not None and getattr(sheet_win, "_running", False))
        if not self._step1_running and not sheet_running:
            return
        if sheet_running and sheet_win is not None:
            try:
                sheet_win._stop_batch()
                self.log(tr_log("[表格批次] 已由主畫面送出暫停／停止指令。"))
            except Exception:
                pass
        self._step1_cancel_event.set()
        if hasattr(self, "step1_stop_btn"):
            self.step1_stop_btn.configure(state="disabled")
        if getattr(self, "_vod_cancel_token", None) is not None:
            try:
                self._vod_cancel_token.cancel()
            except Exception:
                pass
        self.set_progress(0.0, tr_log("正在停止分析..."))
        self.log(tr_log("[停止分析] 已收到中止指令，將於目前小步驟結束後立刻停止（已完成的逐字稿快取會保留）。"))

    def _refresh_song_split_lock_ui(self) -> None:
        """依目前語系刷新拆歌鎖定按鈕與提示文案（保持現有解鎖／鎖定狀態不動）。"""
        unlocked = bool(getattr(self, "_song_split_unlocked", False))
        if hasattr(self, "song_split_lock_btn"):
            if unlocked:
                self.song_split_lock_btn.configure(text=tr_text("🔒 鎖定拆歌"), style="UnlockActive.TButton")
            else:
                self.song_split_lock_btn.configure(text=tr_text("🔓 解鎖拆歌"), style="Compact.TButton")
        if hasattr(self, "song_split_unlock_hint"):
            if unlocked:
                self.song_split_unlock_hint.configure(text=tr_text("⚠️ 已解鎖拆歌"))
                if not self.song_split_unlock_hint.winfo_ismapped():
                    self.song_split_unlock_hint.pack(side="left", padx=(6, 0))
            else:
                self.song_split_unlock_hint.configure(text="")
                if self.song_split_unlock_hint.winfo_ismapped():
                    self.song_split_unlock_hint.pack_forget()
        if not unlocked and hasattr(self, "song_split_mode_var"):
            self.song_split_mode_var.set(tr_text("🔒 一般精華（拆歌已鎖定）"))

    def _toggle_song_split_lock(self) -> None:
        """切換主畫面拆歌模式的解鎖／上鎖狀態，防止滑鼠滾輪誤滑或忘記切回一般精華"""
        if getattr(self, "_song_split_unlocked", False):
            self._lock_song_split_mode(reason="手動鎖定")
            return
        self._song_split_unlocked = True
        if self.song_split_mode_var.get().strip().startswith("🔒"):
            self.song_split_mode_var.set(tr_text("一般精華（不拆歌）"))
        if hasattr(self, "song_split_cb"):
            self.song_split_cb.configure(state="readonly")
        self._refresh_song_split_lock_ui()
        self.log(tr_log("[拆歌模式] 已解鎖拆歌選單；可切換「歌曲 ＋ 雜談精華」或「僅拆歌曲」（任務完成後將自動重新上鎖）。"))

    def _lock_song_split_mode(self, reason: str = "", silent: bool = False) -> None:
        """將拆歌模式重設回一般精華並上鎖停用"""
        was_unlocked = bool(getattr(self, "_song_split_unlocked", False))
        prev_mode = to_canonical_zh(self.song_split_mode_var.get().strip()) if hasattr(self, "song_split_mode_var") else ""
        self._song_split_unlocked = False
        if hasattr(self, "song_split_cb"):
            self.song_split_cb.configure(state="disabled")
        self._refresh_song_split_lock_ui()
        if not silent and (was_unlocked or prev_mode in ("歌曲 ＋ 雜談精華", "僅拆歌曲")):
            why = f"（{reason}）" if reason else ""
            self.log(tr_log(f"[拆歌模式] 已自動重設為「一般精華」並重新上鎖防誤觸{why}。"))

    def _set_step1_running(self, running: bool) -> None:
        self._step1_running = bool(running)
        if hasattr(self, "step1_stop_btn"):
            self.after(0, lambda r=running: self.step1_stop_btn.configure(state="normal" if r else "disabled"))
        self.after(0, self._sync_ui_language_lock)
        if not running and getattr(self, "_song_split_unlocked", False):
            self.after(0, lambda: self._lock_song_split_mode(reason="拆歌／分析任務結束自動歸位"))

    def run_scan_and_analyze(self) -> None:
        """Step 1：依序執行重複處理檢查 → Rust 熱點預篩 → Whisper 局部轉錄與 AI 精華分析"""
        if self._step1_running:
            messagebox.showinfo(tr_log("提示"), tr_log("Step 1 分析正在執行中，若要重跑請先按「⏹ 停止分析」。"))
            return
        video_str = self.video_var.get().strip()
        chat_str = self.chat_var.get().strip()
        has_video = bool(video_str and Path(video_str).is_file())
        has_chat = bool(chat_str and Path(chat_str).is_file())
        if not has_video and not has_chat and not self._current_heatmap:
            messagebox.showwarning(tr_log("提示"), tr_log("請先下載或選擇有效的直播影片 (.mp4)！"))
            return
        _, is_songs_only = self._get_song_split_flags()
        if has_video:
            self._register_external_vod_file(Path(video_str))
        if not self._batch_running:
            self._maybe_auto_apply_preset_for_title(self.vod_title_var.get().strip())
        run_params = self._snapshot_pipeline_params()
        if not is_songs_only:
            llm_ready, llm_reason = self._check_llm_availability(params_override=run_params)
            if not llm_ready:
                run_params["hotspot_only_mode"] = True
                run_params["hotspot_only_reason"] = llm_reason

        self._step1_cancel_event.clear()

        def _work() -> None:
            self._set_step1_running(True)
            try:
                if not self._prepare_duplicate_clip_policy(params_override=run_params):
                    return
                if self._step1_cancel_event.is_set():
                    return
                if not self._do_rust_scan(params_override=run_params):
                    return
                if self._step1_cancel_event.is_set():
                    return
                self._do_gemini_analysis(params_override=run_params, allow_hotspot_fallback=True)
            finally:
                self._set_step1_running(False)

        self._run_in_thread(_work)

    # --- Step 2: FFmpeg 無損切片 / 雲端直切 ---
    def _do_ffmpeg_cut(
        self,
        out_dir_override: Optional[Path] = None,
        params_override: Optional[dict[str, Any]] = None,
        background: bool = False,
        segment_tag: str = "",
    ) -> bool:
        p = params_override or {}
        self._last_cut_count = 0
        selected_clips = [c for c in self.clips if c.selected]
        if not selected_clips:
            self.log(tr_log("[提示] 沒有已勾選的精華片段可切片。"))
            return False

        video_str = str(p["video_path"] if "video_path" in p else self.video_var.get()).strip()
        video_path = Path(video_str) if video_str else Path()
        has_local_video = bool(video_path.is_file() and has_video_stream(video_path))
        has_local_audio = video_path.is_file() and video_path.suffix.lower() in {".mp3", ".m4a", ".wav", ".opus", ".ogg", ".m4b", ".aac", ".flac", ".wma", ".mka", ".weba"}
        has_local_media = has_local_video or has_local_audio
        eff_vod_url = str(p["vod_url"] if "vod_url" in p else self._current_vod_url).strip()
        use_cloud_cut = (not has_local_video) and bool(eff_vod_url)
        if has_local_audio and use_cloud_cut:
            self.log(tr_log("偵測到本機僅有分析用音檔，已改由來源網址下載該時間軸的影像檔進行切片。"))
        if not has_local_media and not use_cloud_cut:
            self.log(tr_log(f"[錯誤] 找不到直播影片：{video_path}"))
            return False

        self.after(0, self._save_config)
        out_dir = self._get_target_clip_dir(out_dir_override, params_override=p)
        start_idx = max(1, int(self._clip_start_index))
        offset = float(p["offset"] if "offset" in p else _safe_get_tk_float(self.offset_var, 0.0))
        padding = float(p["padding"] if "padding" in p else _safe_get_tk_float(self.padding_var, 3.0, min_val=0.0))
        accurate_cut = bool(p["accurate_cut"]) if "accurate_cut" in p else (bool(self.accurate_cut_var.get()) if hasattr(self, "accurate_cut_var") else False)
        total = len(selected_clips)
        video_dur = get_video_duration(video_path) if has_local_media else (self._cached_video_duration or 0.0)
        est_clip_bytes = (
            estimate_clips_output_bytes(video_path, selected_clips, video_dur)
            if has_local_media
            else max(120 * 1024 * 1024, total * 80 * 1024 * 1024)
        )
        if not self._ensure_disk_space(
            out_dir, est_clip_bytes,
            f"{'雲端直切' if use_cloud_cut else '無損切片'}輸出 ({total} 支 Clip)",
            show_dialog=not background,
        ):
            return False
        prog_cb = p.get("_progress_cb") or self.set_progress
        mode_lbl = "⚡ 雲端直切" if use_cloud_cut else ("FFmpeg 音訊切段" if has_local_audio else "FFmpeg 無損切片")
        prog_cb(0.0, tr_log(f"Step 2: 準備{mode_lbl} 0/{total}"))
        self.log(
            tr_log(f"=== 開始 {mode_lbl}（共 {total} 支已勾選，微調: {offset}s，疊算: {padding}s，輸出至 {out_dir}）===")
        )
        browser = self._get_selected_browser(params_override=p)
        cut_ok = 0
        done_cnt = 0
        workers = min(3, max(1, total))
        batch_encoder_state: dict[str, Any] = {}
        prog_lock = threading.Lock()
        clip_prog_map: dict[int, float] = {pos_i: 0.0 for pos_i in range(1, total + 1)}

        def _update_clip_sub_prog(pos_i: int, sub_pct: float, detail_msg: str) -> None:
            if sub_pct < 0.0:
                return
            with prog_lock:
                clip_prog_map[pos_i] = max(clip_prog_map.get(pos_i, 0.0), max(0.0, min(100.0, float(sub_pct))))
                overall = sum(clip_prog_map.values()) / float(max(1, total))
                cur_done = done_cnt
            prog_cb(overall, tr_log(f"Step 2: {detail_msg} ({cur_done}/{total})"))

        def _cut_one(pos: int, clip: HighlightClip) -> tuple[int, int, Optional[Path], HighlightClip, Optional[str]]:
            file_idx = start_idx + pos - 1
            clip_out_target = (
                clip.source_clip_path.parent
                if (out_dir_override is None and clip.source_clip_path is not None)
                else out_dir
            )
            is_song = getattr(clip, "clip_type", "talk") == "song"
            eff_offset = 0.0 if (clip.manual_trimmed or is_song) else offset
            eff_padding = 0.0 if (clip.manual_trimmed or is_song) else padding
            eff_snap = (not clip.manual_trimmed) and (not is_song)
            sub_cb = lambda sp, sm, _p=pos: _update_clip_sub_prog(_p, sp, sm)
            try:
                if use_cloud_cut:
                    s_b, e_b = compute_clip_bounds(
                        clip,
                        global_offset_sec=eff_offset,
                        padding_sec=eff_padding,
                        video_duration=video_dur if video_dur > 0 else None,
                    )
                    out_file = download_remote_clip_segment(
                        url=eff_vod_url,
                        output_dir=clip_out_target,
                        start_sec=s_b,
                        end_sec=e_b,
                        index=file_idx,
                        title=format_clip_export_title(clip),
                        cookies_from_browser=browser or None,
                        video_duration_sec=int(video_dur) if video_dur > 0 else None,
                        cancel_token=self._vod_cancel_token,
                        log=self.log,
                        progress_cb=sub_cb,
                    )
                elif has_local_audio:
                    out_file = cut_audio_clip_lossless(
                        audio_path=video_path,
                        output_dir=clip_out_target,
                        clip=clip,
                        global_offset_sec=eff_offset,
                        padding_sec=eff_padding,
                        index=file_idx,
                        audio_duration=video_dur if video_dur > 0 else None,
                        segment_tag=segment_tag,
                    )
                else:
                    out_file = cut_clip_lossless(
                        video_path=video_path,
                        output_dir=clip_out_target,
                        clip=clip,
                        global_offset_sec=eff_offset,
                        padding_sec=eff_padding,
                        index=file_idx,
                        video_duration=video_dur,
                        use_silence_snap=eff_snap,
                        accurate_reencode=accurate_cut,
                        segment_tag=segment_tag,
                        log=self.log,
                        encoder_state=batch_encoder_state,
                        progress_cb=sub_cb if accurate_cut else None,
                    )
                return pos, file_idx, out_file, clip, None
            except Exception as exc:
                return pos, file_idx, None, clip, str(exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_cut_one, pos, clip) for pos, clip in enumerate(selected_clips, start=1)]
            for fut in concurrent.futures.as_completed(futs):
                pos_done, file_idx, out_file, cut_clip, err_msg = fut.result()
                with prog_lock:
                    clip_prog_map[pos_done] = 100.0
                    done_cnt += 1
                    overall_now = sum(clip_prog_map.values()) / float(max(1, total))
                if out_file is not None:
                    cut_ok += 1
                    self.log(tr_log(f"  [{file_idx:02d}] 已輸出：{out_file}"))
                else:
                    self.log(tr_log(f"  [{file_idx:02d}] 切片失敗：{err_msg}"))
                prog_cb(overall_now, tr_log(f"Step 2: 已完成 {done_cnt}/{total}"))
        self._last_cut_count = cut_ok
        prog_cb(100.0, tr_log(f"Step 2 完成（輸出 {cut_ok}/{total} 支）"))
        self.log(tr_log(f"=== 全部{mode_lbl}完成（輸出 {cut_ok}/{total} 支）！ ==="))
        return cut_ok > 0

    def run_ffmpeg_cut(self) -> None:
        selected_clips = [c for c in self.clips if c.selected]
        if not selected_clips:
            messagebox.showwarning(tr_log("提示"), tr_log("目前候選清單中沒有精華片段，請先執行 Step 1 或加入片段後再切片！"))
            return
        video_str = self.video_var.get().strip()
        video_path = Path(video_str) if video_str else Path()
        has_local_video = video_path.is_file() and video_path.suffix.lower() in {".mp4", ".mkv", ".mov", ".flv", ".ts", ".webm", ".m4v", ".avi", ".mpg", ".mpeg", ".m2ts"}
        has_local_audio = video_path.is_file() and video_path.suffix.lower() in {".mp3", ".m4a", ".wav", ".opus", ".m4b", ".aac", ".flac"}
        if not has_local_video and not has_local_audio and not self._current_vod_url:
            messagebox.showerror(tr_log("錯誤"), tr_log("請先選擇有效的直播影片或音訊檔，或勾選「免載完整直播檔」載入直播素材！"))
            return
        cut_params = self._snapshot_pipeline_params()
        if self._step2_running:
            messagebox.showwarning(tr_log("提示"), t("ui.clear_loaded_media_busy"))
            return
        self._step2_running = True

        def _cut_worker() -> None:
            try:
                self._do_ffmpeg_cut(params_override=cut_params)
            finally:
                self.after(0, lambda: setattr(self, "_step2_running", False))

        self._run_in_thread(_cut_worker)

    # --- 一條龍全自動模式 ---
    def run_full_pipeline(self) -> None:
        if self._batch_running:
            messagebox.showwarning(tr_log("提示"), tr_log("目前正在執行多網址批次排程，請等待完成或先停止排程！"))
            return
        if self._step1_running:
            messagebox.showinfo(tr_log("提示"), tr_log("Step 1 分析或一條龍流程正在執行中，若要重跑請先按「⏹ 停止分析」。"))
            return
        raw_url = self.url_var.get().strip()
        url_val = extract_first_url(raw_url) or raw_url
        has_url = bool(url_val)
        if has_url:
            parsed_u = urllib.parse.urlsplit(url_val)
            if parsed_u.scheme not in ("http", "https") or not parsed_u.netloc:
                messagebox.showwarning(
                    tr_log("網址格式無效"),
                    tr_log("請貼上有效的 http:// 或 https:// 直播網址，或清空網址欄改選本機影片 (.mp4)。"),
                )
                return
        has_local = Path(self.video_var.get().strip()).is_file()
        if not has_url and not has_local:
            messagebox.showwarning(tr_log("提示"), tr_log("請先輸入直播網址，或先選好本機的直播影片 (.mp4)！"))
            return
        _, is_songs_only = self._get_song_split_flags()
        if not is_songs_only and not self._ensure_llm_api_key_ready("全自動 AI 分析與切片"):
            return
        dl_ranges: List[tuple[Optional[int], Optional[int]]] = [(None, None)]
        if has_url:
            try:
                dl_ranges = self._get_vod_download_ranges()
            except ValueError as exc:
                messagebox.showwarning(tr_log("下載範圍格式錯誤"), str(exc))
                return

        if not has_url:
            self._maybe_auto_apply_preset_for_title(self.vod_title_var.get().strip())
        base_params = self._snapshot_pipeline_params()

        self._step1_cancel_event.clear()

        def _work() -> None:
            self._set_step1_running(True)
            try:
                is_multi = has_url and len(dl_ranges) > 1
                self.log("==========================================")
                if is_multi:
                    self.log(tr_log(f"★ 啟動多段範圍一條龍模式（共 {len(dl_ranges)} 段區間：逐段下載 → 歸庫 → 分析 → 防覆蓋切片）"))
                else:
                    self.log(tr_log("★ 啟動一條龍全自動模式（下載 → 預篩 → AI → 無損切片）"))
                self.log("==========================================")

                next_clip_idx = 1
                total_cut_all = 0
                for seg_i, (seg_s, seg_e) in enumerate(dl_ranges, start=1):
                    if self._step1_cancel_event.is_set():
                        self.log(tr_log("[一條龍中止] 已由使用者停止。"))
                        return
                    seg_tag = f"seg{seg_i:02d}" if is_multi else ""
                    if is_multi:
                        rng_lbl = format_range_prefix(seg_s, seg_e)
                        self.log(tr_log(f"--- [區間 {seg_i}/{len(dl_ranges)}] 開始處理：{rng_lbl}（輸出標記 _{seg_tag}） ---"))
                        self._existing_clip_intervals = []
                    dl_start_ts = time.time()
                    run_params = dict(base_params)
                    if has_url:
                        if not self._do_download(
                            url_override=url_val,
                            allow_video_only_prompt=False,
                            start_sec=seg_s,
                            end_sec=seg_e,
                            skip_filename_confirm=is_multi,
                            browser_override=base_params["browser"],
                            cloud_cut_mode_override=base_params["cloud_cut_mode"],
                        ):
                            self.log(tr_log(f"[一條龍] 第 {seg_i} 段下載未取得影片或彈幕，{'跳過此段繼續下一段' if is_multi else '中止流程'}。"))
                            if is_multi:
                                continue
                            return
                        run_params = self._refresh_pipeline_params_from_last_download(base_params)
                        # 若為區間下載，自動以同一個 stream_key 歸併進同一張直播庫卡片（純 Python 屬性，避免背景緒讀 Tk.Variable）
                        cur_vid_str = str(getattr(self, "_last_downloaded_video_path", "") or "").strip()
                        if cur_vid_str and (seg_s is not None or seg_e is not None):
                            self._register_stream_file_to_library(
                                Path(cur_vid_str),
                                url_val,
                                title=str(getattr(self, "_last_downloaded_title", "") or "").strip(),
                                uploader=str(getattr(self, "_current_vod_uploader", "") or "").strip(),
                                kind="range_clip",
                                recorded_at=dl_start_ts,
                                start_sec=float(seg_s) if seg_s is not None else None,
                                end_sec=float(seg_e) if seg_e is not None else None,
                            )
                    if self._step1_cancel_event.is_set():
                        self.log(tr_log("[一條龍中止] 已由使用者停止。"))
                        return
                    if is_multi:
                        # 多段模式強制增量不覆蓋前段切片
                        self._clip_start_index = next_clip_idx
                    else:
                        if not self._prepare_duplicate_clip_policy(params_override=run_params):
                            self.log(tr_log("[一條龍中止] 已依使用者選擇取消重複處理。"))
                            return
                    if self._step1_cancel_event.is_set():
                        return
                    if not self._do_rust_scan(params_override=run_params):
                        self.log(tr_log(f"[一條龍] 第 {seg_i} 段熱點預篩未找到符合門檻的熱點。"))
                        if is_multi:
                            continue
                        return
                    if self._step1_cancel_event.is_set():
                        return
                    if not self._do_gemini_analysis(params_override=run_params):
                        self.log(tr_log(f"[一條龍] 第 {seg_i} 段 AI 分析未選出可切片的精華。"))
                        if is_multi:
                            continue
                        return
                    if self._step1_cancel_event.is_set():
                        return
                    if self._do_ffmpeg_cut(params_override=run_params, segment_tag=seg_tag):
                        total_cut_all += int(self._last_cut_count or 0)
                        next_clip_idx += max(1, int(self._last_cut_count or 0))

                if has_url:
                    self.after(
                        0,
                        lambda: (
                            self.url_var.set(""),
                            self._clear_vod_ranges(),
                        ),
                    )
                if is_multi:
                    self.log(tr_log(f"★ 多段範圍一條龍全部完成：共 {len(dl_ranges)} 段區間，累計輸出 {total_cut_all} 支不重疊精華！"))
                else:
                    self.log(tr_log("★ 一條龍全自動流程已全部執行完畢！"))
            finally:
                self._set_step1_running(False)

        self._run_in_thread(_work)

    # --- 多網址批次排程佇列 ---
    def open_batch_queue_window(self) -> None:
        if self._batch_window and self._batch_window.winfo_exists():
            self._batch_window.lift()
            self._batch_window.focus_force()
            self._batch_window.refresh_tree()
            return
        self._batch_window = BatchQueueWindow(self)

    def _update_batch_button_label(self) -> None:
        if not hasattr(self, "batch_btn"):
            return
        pending = sum(1 for j in self.batch_jobs if j.status == "待處理")
        total = len(self.batch_jobs)
        if self._batch_running:
            label = t("toolbar.batch_queue_running", pending=pending)
        elif total > 0:
            label = t("toolbar.batch_queue_count", pending=pending, total=total)
        else:
            label = t("toolbar.batch_queue_empty")
        self.batch_btn.configure(text=label)

    def _on_batch_jobs_changed(self) -> None:
        self._save_config()
        self._update_batch_button_label()
        if self._batch_window and self._batch_window.winfo_exists():
            self._batch_window.refresh_tree()

    def add_batch_urls(
        self,
        urls: List[str],
        preset: str = BATCH_PRESET_AUTO,
        song_mode: str = BATCH_PRESET_CURRENT,
    ) -> int:
        existing = {j.url for j in self.batch_jobs}
        added = 0
        for u in urls:
            if u not in existing:
                self.batch_jobs.append(
                    BatchJob(
                        url=u,
                        preset=preset or BATCH_PRESET_AUTO,
                        song_mode=song_mode or BATCH_PRESET_CURRENT,
                    )
                )
                existing.add(u)
                added += 1
        if added > 0:
            self._on_batch_jobs_changed()
        return added

    def _resolve_job_params(self, preset_choice: str, vod_title: str) -> tuple[str, Optional[dict[str, Any]]]:
        """解析單一排程任務要使用的情境預設名稱與參數覆寫字典"""
        if preset_choice == BATCH_PRESET_CURRENT:
            return BATCH_PRESET_CURRENT, None
        if preset_choice == BATCH_PRESET_AUTO:
            detected = detect_preset_by_title(vod_title)
            return f"自動→{detected}", PRESETS.get(detected)
        if preset_choice in PRESETS:
            return preset_choice, PRESETS[preset_choice]
        return BATCH_PRESET_CURRENT, None

    def stop_batch_queue(self) -> None:
        if not self._batch_running:
            self.log(tr_log("[批次排程] 目前沒有正在執行的排程。"))
            return
        self._batch_stop_event.set()
        self.log(tr_log("[批次排程] 已收到停止指令，將於目前這支直播處理完畢後停止排程。"))

    def start_batch_queue(self) -> None:
        if self._batch_running:
            messagebox.showinfo(tr_log("提示"), tr_log("批次排程已經在執行中！"))
            return
        pending_indices = [i for i, j in enumerate(self.batch_jobs) if j.status == "待處理"]
        if not pending_indices:
            messagebox.showwarning(tr_log("提示"), tr_log("佇列中沒有「待處理」的網址！請先新增網址或重設狀態。"))
            return

        # 於主執行緒快照設定，避免背景執行緒直接讀取 Tk 變數，並事前預檢 API Key／僅本機模式
        snap_output_dir = Path(self.out_dir_var.get().strip() or "clips")
        snap_video_only = bool(self.batch_video_only_var.get())
        batch_base_params = self._snapshot_pipeline_params()
        if not snap_video_only:
            _, is_songs_only = self._get_song_split_flags(batch_base_params)
            if not is_songs_only and not self._ensure_llm_api_key_ready("多網址批次排程 AI 分析"):
                return

        self._batch_stop_event.clear()
        self._batch_dup_download_choice = None
        self._batch_dup_clip_choice = None
        self._batch_running = True
        self._on_batch_jobs_changed()

        def _work() -> None:
            base_download_dir = Path(__file__).resolve().parent / "downloads"
            base_output_dir = snap_output_dir
            use_subdir = True
            video_only_mode = snap_video_only
            use_prefetch = not video_only_mode
            done_jobs = 0
            failed_jobs = 0
            total_clips = 0

            self.log("==========================================")
            mode_str = "僅下載影片模式（不抓彈幕／不分析切片）" if video_only_mode else f"完整分析切片模式（背景預先下載：{'開' if use_prefetch else '關'}）"
            self.log(tr_log(f"★ 啟動多網址批次排程佇列（待處理 {len(pending_indices)} 支直播｜{mode_str}）"))
            self.log("==========================================")

            dl_pool: Optional[concurrent.futures.ThreadPoolExecutor] = (
                concurrent.futures.ThreadPoolExecutor(max_workers=1) if use_prefetch else None
            )
            prefetched_future: Optional[concurrent.futures.Future[dict[str, Any]]] = None
            prefetched_job_idx: Optional[int] = None

            def _prefetch_task(target_url: str, label: str) -> dict[str, Any]:
                return self._download_assets_for_url(
                    url=target_url,
                    download_dir=base_download_dir,
                    use_progress=False,
                    tag=label,
                    video_only=video_only_mode,
                    browser_override=batch_base_params["browser"],
                    cloud_cut_mode_override=batch_base_params["cloud_cut_mode"],
                    live_from_start_override=batch_base_params["live_from_start"],
                    prefer_streamlink_twitch_override=batch_base_params["prefer_streamlink_twitch"],
                    youtube_sponsorblock_override=batch_base_params["youtube_sponsorblock"],
                )

            try:
                for order_pos, job_idx in enumerate(pending_indices):
                    order_idx = order_pos + 1
                    if self._batch_stop_event.is_set():
                        self.log(tr_log(f"[批次排程] 使用者已中止排程（剩餘 {len(pending_indices) - order_pos} 支未執行）。"))
                        break

                    job = self.batch_jobs[job_idx]
                    job.status = "執行中"
                    job.note = f"第 {order_idx}/{len(pending_indices)} 支處理中"
                    self.after(0, self._on_batch_jobs_changed)

                    self.log(tr_log(f"\n---------- [批次 {order_idx}/{len(pending_indices)}] 開始處理：{job.url} ----------"))
                    try:
                        # 1. 取得目前這支的下載素材（若已被背景預先下載則直接等待取用）
                        if prefetched_future is not None and prefetched_job_idx == job_idx:
                            if not prefetched_future.done():
                                self.set_progress(15.0, tr_log(f"等待第 {order_idx} 支背景預先下載完成..."))
                                self.log(tr_log(f"[批次 {order_idx}/{len(pending_indices)}] 等待背景預先下載完成..."))
                            assets = prefetched_future.result()
                            prefetched_future = None
                            prefetched_job_idx = None
                            if not assets.get("_cancelled"):
                                self._apply_downloaded_assets_to_ui(job.url, assets, update_url=True)
                        else:
                            assets = self._download_assets_for_url(
                                url=job.url,
                                download_dir=base_download_dir,
                                use_progress=True,
                                tag=f"批次 {order_idx}/{len(pending_indices)}",
                                video_only=video_only_mode,
                                browser_override=batch_base_params["browser"],
                                cloud_cut_mode_override=batch_base_params["cloud_cut_mode"],
                                live_from_start_override=batch_base_params["live_from_start"],
                                prefer_streamlink_twitch_override=batch_base_params["prefer_streamlink_twitch"],
                                youtube_sponsorblock_override=batch_base_params["youtube_sponsorblock"],
                            )
                            if not assets.get("_cancelled"):
                                self._apply_downloaded_assets_to_ui(job.url, assets, update_url=True)

                        if assets.get("_low_disk"):
                            job.status = "失敗"
                            job.note = "磁碟空間不足中止"
                            failed_jobs += 1
                            self.after(0, self._on_batch_jobs_changed)
                            self.log(tr_log("[批次排程] 因磁碟空間不足，已停止後續批次任務。"))
                            break

                        # 2. 立刻在背景啟動下一支的預先下載（與目前這支的分析／切片重疊加速）
                        if (
                            dl_pool is not None
                            and order_pos + 1 < len(pending_indices)
                            and not self._batch_stop_event.is_set()
                        ):
                            next_idx = pending_indices[order_pos + 1]
                            next_job = self.batch_jobs[next_idx]
                            self.log(tr_log(f"[預先下載] 背景同步開始下載下一支：{next_job.url}"))
                            prefetched_job_idx = next_idx
                            prefetched_future = dl_pool.submit(
                                _prefetch_task,
                                next_job.url,
                                f"預先下載 {order_idx + 1}/{len(pending_indices)}",
                            )

                        if assets.get("_cancelled"):
                            job.status = "已略過"
                            job.note = "已有本機檔（取消重下）"
                            self.after(0, self._on_batch_jobs_changed)
                            continue
                        if not (assets.get("chat") or assets.get("video")):
                            job.status = "失敗"
                            job.note = "下載失敗（無影片與彈幕）"
                            failed_jobs += 1
                            self.after(0, self._on_batch_jobs_changed)
                            continue

                        job.title = str(assets.get("title") or "").strip()

                        if video_only_mode:
                            job.status = "已完成"
                            job.clip_count = 0
                            job.note = "僅下載影片完成"
                            done_jobs += 1
                            self.after(0, self._on_batch_jobs_changed)
                            self.log(tr_log(f"[批次 {order_idx}/{len(pending_indices)}] 僅下載影片完成：{assets.get('video')}"))
                            continue

                        if not assets.get("chat"):
                            self.log(tr_log(f"[批次 {order_idx}/{len(pending_indices)}] 此直播無彈幕檔，將自動改用全片音軌突波備援。"))

                        applied_name, preset_override = self._resolve_job_params(job.preset, job.title)
                        params_override = self._refresh_pipeline_params_from_last_download(batch_base_params)
                        if preset_override:
                            params_override.update(preset_override)
                        job_song_mode = getattr(job, "song_mode", BATCH_PRESET_CURRENT) or BATCH_PRESET_CURRENT
                        if job_song_mode in SONG_SPLIT_MODES:
                            params_override["song_split_mode"] = job_song_mode
                        self.log(tr_log(f"[批次 {order_idx}/{len(pending_indices)}] 套用情境預設：{applied_name}｜拆歌：{job_song_mode}"))
                        self.after(0, self._on_batch_jobs_changed)

                        clip_out_dir = make_batch_output_dir(
                            base_output_dir=base_output_dir,
                            url=job.url,
                            index=job_idx + 1,
                            vod_title=job.title,
                            use_subdir=use_subdir,
                            vod_folder_name=self._current_vod_folder,
                        )
                        if not self._prepare_duplicate_clip_policy(out_dir_override=clip_out_dir):
                            job.status = "已略過"
                            job.note = "已有既有切片（取消重跑）"
                            self.after(0, self._on_batch_jobs_changed)
                            continue

                        if not self._do_rust_scan(params_override=params_override):
                            job.status = "已略過"
                            job.note = "未找到符合門檻的熱點"
                            self.after(0, self._on_batch_jobs_changed)
                            continue

                        if not self._do_gemini_analysis(params_override=params_override, clip_dir_override=clip_out_dir):
                            job.status = "已略過"
                            job.note = "AI 未選出新精華"
                            self.after(0, self._on_batch_jobs_changed)
                            continue
                        if self._do_ffmpeg_cut(out_dir_override=clip_out_dir, params_override=params_override):
                            job.status = "已完成"
                            job.clip_count = self._last_cut_count
                            job.note = f"{applied_name}｜{clip_out_dir.name}"
                            done_jobs += 1
                            total_clips += self._last_cut_count
                        else:
                            job.status = "失敗"
                            job.note = "切片未產出影片"
                            failed_jobs += 1
                    except Exception as exc:
                        job.status = "失敗"
                        job.note = str(exc)[:60]
                        failed_jobs += 1
                        self.log(tr_log(f"[批次 {order_idx}/{len(pending_indices)}] 發生例外錯誤：{exc}"))
                    finally:
                        self.after(0, self._on_batch_jobs_changed)
            finally:
                if dl_pool is not None:
                    dl_pool.shutdown(wait=False)
                self._batch_running = False
                self._batch_dup_download_choice = None
                self._batch_dup_clip_choice = None
                self._batch_stop_event.clear()
                self.after(0, self._on_batch_jobs_changed)
                self.set_progress(100.0, tr_log(f"批次排程結束（成功 {done_jobs} 支 / 共 {total_clips} 片）"))
                self.log("==========================================")
                self.log(tr_log(f"★ 多網址批次排程結束：成功 {done_jobs} 支、失敗 {failed_jobs} 支、共輸出 {total_clips} 支精華！"))
                self.log("==========================================")

        self._run_in_thread(_work)


if __name__ == "__main__":
    _mutex_handle, _already_running = acquire_single_instance_mutex()
    _existing_was_woken = False
    if _already_running or _mutex_handle is None:
        _existing_was_woken = wake_existing_instance(
            Path(__file__).resolve().parent / "browser_extension" / "bridge_config.json",
            "VTPulse - VTuber 直播精華自動擷取 & 全平台影片下載系統",
        )
    if _already_running or _existing_was_woken:
        release_single_instance_mutex(_mutex_handle)
        sys.exit(0)
    try:
        app = ClipperApp()
        app._single_instance_mutex_handle = _mutex_handle
        app.mainloop()
    finally:
        release_single_instance_mutex(_mutex_handle)
